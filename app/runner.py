"""测试编排：通过 Agent 任务队列远程执行（面板不再直连机器）。

流水线：iperf3 上/下行全局串行（多台同时测速会互相抢带宽，结果作废），
Ping 按模式前置、分段、后置或隔离；通道只由完成回执释放。

测试参数每次可自定义（见 normalize_params / build_iperf_cmd）：
线程数 -P、单向时长 -t、iperf3 端口 -p、TCP/UDP（-u -b）、ping 次数 -c。

协议：默认 IPv4（两端都用 IPv4 地址，避免机器缺 IPv6 时失败）；
用户确认双端都支持 IPv6 时可选择 IPv6 测试。地址取自机器资料
（心跳观测 + 面板探测，见 db.machine_test_ip）。
"""
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
import ipaddress
import math
import json
import re
import shlex
import threading
import time
import traceback

from . import agent_jobs as aj
from . import db, job_types, pipeline, quality

# 测试参数默认值与上限（前端只做提示，这里才是准入门槛）
DEFAULT_PARAMS = {'streams': 1, 'duration': 10, 'port': 5201,
                  'udp': False, 'udp_bandwidth': '100M', 'ping_count': 200}
# UDP 目标带宽：必须带单位（-b 100 在 iperf3 里是 100 bit/s，太容易填错）
_UDP_BW_RE = re.compile(r'^\d{1,5}(?:\.\d{1,3})?[KMG]$')

SWITCH_SECONDS = 1  # 方向切换和下行结束后的本机冷却
_state_lock = threading.Lock()
_active = {}  # run_id -> {'stop': bool, 'log': [..]}
_EVENT_PREFIX = '@@EVENT@@'


def _int_in(raw, lo, hi, label, default=None):
    """把值收敛成 [lo, hi] 内的整数；空值返回 default，非法值报错。"""
    if raw is None or str(raw).strip() == '':
        return default
    try:
        v = int(str(raw).strip())
    except (TypeError, ValueError):
        raise RuntimeError(f'{label}必须是整数（收到 {raw!r}）')
    if not lo <= v <= hi:
        raise RuntimeError(f'{label}需在 {lo}–{hi} 之间（收到 {v}）')
    return v


def normalize_params(data):
    """校验并收敛前端传来的测试参数；非法值直接报错，不静默改动用户输入。"""
    data = data or {}

    def num(key, lo, hi, label):
        return _int_in(data.get(key), lo, hi, label, DEFAULT_PARAMS[key])

    bw = str(data.get('udp_bandwidth') or DEFAULT_PARAMS['udp_bandwidth']).strip().upper()
    if not _UDP_BW_RE.match(bw):
        raise RuntimeError('UDP 目标带宽必须带单位（示例：100M、1G、500K）')
    # 每台后端机可以单独指定连接端口（{机器ID: 端口}），没指定的跟目标机端口一致
    ports = {}
    raw_ports = data.get('ports')
    if isinstance(raw_ports, dict):
        for k, v in raw_ports.items():
            try:
                mid = int(str(k).strip())
            except (TypeError, ValueError):
                raise RuntimeError(f'机器编号必须是整数（收到 {k!r}）')
            p = _int_in(v, 1, 65535, f'机器 #{mid} 的连接端口')
            if p is not None:
                ports[mid] = p
    return {
        'streams': num('streams', 1, 32, '线程数'),
        'duration': num('duration', 1, 300, '单向测试时长（秒）'),
        'port': num('port', 1, 65535, '目标机端口'),
        'ping_count': num('ping_count', 1, 2000, 'ping 次数'),
        'udp': bool(data.get('udp')),
        'udp_bandwidth': bw,
        'ports': ports,
    }


def run_cfg(run):
    """从测试记录里取出参数（旧记录缺列时退回默认值）。"""
    bw = str((run or {}).get('udp_bandwidth') or DEFAULT_PARAMS['udp_bandwidth']).strip().upper()
    return {
        'streams': int(run.get('streams') or DEFAULT_PARAMS['streams']),
        'duration': int(run.get('duration') or DEFAULT_PARAMS['duration']),
        'port': aj.valid_port(run.get('port') or DEFAULT_PARAMS['port']),
        'ping_count': int(run.get('ping_count') or DEFAULT_PARAMS['ping_count']),
        'udp': bool(int(run.get('udp') or 0)),
        'udp_bandwidth': bw if _UDP_BW_RE.match(bw) else DEFAULT_PARAMS['udp_bandwidth'],
    }


def bidirectional_failure(metrics):
    """上下行必须都有有效吞吐，任一方向缺失时整台机器本轮按失败处理。"""
    up = (metrics or {}).get('up_mbits')
    down = (metrics or {}).get('down_mbits')
    try:
        invalid_up = up is None or float(up) <= 0
        invalid_down = down is None or float(down) <= 0
    except (TypeError, ValueError):
        return '上下行测试失败：吞吐结果包含无效数值'
    if invalid_up:
        return '上行测试失败：未获得有效吞吐结果'
    if invalid_down:
        return '下行测试失败：未获得有效吞吐结果'
    return ''


def target_port_of(cfg):
    """目标机 iperf3 -s 监听的端口 —— 即本次的目标机端口（后端机默认也连它）。

    NAT 商家的端口映射基本都是同号映射（公网 43343 → 内网 43343），
    所以只需要一个端口：目标机监听它，后端机也连它。
    """
    return aj.valid_port(cfg.get('port'), DEFAULT_PARAMS['port'])


def item_port(it, cfg):
    """该后端机本次连接目标机的端口（逐台存了就用存的；0/缺失 = 跟目标机端口一致）。"""
    return aj.valid_port((it or {}).get('port'), target_port_of(cfg))


def item_cfg(cfg, it):
    """把参数换成该后端机的参数（端口逐台不同）。"""
    c = dict(cfg)
    c['port'] = item_port(it, cfg)
    return c


def serve_ports(items, cfg):
    """目标机上需要监听的端口集合。

    目标机端口必须起；此外每台后端机**单独指定过**的连接端口也一起起
    （多机各用各端口、目标机有公网 IP 的场景）。只跟随目标机端口的机器不额外起。
    """
    ports = {target_port_of(cfg)}
    for it in items:
        p = int((it or {}).get('port') or 0)
        if p and p != target_port_of(cfg):
            ports.add(aj.valid_port(p, target_port_of(cfg)))
    return sorted(ports)


# iperf3 server 存活上限：正常收尾由 _worker 的 finally 立即关闭，TTL 只兜底
# 「面板崩溃 / 关闭指令送不到」的情况，所以按本轮预估串行时长给，短测试不再白留半小时。
_SERVER_PREP_SECONDS = 120   # 环境检查、起 server、机器之间切换等固定开销
_SERVER_TAIL_SECONDS = 300   # 余量：任务派发与心跳往返、最后一台的收尾


def server_ttl(items, cfg):
    """本轮目标机 iperf3 server 的兜底存活上限（秒）。

    iperf3 全局串行，所以关键路径 ≈ 台数 ×（上行 + 下行 + 切换）；ping 与后续机器的
    iperf3 并行，最后一台的 ping 落在 server 不再被需要之后，因此不计入关键路径。
    结果经 aj.clamp_ttl 收敛到 [300s, 3600s]：台数 × 时长很大时会被压到上限，
    剩下的靠通道内端口预检自愈重启续期（见 RunPipeline.throughput）。
    """
    n = max(1, len(items or []))
    lane = n * (2 * int(cfg['duration']) + 10)
    return aj.clamp_ttl(lane + _SERVER_PREP_SECONDS + _SERVER_TAIL_SECONDS)


# 发行版自带 iperf3 常驻服务（Debian/Ubuntu 装包时问「是否作为守护进程启动」，
# 默认 No，但有人答过 Yes 就会有）的提示语：它的命令行是 iperf3 --server --interval 0，
# 不带 -p，且 systemd 单元是 Restart=always —— 面板既杀不掉它，也没法在同端口起自己的 server。
_DISTRO_DAEMON_HINT = (
    '检测到发行版自带的 iperf3 常驻服务（systemd 单元 iperf3.service）：它一直监听 5201，'
    '不受本面板控制，也无法与测试共用端口。处理办法二选一：'
    '① 在目标机执行 systemctl disable --now iperf3（推荐，顺手关掉这个长期对外开放的端口）后重试；'
    '② 或在面板里把「目标机端口」改成别的端口（如 5202）绕开它。')


def parse_daemon_report(out):
    """解析 Agent check_daemon 的输出 → (发行版服务状态, {端口: 占用该端口的进程行})。

    状态取值 active（正在跑）/ enabled（没跑但开机自启）/ inactive（没跑也没自启）/
    absent（没有这个服务）/ unknown（体检任务本身没跑成）。
    """
    m = re.search(r'^DISTRO_DAEMON=(\w+)$', out or '', re.M)
    state = m.group(1) if m else 'unknown'
    busy = {}
    for pm in re.finditer(r'^PORT_BUSY=(\d+) ?(.*)$', out or '', re.M):
        busy[int(pm.group(1))] = pm.group(2).strip()
    return state, busy


def omit_seconds(cfg):
    """TCP 剔除慢启动的秒数（UDP 不剔除，保留全部丢包统计）。"""
    if (cfg or {}).get('udp'):
        return 0
    duration = int((cfg or {}).get('duration') or 0)
    if duration >= 8:
        return 3
    if duration >= 4:
        return 1
    return 0


def build_iperf_cmd(host, cfg, reverse=False):
    """拼 iperf3 客户端命令（host 由调用方保证是合法 IP，仍然 quote 防注入）。

    -P 线程数、-t 时长、-p 端口可自定义；UDP 追加 -u -b（iperf3 的 -b 是**每流**限速，
    所以 -P 4 -b 100M 等于总目标 400M）；reverse=True 即下行（-R）。
    -O 剔除 TCP 慢启动、-J 输出结构化 JSON（Agent 端会据此拼同样的参数）。
    """
    parts = ['iperf3', '-c', shlex.quote(str(host)),
             '-p', str(cfg['port']), '-t', str(cfg['duration']), '-P', str(cfg['streams'])]
    if cfg['udp']:
        parts += ['-u', '-b', cfg['udp_bandwidth']]
    if reverse:
        parts.append('-R')
    omit = omit_seconds(cfg)
    if omit:
        parts += ['-O', str(omit)]
    parts.append('-J')
    return ' '.join(parts)


class RunAborted(Exception):
    """用户请求停止测试。"""


class LineBuffer:
    """把任意分块的数据按行切开后回调。"""

    def __init__(self, cb):
        self.cb = cb
        self.buf = ''

    def feed(self, text):
        self.buf += text
        while '\n' in self.buf:
            line, self.buf = self.buf.split('\n', 1)
            self.cb(line.rstrip('\r'))

    def flush(self):
        if self.buf:
            self.cb(self.buf)
            self.buf = ''


def active_run_id():
    with _state_lock:
        for rid in _active:
            return rid
    return None


def stop_run(run_id):
    st = _active.get(run_id)
    if st:
        st['stop'] = True
        return True
    return False


def pipeline_status(run_id):
    # The coordinator publishes a new immutable snapshot on each tick.
    return (_active.get(run_id) or {}).get('pipeline')


def get_log(run_id):
    return get_log_data(run_id)['raw_lines']


def get_log_data(run_id):
    """返回结构化事件和完整原始日志，兼容没有事件标记的旧记录。"""
    st = _active.get(run_id)
    if st:
        lines = list(st['log'])
    else:
        run = db.get_run(run_id)
        lines = run['log'].splitlines() if run and run['log'] else []
    events = []
    raw_lines = []
    for line in lines:
        if line.startswith(_EVENT_PREFIX):
            try:
                events.append(json.loads(line[len(_EVENT_PREFIX):]))
            except (TypeError, ValueError):
                raw_lines.append(line)
        else:
            raw_lines.append(line)
    return {'events': events, 'raw_lines': raw_lines}


def proto_name(ip_version):
    return 'IPv6' if int(ip_version or 4) == 6 else 'IPv4'


def forecast_for(run, cfg):
    cold = 2 * (cfg['duration'] + omit_seconds(cfg)) + 4
    return pipeline.Forecast(cold, db.recent_lane_seconds(run))


def estimate_run(target_id, backend_ids, ip_version, params):
    if not backend_ids or len(set(backend_ids)) != len(backend_ids):
        raise ValueError('请选择不重复的后端机器')
    cfg = normalize_params(params)
    opts = pipeline.options(params)
    sample = dict(cfg, target_id=target_id, ip_version=ip_version, id=2**63 - 1)
    forecast = forecast_for(sample, cfg)
    strategy, estimate, baseline = pipeline.recommend(
        len(backend_ids), forecast.slot, cfg['ping_count'], opts['pipeline_mode'], opts['ping_cap'])
    return dict(strategy=strategy, slot=forecast.slot, estimate=estimate, baseline=baseline)


def start_run(target_id, backend_ids, ip_version=4, params=None,
              source='manual', schedule_id=None, label=''):
    """创建并异步启动一次测试。

    source / schedule_id / label 用于区分「手动测试」与「定时任务触发的测试」，
    定时任务的每轮结果要靠它们回填到对应的对比曲线里。
    """
    cfg = normalize_params(params)
    cfg.update(pipeline.options(params or {}))
    backend_ids = [int(bid) for bid in backend_ids]
    if len(set(backend_ids)) != len(backend_ids):
        raise RuntimeError('后端机器不能重复')
    if len({cfg['port']} | {cfg['ports'].get(mid, cfg['port']) for mid in backend_ids}) > 32:
        raise RuntimeError('单轮最多使用 32 个不同端口')
    ip_version = 6 if int(ip_version or 4) == 6 else 4
    proto = proto_name(ip_version)
    with _state_lock:
        if _active:
            raise RuntimeError('已有测试任务正在运行，请等待完成或先停止')
        target = db.get_machine(target_id)
        if not target:
            raise RuntimeError('目标机器不存在')
        if target['role'] != 'target':
            raise RuntimeError(f'机器「{target["name"]}」的角色不是「目标机器」，请先在机器管理中修改角色')
        if not backend_ids:
            raise RuntimeError('请至少选择一台后端机器')
        if not db.machine_online(target):
            raise RuntimeError('目标机器的 Agent 未上线，请先在该机器上执行接入命令并等待其上线')
        # 测试地址：默认 IPv4；勾选 IPv6 后使用目标机的 IPv6 地址
        target_ip = db.machine_test_ip(target, ip_version)
        if not target_ip:
            raise RuntimeError(
                f'目标机器「{target["name"]}」还没有 {proto} 地址，无法进行 {proto} 测试'
                f'（可在机器管理里点「探测地址」重试，或确认该机器有 {proto} 出口）')
        for bid in backend_ids:
            m = db.get_machine(bid)
            if not m:
                raise RuntimeError(f'后端机器 #{bid} 不存在')
            if m['role'] != 'backend':
                raise RuntimeError(f'机器「{m["name"]}」的角色不是「后端机器」，不能作为后端参加测试')
        run_id = db.create_run(target, backend_ids, ip_version, target_host=target_ip,
                               source=source, schedule_id=schedule_id, **cfg)
        _active[run_id] = {'stop': False, 'log': []}
        if label:
            _active[run_id]['log'].append(
                f"[{time.strftime('%H:%M:%S')}] === 本次测试由{label}触发 ===")
    threading.Thread(target=_worker, args=(run_id, target, ip_version), daemon=True).start()
    return run_id


def _job(machine, kind, params, timeout, log, stop_check, *, deadline=None, on_line=None):
    """向机器派发一个任务并等待完成，流式转发输出，返回 (exit_code, 输出)。"""
    name = machine['name']
    if stop_check:
        stop_check()
    if deadline and time.monotonic() >= deadline():
        return -1, '前置窗口已关闭，未派发'
    job_id = db.create_job(machine['id'], kind, params, timeout,
                           run_id=getattr(stop_check, 'run_id', None))
    command_preview = job_types.preview(kind, params)
    log(f'[{name}] 派发任务 #{job_id}: {command_preview[:100]}')

    def forward(line):
        log(f'[{name}] {line}')
        if on_line:
            on_line(line)

    lb = LineBuffer(forward)
    offset = 0
    start = time.monotonic()
    while True:
        if stop_check is not None:
            try:
                stop_check()
            except RunAborted:
                # 用户停止：让远端 Agent 也停掉这条命令，别让 iperf3 跑满时长
                db.request_job_cancel([job_id])
                raise
        job = db.get_job(job_id)
        out = job['output'] or ''
        if len(out) > offset:
            lb.feed(out[offset:])
            offset = len(out)
        if job['status'] in ('finished', 'failed'):
            lb.flush()
            code = job['exit_code'] if job['exit_code'] is not None else -1
            return code, out
        elapsed = time.monotonic() - start
        if job['status'] == 'queued':
            if deadline and time.monotonic() >= deadline():
                if db.withdraw_queued_job(job_id, '前置窗口已关闭'):
                    return -1, '前置窗口已关闭，任务已撤回'
                continue
            if elapsed > 45:
                if db.withdraw_queued_job(job_id, 'agent 未领取任务（可能离线）'):
                    raise RuntimeError(f'[{name}] agent 未领取任务（可能离线），请确认机器在线')
                continue
        if elapsed > timeout + 90:
            db.request_job_cancel([job_id])
            # Busy heartbeats find cancellations only while the job is running.
            # Allow two cycles for the remote process to exit before failing it.
            for _ in range(8):
                time.sleep(.8)
                if db.get_job(job_id)['status'] != 'running':
                    break
            else:
                db.fail_job(job_id, '任务执行超时')
            raise TimeoutError(f'[{name}] 任务执行超时({timeout}s): {command_preview[:60]}')
        time.sleep(0.8)


def _worker(run_id, target, ip_version=4):
    try:
        _execute_run(run_id, target, ip_version)
    finally:
        with _state_lock:
            _active.pop(run_id, None)


def _execute_run(run_id, target, ip_version):
    st = _active[run_id]
    log_lines = st['log']

    def log(msg):
        log_lines.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        if len(log_lines) > 4000:
            del log_lines[:len(log_lines) - 4000]

    def event(stage, status, title, summary='', machine='', details=None):
        payload = {
            'time': time.strftime('%H:%M:%S'),
            'stage': stage,
            'status': status,
            'title': title,
            'summary': summary,
            'machine': machine,
            'details': details or {},
        }
        log_lines.append(_EVENT_PREFIX + json.dumps(payload, ensure_ascii=False))

    def stop_check():
        if st['stop'] or st.get('abort'):
            raise RunAborted()

    stop_check.run_id = run_id

    def close_servers():
        if not started_ports:
            return
        log('=== 回收目标机测速端口 ' + '、'.join(map(str, started_ports)) + ' ===')
        try:
            code, out = _job(target, 'stop_server', {'ports': list(started_ports)}, 15, log, None)
            if code:
                raise RuntimeError((out or '')[-200:])
            db.mark_orphan_ports_cleared(run_id)
            started_ports.clear()
        except Exception as exc:
            log(f'[目标] ⚠️ 关闭 iperf3 server 失败（{exc}），保留回收记录及 TTL 兜底')

    started_ports = []  # 包括启动回执尚未收到的端口
    expiry = {}
    ttl = aj.SERVER_TTL_DEFAULT  # 下面按本轮参数覆盖
    status = 'finished'
    error = ''
    proto = proto_name(ip_version)
    try:
        # 目标地址取自本次测试记录（创建时就已按协议选定并写入），这里只做防御性校验
        run = db.get_run(run_id) or {}
        target_ip = (run.get('target_host') or '').strip()
        try:
            addr = ipaddress.ip_address(target_ip)
        except ValueError:
            raise RuntimeError(
                f'目标机地址无效（{target_ip!r}），请点击机器管理里的「探测地址」后重试')
        if addr.version != ip_version:
            raise RuntimeError(
                f'目标机地址 {target_ip} 与所选协议 {proto} 不一致，请重新选择后再试')
        cfg = run_cfg(run)
        kind = f"UDP（-b {cfg['udp_bandwidth']}/流）" if cfg['udp'] else 'TCP'
        event('precheck', 'running', '预检开始',
              f'目标机 {target["name"]}，协议 {proto}，{kind}')
        log(f"=== 测试开始 | 目标机器: {target['name']} ({target_ip}) | 协议: {proto} | "
            f"{kind} | -P {cfg['streams']} -t {cfg['duration']} | "
            f"ping -c {cfg['ping_count']} ===")
        log('[目标] 通过 Agent 检查/安装 iperf3 与 ping ...')
        code, out = _job(target, 'ensure_tools', {}, 600, log, stop_check)
        if code != 0:
            raise RuntimeError('目标机 iperf3/ping 安装失败: ' + (out or '').strip()[-300:])

        items = db.get_run_items(run_id)
        # 目标机端口（NAT 同号映射时就是商家映射的那个端口）+ 各机单独指定的连接端口
        tport = target_port_of(cfg)
        ports = serve_ports(items, cfg)
        if len(ports) > 32:
            raise RuntimeError('单轮最多使用 32 个不同端口')
        ttl = server_ttl(items, cfg)
        # 开测前体检：发行版自带的 iperf3 常驻服务会一直占着 5201（它的命令行不带 -p，
        # 面板杀不掉也起不来自己的 server），先问清楚，好把提示写进日志和报错里。
        # 体检只是提示性质，自己失败（超时等）不能拖累整轮测试。
        try:
            code, dout = _job(target, 'check_daemon', {'ports': ports},
                              15, log, stop_check)
            daemon_state, busy_ports = (parse_daemon_report(dout) if code == 0
                                        else ('unknown', {}))
        except RunAborted:
            raise
        except Exception as e:
            log(f'[目标] 体检脚本未跑成（不影响测试）: {e}')
            daemon_state, busy_ports = 'unknown', {}
        if daemon_state in ('active', 'enabled'):
            log('[目标] ⚠️ ' + _DISTRO_DAEMON_HINT
                + ('（该服务正在运行）' if daemon_state == 'active' else '（该服务没在跑，但已设为开机自启）'))
        for p, line in sorted(busy_ports.items()):
            log(f'[目标] ⚠️ 端口 {p} 已被其它进程占用：{line[:150]}')
        log(f"[目标] 启动 iperf3 server：监听端口 {'、'.join(str(p) for p in ports)}"
            f"（后端机默认连 {tport}）；server 存活上限 {ttl} 秒"
            f"（正常收尾会立即关闭，此值只兜底面板异常）")
        for p in ports:
            required = (p == tport)
            # 启动回执也可能丢失或被停止打断，先登记待清理端口。
            started_ports.append(p)
            expiry[p] = time.monotonic() + ttl
            db.update_run(run_id, served_ports=' '.join(str(x) for x in started_ports))
            code, out = _job(
                target, 'start_server',
                {'port': p, 'ttl': ttl, 'bind': target_ip}, 30, log, stop_check)
            if code == 0:
                continue
            # Explicit startup failure: do not later shut down someone else's port.
            started_ports.remove(p)
            expiry.pop(p, None)
            db.update_run(run_id, served_ports=' '.join(map(str, started_ports)))
            if required:
                msg = f'目标机 iperf3 -s 启动失败（端口 {p}）: ' + (out or '').strip()[-300:]
                if p in busy_ports:
                    msg += f'；该端口已被占用：{busy_ports[p][:150]}'
                if daemon_state in ('active', 'enabled'):
                    msg += '；' + _DISTRO_DAEMON_HINT
                raise RuntimeError(msg)
            # 后端机单独指定的连接端口：起不来只影响那台机器（预检时会给出明确报错）
            log(f"[目标] ⚠️ 端口 {p} 未能在目标机本机监听（可能已被占用）；"
                f"该端口对应的后端机会在预检时报错")

        log(f"[目标] iperf3 -s 已就绪（端口 {tport}，{'UDP' if cfg['udp'] else 'TCP'}"
            f"{'，' + str(cfg['streams']) + ' 线程' if cfg['streams'] > 1 else ''}），"
            f"开始流水线测试：{pipeline.MODES[run['pipeline_mode']]}")
        event('precheck', 'done', '预检完成',
              f'目标机端口 {tport} 已就绪，开始连接 {len(items)} 台后端机')

        RunPipeline(run, items, target, cfg, ttl, st, log, event, stop_check, close_servers,
                    expiry, started_ports).execute()
        stop_check()
    except RunAborted:
        status = 'stopped'
        error = '用户手动停止测试'
        event('complete', 'stopped', '测试已停止', error)
        log('=== 测试被手动停止 ===')
        db.fail_open_items(run_id, '测试被手动停止')
    except Exception as e:
        status = 'failed'
        error = str(e) or e.__class__.__name__
        event('complete', 'failed', '测试失败', error)
        log(f'[致命错误] {error}')
        log(traceback.format_exc()[-800:])
        db.fail_open_items(run_id, error)
    finally:
        db.request_job_cancel(db.running_job_ids_of_run(run_id))
        close_servers()
        run = db.get_run(run_id)
        items = db.get_run_items(run_id)
        total = len(items)
        done = sum(1 for i in items if i['status'] == 'done')
        if status == 'finished':
            if total and done == total:
                status = 'finished'
            elif done:
                status = 'partial'
            else:
                status = 'failed'
        target_info = {
            'name': run['target_name'], 'host': run['target_host'],
            'region': run['target_region'], 'bandwidth': run['target_bandwidth'],
        }
        summary = quality.run_summary(dict(run, status=status), items)
        analysis_status = ('failed' if summary['overall_code'] in ('failed', 'partial')
                           else 'warning' if summary['overall_code'] == 'attention'
                           else 'done')
        event('analysis', analysis_status, '结果分析',
              f"成功 {summary['success_count']} 台，失败 {summary['failure_count']} 台，"
              f"需关注 {summary['attention_count']} 台",
              details=summary)
        event('complete', status if status in ('finished', 'failed', 'partial', 'stopped') else 'done',
              '测试完成' if status != 'failed' else '测试结束',
              summary['overall_label'], details=summary)
        report = quality.build_report(run, target_info, items)
        if started_ports:
            error = (error + '；' if error else '') + '目标端口待回收'
            log('[目标] 关闭尚未确认，后台将继续回收')
        log(f'=== 测试结束，状态: {status}，报告已生成 ===')
        db.finish_run(run_id, status=status, report=report,
                      log_text='\n'.join(log_lines), error=error)


@dataclass(eq=False)
class Backend:
    item: dict
    stage: str = 'env'
    machine: dict = None
    started: float = 0
    ready_at: float = 0
    sent: int = 0
    observed: int = 0
    size: int = 0
    attempted: bool = False
    up: str = ''
    down: str = ''
    raw: list = field(default_factory=list)
    parts: list = field(default_factory=list)
    lane_seconds: float = 0
    order: int = 0
    deadline: float = 0
    renewed: bool = False

    @property
    def name(self):
        return self.item['machine_name']

    @property
    def iid(self):
        return self.item['id']


class RunPipeline:
    """The coordinator alone moves nodes between stages. Workers run one stage each."""

    def __init__(self, run, items, target, cfg, ttl, st, log, event, stop_check, close_servers,
                 expiry, started_ports):
        self.run, self.cfg, self.target = run, cfg, target
        self.ttl, self.st = ttl, st
        self.log, self.event, self.stop_check = log, event, stop_check
        self.close_servers = close_servers
        self.expiry = expiry
        self.started_ports = started_ports
        self.host = run['target_host']
        self.nodes = [Backend(it) for it in items]
        self.count = cfg['ping_count']
        self.requested = run['pipeline_mode']
        self.cap = len(items) if self.requested == 'legacy' else run['ping_cap']
        self.forecast = forecast_for(run, cfg)
        self.mode, self.estimate, self.baseline = pipeline.recommend(
            len(items), self.forecast.slot, self.count, self.requested, self.cap)
        self.pending = {}
        self.current = self.reserved = None
        self.order = 0
        self.closing = False
        self.origin = time.monotonic()
        self.first_lane = None
        self.lane_intervals = []

    def execute(self):
        self.log(f'调度：{pipeline.MODES[self.requested]}，计划 {self.mode}，'
                 f'单台约 {self.forecast.slot}s，Ping 上限 {self.cap}，'
                 f'预计 {self.estimate}s（原流程约 {self.baseline}s）')
        with ThreadPoolExecutor(max_workers=len(self.nodes) + 1,
                                thread_name_prefix='run-stage') as self.pool:
            try:
                for node in self.nodes:
                    self.submit(node, 'env', self.prepare)
                while True:
                    self.stop_check()
                    for future in list(self.pending):
                        if future.done():
                            self.complete(self.pending.pop(future), future)
                    self.dispatch(time.monotonic())
                    if not self.pending and all(n.stage in ('done', 'failed') for n in self.nodes):
                        break
                    if self.pending:
                        wait(self.pending, timeout=.4, return_when=FIRST_COMPLETED)
                    else:  # short gap after a downlink; no Agent slot is occupied
                        time.sleep(.1)
            except BaseException:
                self.st['abort'] = True
                for future in self.pending:
                    future.cancel()
                db.request_job_cancel(db.running_job_ids_of_run(self.run['id']))
                raise

    def submit(self, node, stage, fn):
        self.stop_check()
        node.observed = 0
        node.stage, node.started = stage, time.monotonic()
        self.pending[self.pool.submit(fn, node)] = node

    def dispatch(self, now):
        # A slow environment check or ping must never occupy the lane.
        node = next((n for n in self.nodes if n.stage == 'ready'), None)
        if not self.current and node:
            if self.requested == 'legacy':
                first = next(n for n in self.nodes if n.stage in ('env', 'ready'))
                node = first if first.stage == 'ready' else None
            if node:
                self.current = node
                if self.first_lane is None:
                    self.first_lane = now
                self.order += 1
                node.order = self.order
                waiting = [other.name for other in self.nodes[:self.nodes.index(node)]
                           if other.stage in ('env', 'pre')]
                if waiting:
                    self.log(f'暂跳过环境或 Ping 未完成的节点：{"、".join(waiting)}')
                self.log(f'[{node.name}] 第 {self.order} 台接手测速通道')
                self.lane_intervals.append([now - self.origin, None])
                self.submit(node, 'lane', self.throughput)
        upcoming = [n for n in self.nodes if n.stage in ('ready', 'pre')]
        self.reserved = next((n for n in upcoming if n.stage == 'ready'), None)
        preparing = any(n.stage == 'env' for n in self.nodes)
        if not (self.current or upcoming or preparing or self.closing):
            self.closing = True
            self.pending[self.pool.submit(self.close_servers)] = None
        free = self.cap - sum(n.stage in ('pre', 'post') for n in self.nodes)
        if self.mode != 'precise' or self.closing:
            for n in self.nodes:
                if free and n.stage == 'tail' and now >= n.ready_at:
                    n.size = self.count - n.sent
                    self.submit(n, 'post', self.ping)
                    free -= 1
        slot = self.forecast.safe_slot
        remaining = max(0, slot - (now - self.current.started)) if self.current else 0
        # Never count unfinished setup as available time. Give the initial wave
        # a short opportunity to report, without delaying the first throughput job.
        if (self.current and self.reserved and self.mode in ('whole', 'split') and free
                and (not preparing or now - self.first_lane >= 4)):
            overhead = self.forecast.overhead
            goal = max(remaining + len(upcoming) * slot,
                       self.first_lane + 2 * slot + self.count + overhead - now)
            for i, n in enumerate(upcoming):
                window = remaining + i * slot
                if (n is self.reserved or n.stage != 'ready' or n.attempted or
                        window + slot + self.count + overhead <= goal):
                    continue
                size = pipeline.prefix(self.mode, self.count, window, overhead=overhead)
                if not size:
                    continue
                n.size, n.attempted = size, True
                n.deadline = now + window - size - pipeline.GUARD + pipeline.OVERHEAD - overhead
                self.submit(n, 'pre', self.ping)
                free -= 1
                if not free:
                    break
        # Pull back only *unclaimed* prefixes if an early failure moves the lane up.
        for i, n in enumerate(upcoming):
            if n.stage == 'pre':
                n.deadline = min(n.deadline, now + remaining + i * slot - n.size - pipeline.GUARD)
        self.snapshot(now, upcoming)

    def snapshot(self, now, upcoming):
        slot, overhead = self.forecast.slot, self.forecast.overhead
        lane_left = max(0, slot - (now - self.current.started)) if self.current else 0
        eta = {n: round(lane_left + i * slot) for i, n in enumerate(upcoming)}
        left = lane_left + slot * (len(upcoming) + sum(n.stage == 'env' for n in self.nodes))
        active = [n for n in self.nodes if n.stage not in ('done', 'failed')]
        ping_work = 0
        for n in active:
            packets = self.count - n.sent
            if n.stage in ('pre', 'post'):
                packets -= min(n.size, max(0, now - n.started - overhead))
            ping_work += packets
            if n.stage in ('tail', 'post'):
                left = max(left, packets + overhead)
            elif n.stage in ('lane', 'ready', 'pre') and packets:
                tail = max(0, packets - n.size) if n.stage == 'pre' else packets
                if tail:
                    left = max(left, eta.get(n, lane_left - slot) + slot + tail + overhead)
        if self.mode == 'precise' and not self.closing:
            left = lane_left + slot * (len(upcoming) + sum(n.stage == 'env' for n in active))
            left += math.ceil(len(active) / self.cap) * (self.count + overhead)
        self.st['pipeline'] = {
            'strategy': self.mode, 'estimate': self.estimate, 'baseline': self.baseline,
            'remaining': math.ceil(max(left, ping_work / self.cap)),
            'current': self.current.name if self.current else '',
            'next': self.reserved.name if self.reserved else '',
            'pings': sum(n.stage in ('pre', 'post') for n in active), 'cap': self.cap,
            'nodes': {n.iid: {'stage': n.stage, 'reserved': n is self.reserved,
                              'sent': n.sent, 'size': n.size, 'eta': eta.get(n),
                              'observed': n.observed if n.stage in ('pre', 'post') else 0}
                      for n in active}}

    def complete(self, n, future):
        if n is None:  # cleanup has its own retry in _execute_run.finally
            future.result()
            return
        stage = n.stage
        elapsed = time.monotonic() - n.started
        if stage == 'lane':
            self.lane_intervals[-1][1] = time.monotonic() - self.origin
            self.current = None
        try:
            result = future.result()
            self.stop_check()
            if stage == 'env':
                n.machine = result
                n.stage = 'ready'
            elif stage == 'lane':
                n.lane_seconds = round(elapsed, 3)
                if not n.renewed:
                    self.forecast.slots.append(elapsed)
                n.ready_at = time.monotonic() + SWITCH_SECONDS
                n.stage = 'tail'
                db.update_item(n.iid, up_raw=n.up, down_raw=n.down, phase='测速完成，等待 Ping')
            else:
                code, raw = result
                n.raw.append(raw)
                try:
                    part = quality.checked_ping(raw, n.size)
                    if code not in (0, 1):
                        raise ValueError(f'Ping 退出码 {code}')
                except ValueError as exc:
                    if stage != 'pre':
                        raise
                    self.log(f'[{n.name}] 前置 Ping 无效，测速后重做完整采样：{exc}')
                else:
                    part.update(stage=stage, start_s=round(n.started - self.origin, 3),
                                end_s=round(time.monotonic() - self.origin, 3))
                    # These are panel job intervals, not packet-level timestamps.
                    part['lane_overlap_s'] = round(sum(
                        max(0, min(part['end_s'], end if end is not None else part['end_s'])
                            - max(part['start_s'], start))
                        for start, end in self.lane_intervals), 3)
                    n.parts.append(part)
                    n.sent += n.size
                    self.forecast.overheads.append(elapsed - n.size)
                n.stage = 'ready' if stage == 'pre' else 'tail'
                db.update_item(n.iid, ping_raw='\n\n'.join(n.raw))
            if n.stage == 'ready':
                db.update_item(n.iid, phase=f'等待测速 · Ping {n.sent}/{self.count}')
            elif n.stage == 'tail' and n.sent == self.count:
                self.finish(n)
        except RunAborted:
            raise
        except TimeoutError as exc:
            if stage == 'lane':
                raise RuntimeError(f'{n.name} 测速超时，远端状态不明，停止交棒') from exc
            self.fail(n, exc)
        except Exception as exc:
            self.fail(n, exc)

    def finish(self, n):
        raw = '\n\n'.join(n.raw)
        accepted = '\n\n'.join(n.raw[-len(n.parts):])
        mt = quality.parse_metrics(accepted, n.up, n.down, omit=omit_seconds(self.cfg),
                                   ping_parts=n.parts, expected=self.count)
        invalid = bidirectional_failure(mt)
        if invalid:
            raise RuntimeError(invalid)
        mt.update(lane_seconds=n.lane_seconds, lane_order=n.order, lane_renewed=n.renewed,
                  pipeline_strategy=self.mode, pipeline_mode=self.requested)
        quality.evaluate(mt, n.item, run=self.run)
        db.update_item(n.iid, status='done', phase='完成', ping_raw=raw, up_raw=n.up,
                       down_raw=n.down, metrics=json.dumps(mt, ensure_ascii=False))
        n.stage = 'done'
        summary = (f"Ping {n.sent} 次 · 丢包 {quality.fmt_num(mt.get('loss_pct'), 2)}% · "
                   f"RTT {quality.fmt_num(mt.get('rtt_avg'))} ms · {mt.get('rating')}")
        self.event('ping', 'done', f'{n.name} 测试完成', summary, machine=n.name)
        self.log(f'[{n.name}] ✅ {summary}')

    def fail(self, n, exc):
        n.stage = 'failed'
        error = str(exc) or type(exc).__name__
        mt = quality.failure_metrics(n.item, error, run=self.run)
        db.update_item(n.iid, status='failed', phase='失败', error=error, up_raw=n.up,
                       down_raw=n.down, ping_raw='\n\n'.join(n.raw),
                       metrics=json.dumps(mt, ensure_ascii=False))
        self.event('complete', 'failed', f'{n.name} 测试失败', error, machine=n.name)
        self.log(f'[{n.name}] ❌ {error}')

    def prepare(self, n):
        db.update_item(n.iid, status='running', phase='检查环境')
        m = db.get_machine(n.item['machine_id'])
        if not m or not db.machine_online(m):
            raise RuntimeError('后端机器不存在或 Agent 离线')
        code, out = _job(m, 'ensure_tools', {}, 600, self.log, self.stop_check)
        if code:
            raise RuntimeError('iperf3/ping 检查安装失败: ' + (out or '').strip()[-300:])
        return m

    def ping(self, n):
        label = '提前 Ping' if n.stage == 'pre' else ('补充 Ping' if n.sent else 'Ping')
        db.update_item(n.iid, phase=f'{label} {n.size} 次')
        self.log(f'[{n.name}] {label} {n.size} 次，已确认 {n.sent}/{self.count}')
        deadline = (lambda: n.deadline) if n.stage == 'pre' else None

        def progress(line):
            # An observed sequence number is not a confirmed packet count.
            seq = re.search(r'\b(?:icmp_)?seq[= ](\d{1,5})\b', line)
            if seq:
                n.observed = max(n.observed, min(n.size, int(seq.group(1))))

        return _job(n.machine, 'ping', {'host': self.host, 'count': n.size},
                    n.size + 120, self.log, self.stop_check, deadline=deadline, on_line=progress)

    def throughput(self, n):
        m, name, iid = n.machine, n.name, n.iid
        cfg, tq, target = self.cfg, self.host, self.target
        my_cfg = item_cfg(cfg, n.item)
        my_port = my_cfg['port']
        proto = proto_name(self.run['ip_version'])
        ttl, log, event, stop_check = self.ttl, self.log, self.event, self.stop_check
        db.update_item(iid, phase='端口预检')
        # 通道内先预检本机要用的端口；不通则尝试自动重启目标机该端口的 server
        code, out = _job(m, 'check_port', {'host': tq, 'port': my_port},
                         15, log, stop_check)
        # Renew inside the lane, before an otherwise healthy server expires
        # midway through a long transfer. Each port has its own lifetime.
        needed = 2 * (cfg['duration'] + omit_seconds(cfg)) + 60
        if code != 0 or (my_port in self.expiry and self.expiry[my_port] < time.monotonic() + needed):
            reason = '端口不通' if code else '服务即将到期'
            log(f"[{name}] {my_port} {reason}，尝试重启目标机 iperf3 server ...")
            first_attempt = my_port not in self.started_ports
            if first_attempt:
                self.started_ports.append(my_port)
                db.update_run(self.run['id'], served_ports=' '.join(map(str, self.started_ports)))
            self.expiry[my_port] = time.monotonic() + ttl
            n.renewed = True
            code2, out2 = _job(
                target, 'start_server',
                {'port': my_port, 'ttl': ttl, 'bind': tq},
                30, log, stop_check)
            if code2 != 0:
                if first_attempt:
                    self.started_ports.remove(my_port)
                    self.expiry.pop(my_port, None)
                    db.update_run(self.run['id'], served_ports=' '.join(map(str, self.started_ports)))
                raise RuntimeError('目标机 iperf3 server 启动失败: ' + (out2 or '').strip()[-200:])
            code, out = _job(m, 'check_port', {'host': tq, 'port': my_port},
                             15, log, stop_check)
            if code != 0:
                hints = ''
                if proto == 'IPv6':
                    hints += '；IPv6 测试需本机与目标机均具备 IPv6 连通性'
                if cfg['udp']:
                    hints += f'；UDP 测试需同时放行 {my_port}/UDP'
                raise RuntimeError(
                    f"目标机 {tq} 的 {my_port} 端口从本机不可达"
                    f"（请检查目标机防火墙/安全组/NAT 是否放行并映射到 {my_port}{hints}）")
        event('precheck', 'done', f'{name} 预检完成',
              f'目标端口 {my_port} 可达', machine=name)

        cmd_up = build_iperf_cmd(tq, my_cfg)
        db.update_item(iid, phase='上行测试')
        log(f'[{name}] $ {cmd_up}   （{proto}）')
        code, n.up = _job(
            m, 'iperf_client',
            {'host': tq, 'port': my_port, 'duration': cfg['duration'],
             'streams': cfg['streams'], 'udp': cfg['udp'],
             'udp_bandwidth': cfg['udp_bandwidth'], 'reverse': False,
             'json': True, 'omit': omit_seconds(cfg)},
            cfg['duration'] + 60, log, stop_check)
        if code != 0:
            raise RuntimeError('上行测试失败: ' + (n.up or '').strip()[-200:])
        up_s, up_r, _up_iv = quality.parse_iperf_any(n.up)
        event('uplink', 'done', f'{name} 上行完成',
              f"发送 {quality.fmt_num(up_s['mbits'] if up_s else None)} Mbit/s，"
              f"接收 {quality.fmt_num(up_r['mbits'] if up_r else None)} Mbit/s",
              machine=name)
        time.sleep(SWITCH_SECONDS)

        cmd_down = build_iperf_cmd(tq, my_cfg, reverse=True)
        db.update_item(iid, phase='下行测试')
        log(f'[{name}] $ {cmd_down}   （{proto}）')
        code, n.down = _job(
            m, 'iperf_client',
            {'host': tq, 'port': my_port, 'duration': cfg['duration'],
             'streams': cfg['streams'], 'udp': cfg['udp'],
             'udp_bandwidth': cfg['udp_bandwidth'], 'reverse': True,
             'json': True, 'omit': omit_seconds(cfg)},
            cfg['duration'] + 60, log, stop_check)
        if code != 0:
            raise RuntimeError('下行测试失败: ' + (n.down or '').strip()[-200:])
        down_s, down_r, _down_iv = quality.parse_iperf_any(n.down)
        event('downlink', 'done', f'{name} 下行完成',
              f"发送 {quality.fmt_num(down_s['mbits'] if down_s else None)} Mbit/s，"
              f"接收 {quality.fmt_num(down_r['mbits'] if down_r else None)} Mbit/s",
              machine=name)


# ---------------- 地址探测（后台补齐机器的 IPv4 / IPv6） ----------------

DISCOVER_COOLDOWN = 600   # 同一台机器两次自动探测的最小间隔（秒）
DISCOVER_COOLDOWN_EMPTY = 6 * 3600   # 探测不到任何全局地址（NAT 机）后的退避间隔
_discover_next = {}       # machine_id -> 下次允许自动探测的时间戳


def start_discovery_worker():
    """启动后台线程：为地址不全的在线机器补一次本机地址探测。

    走 Agent 任务队列（Agent 无需升级）：脚本只在本机查地址，不访问外网。
    面板只监听 IPv4 时也能拿到机器的 IPv6，从而支持 IPv6 测试。
    """
    threading.Thread(target=_discovery_loop, daemon=True).start()


def _discovery_loop():
    while True:
        try:
            _discovery_pass()
        except Exception:
            pass
        time.sleep(5)


def _discovery_pass():
    if active_run_id():
        return                      # 测试进行中不打扰
    now = time.time()
    for m in db.get_machines():
        ip4_ok = bool(m['ip4']) and not db.is_cloudflare_ip(m['ip4'])
        ip6_ok = bool(m['ip6']) and not db.is_cloudflare_ip(m['ip6'])
        if ip4_ok and ip6_ok:
            continue                # 两族地址都已知且非 Cloudflare 回源边缘 IP
        if not db.machine_online(m):
            continue
        if now < _discover_next.get(m['id'], 0):
            continue
        _discover_next[m['id']] = now + DISCOVER_COOLDOWN
        queue_discovery(m['id'])


# 面板重启后回收「孤儿 iperf3 server」：上一次重启把测试从中间掐断时，关闭指令
# 可能没送到，目标机上会留一个裸 server 占着端口（下一轮必然启动失败）。
# 这里按测试记录里存的端口清单，等机器一上线就精确回收（只认本面板自己的模式）。
_ORPHAN_RETRY_SECONDS = 60
_orphan_next = {}                 # run_id -> 下次允许重试回收的时间戳


def clear_orphan_servers(force=False):
    """回收「面板重启时被中断」遗留的目标机 iperf3 server；返回回收成功的 run 列表。"""
    done = []
    for rec in db.runs_with_orphan_ports():
        if active_run_id():
            break
        mid = rec['target_id']
        m = db.get_machine(mid)
        if not m or not db.machine_online(m):
            continue
        if not force and time.time() < _orphan_next.get(rec['id'], 0):
            continue
        ports = [aj.valid_port(p, None) for p in str(rec['served_ports']).split()]
        ports = [p for p in ports if p]
        if not ports:
            db.mark_orphan_ports_cleared(rec['id'])
            continue
        try:
            code, _ = _job(m, 'stop_server', {'ports': ports}, 15, lambda _s: None, None)
            if code:
                raise RuntimeError('目标机关闭失败')
        except Exception as e:
            _orphan_next[rec['id']] = time.time() + _ORPHAN_RETRY_SECONDS
            print(f'[回收] 机器「{m["name"]}」端口 {ports} 的残留 server 未回收：{e}', flush=True)
            continue
        db.mark_orphan_ports_cleared(rec['id'])
        print(f'[回收] 已清理机器「{m["name"]}」上残留的 iperf3 server（端口 {ports}）', flush=True)
        done.append(rec['id'])
    return done


def start_orphan_reclaimer():
    """后台线程：面板启动后回收上一次重启遗留的目标机 server（独立于地址探测，互不阻塞）。"""
    def run():
        for attempt in range(30):        # 机器可能还没上线，等它；最多重试 30 轮
            try:
                if not active_run_id() and clear_orphan_servers():
                    break
                if not db.runs_with_orphan_ports():
                    break
            except Exception as e:
                print(f'[回收] 异常（不影响其它功能）：{e}', flush=True)
            time.sleep(20 if attempt < 3 else 60)
        # 之后交给定期巡检兜底（机器离线久了才上线的情况）
        while True:
            time.sleep(300)
            try:
                if not active_run_id():
                    clear_orphan_servers()
            except Exception:
                pass

    threading.Thread(target=run, daemon=True).start()


def queue_discovery(mid, force=False):
    """异步派发一次地址探测（不阻塞请求线程）。force=True 时覆盖已存地址。"""
    def run():
        try:
            found = discover_machine(mid, force=force)
            print(f'[探测] 机器 #{mid} 地址: {found or "未获取到全局地址"}', flush=True)
            if not found:
                # 本机只有私网 / ULA 地址（NAT 机典型情况）：不必每 10 分钟探一次
                _discover_next[mid] = time.time() + DISCOVER_COOLDOWN_EMPTY
        except Exception as e:
            reason = _probe_fail_reason(e)
            try:
                db.set_machine_probe(mid, reason)
            except Exception:
                pass
            print(f'[探测] 机器 #{mid} 失败: {reason}', flush=True)
    threading.Thread(target=run, daemon=True).start()


def _probe_fail_reason(e):
    """把探测失败转成面板上能看懂、能照着排查的一句话。"""
    msg = str(e)
    if '超时' in msg or '未领取' in msg:
        return ('地址探测任务没有回传结果：Agent 可能没在跑任务或拒收了任务，'
                '到机器上执行 tail -5 /var/lib/linkpilot/agent.log 查看原因')
    return msg[:200]


def discover_machine(mid, force=False):
    """派发地址探测任务并解析结果。force=True 时用探测值覆盖已存地址（手动刷新）。"""
    m = db.get_machine(mid)
    if not m:
        raise RuntimeError('机器不存在')
    if not db.machine_online(m):
        raise RuntimeError(f'机器「{m["name"]}」的 Agent 未上线，无法探测地址')
    code, out = _job(m, 'report_ips', {}, 20, lambda _s: None, None)
    found = aj.parse_ip_report(out)
    if found:
        db.set_machine_ips(mid, found, force=force)
        db.set_machine_probe(mid, '')
    else:
        # 不是故障：部分云厂商只把弹性公网地址映射到边缘，机器网卡上仍显示私网。
        # 有可信心跳时，实际测试地址会使用面板观测到的公网出口 IP。
        db.set_machine_probe(
            mid, '本机网卡未探测到全局可路由地址；面板使用连接观测到的公网出口 IP。'
                 '若没有全局 IPv6，则 IPv6 测试不可用')
    return found
