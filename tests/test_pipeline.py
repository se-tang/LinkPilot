"""End-to-end coordinator tests with local SQLite and deterministic Agent responses."""
import gc
import itertools
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
DATA = tempfile.TemporaryDirectory(prefix='linkpilot-pipeline-')
os.environ['DATA_DIR'] = DATA.name
from app import db, pipeline, quality, runner, scheduler
from app.app import app
from tools.simulate_pipeline import simulate


def ping(sent, received=None, avg=20, dev=1):
    received = sent if received is None else received
    return (f'{sent} packets transmitted, {received} received, 0% packet loss\n'
            f'rtt min/avg/max/mdev = {avg - 1}/{avg}/{avg + 1}/{dev} ms\n')


class PlannerTest(unittest.TestCase):
    def test_event_simulation(self):
        for n, slot, count, cap, guard, h in itertools.product(
                (1, 2, 3, 5, 10, 16, 32), (5, 30, 35, 80, 610),
                (1, 20, 39, 40, 50, 200, 2000), (1, 4, 12, 32), (0, 15, 25), (0, 5)):
            for mode in ('legacy', 'whole', 'split'):
                end, spans = simulate(n, slot, count, mode, cap, guard, h)
                if mode == 'legacy':
                    self.assertEqual(end, n * slot + count + h)
                if mode != 'split':
                    self.assertEqual(len(spans), 2 * n)
                self.assertFalse(any(s.node < 2 and s.kind == 'pre' for s in spans))

    def test_selection_and_guard(self):
        self.assertEqual(pipeline.recommend(2, 30, 200, 'split', 2)[0], 'post')
        self.assertEqual(pipeline.recommend(10, 30, 200, 'split', 12)[0], 'split')
        self.assertEqual(pipeline.recommend(20, 30, 200, 'split', 12)[0], 'whole')
        self.assertEqual(pipeline.prefix('whole', 200, 217), 0)
        self.assertEqual(pipeline.prefix('whole', 200, 218), 200)
        self.assertEqual(pipeline.prefix('split', 39, 38), 0)
        self.assertEqual(pipeline.prefix('split', 40, 38), 20)
        self.assertEqual(pipeline.project(5, 30, 10, 'precise', 2)[0], 189)
        f = pipeline.Forecast(30, [25, 31, 33, 400, 32])
        self.assertEqual((f.slot, f.safe_slot), (32, 25))
        f.overheads.extend([1, 2, 9])
        self.assertEqual(f.overhead, 9)

    def test_weighted_moments_and_exact_counts(self):
        parts = [quality.checked_ping(ping(150, 147, 10, 2), 150),
                 quality.checked_ping(ping(50, 45, 30, 4), 50)]
        mt = quality.merge_ping(parts, 200)
        mean = (147 * 10 + 45 * 30) / 192
        self.assertEqual(mt['loss_pct'], 4)
        self.assertEqual(mt['rtt_avg'], mean)
        self.assertAlmostEqual(mt['mdev_ms'] ** 2, (147 * 104 + 45 * 916) / 192 - mean ** 2)
        self.assertEqual((mt['rtt_min'], mt['rtt_max']), (9, 31))
        with self.assertRaises(ValueError):
            quality.merge_ping(parts, 199)
        for raw in ('', ping(1), ping(2) * 2, ping(2, 3)):
            with self.assertRaises(ValueError):
                quality.checked_ping(raw, 2)

    def test_busybox_and_total_loss(self):
        lost = quality.checked_ping('20 packets transmitted, 0 packets received, 100% packet loss', 20)
        mt = quality.merge_ping([lost], 20)
        self.assertEqual(mt['loss_pct'], 100)
        self.assertNotIn('rtt_avg', mt)
        sample = quality.checked_ping('10 packets transmitted, 10 packets received, 0% packet loss\n'
                                      'round-trip min/avg/max = 1/2/3 ms', 10)
        combined = quality.merge_ping([lost, sample], 30)
        self.assertEqual(combined['rtt_avg'], 2)
        self.assertNotIn('mdev_ms', combined)

    def test_old_schema_upgrades_twice(self):
        con = sqlite3.connect(':memory:')
        con.row_factory = sqlite3.Row
        schema = db.SCHEMA.replace("    pipeline_mode TEXT NOT NULL DEFAULT 'legacy',\n", '')
        schema = schema.replace('    ping_cap INTEGER NOT NULL DEFAULT 12,\n', '')
        schema = schema.replace('    run_id INTEGER,\n    kind', '    kind')
        con.executescript(schema)
        con.execute('INSERT INTO schedules(target_id) VALUES(1)')
        with patch.object(db, 'get_db', return_value=con):
            db.init_db()
            db.init_db()
            self.assertEqual(db.get_schedule(1)['pipeline_mode'], 'legacy')
            jid = db.create_job(7, 'ensure_tools', {}, 10, run_id=99)
            self.assertEqual(db.running_job_ids_of_run(99), [jid])
            self.assertTrue(db.withdraw_queued_job(jid, 'expired'))
            self.assertIsNone(db.next_queued_job(7))
            db.finish_job(jid, 0)  # ignored late completion
            self.assertEqual(db.get_job(jid)['status'], 'failed')
            jid = db.create_job(7, 'ensure_tools', {}, 10, run_id=99)
            self.assertEqual(db.next_queued_job(7)['id'], jid)
            self.assertFalse(db.withdraw_queued_job(jid, 'too late'))
        con.close()


class RunTest(unittest.TestCase):
    def setUp(self):
        db.init_db()
        self.ids = []
        for i in range(7):
            m = db.create_machine(dict(name=f'node-{i}', role='backend' if i else 'target',
                                       region='', bandwidth='100M'))
            self.ids.append(m['id'])
            db.touch_machine(m['id'], m['name'], '192.0.2.1')
        self.target, *self.backends = self.ids
        self.trace = []
        self.prefix_started = threading.Event()
        self.lock = threading.Lock()
        self.busy = set()
        self.violations = []
        self.active_pings = self.peak = 0
        self.iperf = None
        self.mutate = None
        self.client = app.test_client()
        session = patch('app.app._session_user', return_value='test')
        session.start()
        self.addCleanup(session.stop)

    def job(self, m, kind, params, timeout, log, stop_check, **kwargs):
        mid = m['id']
        if stop_check:
            stop_check()
        with self.lock:
            if mid in self.busy:
                self.violations.append('Agent conflict')
            self.busy.add(mid)
            if kind == 'iperf_client':
                if self.iperf is not None:
                    self.violations.append('lane conflict')
                self.iperf = mid
            if kind == 'ping':
                self.active_pings += 1
                self.peak = max(self.peak, self.active_pings)
            self.trace.append((mid, kind, params))
        try:
            if kind == 'ping' and kwargs['deadline']:
                self.prefix_started.set()
            # Synchronise fast mocks with setup completion on slow filesystems.
            if kind == 'iperf_client' and self.wait_prefix and not params['reverse']:
                self.prefix_started.wait(1)
            if self.mutate:
                value = self.mutate(mid, kind, params, stop_check, kwargs)
                if value is not None:
                    return value
            if kind == 'iperf_client':
                time.sleep(.018)
                direction = 'down' if params['reverse'] else 'up'
                raw = ROOT / f'tests/fixtures/iperf3_json_{direction}.json'
                return 0, raw.read_text(encoding='utf8')
            if kind == 'ping':
                time.sleep(.012)
                return 0, ping(params['count'])
            return 0, 'OK'
        finally:
            with self.lock:
                self.busy.remove(mid)
                if kind == 'iperf_client':
                    self.iperf = None
                if kind == 'ping':
                    self.active_pings -= 1

    def execute(self, mode, n=5, count=200, cap=6, **opts):
        self.wait_prefix = mode in ('whole', 'split') and count >= 40
        with patch.object(runner, '_job', self.job), patch.object(runner, 'SWITCH_SECONDS', .005):
            rid = runner.start_run(self.target, self.backends[:n], params=dict(
                pipeline_mode=mode, ping_cap=cap, ping_count=count, **opts))
            limit = time.monotonic() + 8
            while runner.active_run_id() and time.monotonic() < limit:
                time.sleep(.01)
            self.assertIsNone(runner.active_run_id())
        self.assertFalse(self.violations)
        self.assertLessEqual(self.peak, cap)
        self.assertEqual([t[1] for t in self.trace].count('stop_server'), 1)
        run = db.get_run(rid)
        self.assertFalse(run['served_ports'])
        items = db.get_run_items(rid)
        self.assertEqual([i['machine_id'] for i in items], self.backends[:n])
        for item in items:
            self.assertIn(item['status'], ('done', 'failed'))
            if item['status'] == 'done':
                self.assertEqual(item['metrics_obj']['pkts_transmitted'], count)
        return run, items

    def test_split_full_run_and_exports(self):
        run, items = self.execute('split')
        self.assertEqual(run['status'], 'finished', run['log'][-500:])
        self.assertTrue(any(len(i['metrics_obj']['ping_segments']) == 2 for i in items))
        self.assertNotIn('分段合并', run['report'])
        for i in items:
            if len(i['metrics_obj']['ping_segments']) > 1:
                lines = i['metrics_obj']['ping_block'].splitlines()
                self.assertEqual(len(lines), 2, i['metrics_obj']['ping_block'])
                self.assertIn(f"{i['metrics_obj']['pkts_transmitted']} packets transmitted,", lines[0])
                self.assertIn('rtt min/avg/max/mdev =', lines[1])
        self.assertTrue(any(t[1] == 'ping' for t in self.trace[:next(
            i for i,t in enumerate(self.trace) if t[1] == 'iperf_client' and t[2]['reverse'])]))
        self.assertEqual(sorted(i['metrics_obj']['lane_order'] for i in items), list(range(1, 6)))
        base = f"/api/runs/{run['id']}"
        self.assertIn('Ping 分段包数', self.client.get(base + '/export.csv').get_data(as_text=True))
        self.assertTrue(self.client.get(base + '/export.json').json['items'][0]['metrics']['ping_segments'])
        self.assertIsNone(self.client.get(base).json['pipeline'])

    def test_precise_cap_and_per_node_ports(self):
        run, items = self.execute('precise', count=10, cap=2, ports={self.backends[1]: 6201})
        self.assertEqual(run['status'], 'finished')
        steps = [t[1] for t in self.trace]
        self.assertLess(max(i for i,k in enumerate(steps) if k == 'iperf_client'), steps.index('ping'))
        self.assertTrue(all(t[2]['port'] == 6201 for t in self.trace
                            if t[0] == self.backends[1] and t[1] == 'iperf_client'))
        self.assertEqual(self.peak, 2)

    def test_cleanup_before_tail_finishes(self):
        closed = threading.Event()
        def mutate(mid, kind, params, check, extra):
            if kind == 'stop_server':
                closed.set()
            if kind == 'ping' and not closed.wait(2):
                raise RuntimeError('server cleanup waited for post-test ping')
        self.mutate = mutate
        run, _ = self.execute('whole', n=1, count=2)
        self.assertEqual(run['status'], 'finished')

    def test_failed_optional_port_recovery_is_tracked(self):
        starts = []
        checks = []
        def mutate(mid, kind, params, check, extra):
            if kind == 'start_server' and params['port'] == 6201:
                starts.append(mid)
                if len(starts) == 1:
                    return 1, 'busy'
            if kind == 'check_port' and params['port'] == 6201:
                checks.append(mid)
                if len(checks) == 1:
                    return 1, 'unreachable'
        self.mutate = mutate
        run, items = self.execute('whole', n=1, count=2, ports={self.backends[0]: 6201})
        self.assertEqual(run['status'], 'finished')
        self.assertEqual(len(starts), 2)
        self.assertTrue(items[0]['metrics_obj']['lane_renewed'])
        stop = next(t[2] for t in self.trace if t[1] == 'stop_server')
        self.assertCountEqual(stop['ports'], [5201, 6201])

    def test_legacy_order(self):
        run, items = self.execute('legacy', n=4, count=10)
        self.assertEqual(run['status'], 'finished')
        self.assertEqual([i['metrics_obj']['lane_order'] for i in items], [1, 2, 3, 4])
        self.assertTrue(all(i['metrics_obj']['ping_segments'][0]['stage'] == 'post' for i in items))

    def test_whole(self):
        run, items = self.execute('whole', n=5, count=40)
        self.assertEqual(run['status'], 'finished')
        self.assertTrue(any(i['metrics_obj']['ping_segments'][0]['stage']=='pre' for i in items))
        self.assertTrue(all(len(i['metrics_obj']['ping_segments']) == 1 for i in items))

    def test_slow_environment_and_failed_lane(self):
        def mutate(mid, kind, params, *_):
            if kind == 'ensure_tools' and mid == self.backends[0]:
                time.sleep(.12)
            if kind == 'iperf_client' and mid == self.backends[1]:
                return 1, 'failure'
        self.mutate = mutate
        run, items = self.execute('whole', count=10)
        self.assertEqual(run['status'], 'partial')
        self.assertEqual(items[1]['status'], 'failed')
        first = next(t[0] for t in self.trace if t[1] == 'iperf_client')
        self.assertNotEqual(first, self.backends[0])

    def test_stop_during_lane(self):
        def mutate(mid, kind, params, check, _):
            if kind == 'iperf_client':
                runner.stop_run(check.run_id)
                check()
        self.mutate = mutate
        run, items = self.execute('split')
        self.assertEqual(run['status'], 'stopped')
        self.assertEqual(sum(t[1] == 'iperf_client' for t in self.trace), 1)

    def test_unknown_remote_timeout_stops_handoff(self):
        def mutate(mid, kind, *_):
            if kind == 'iperf_client':
                raise TimeoutError('timeout')
        self.mutate = mutate
        run, _ = self.execute('whole')
        self.assertEqual(run['status'], 'failed')
        self.assertEqual(sum(t[1] == 'iperf_client' for t in self.trace), 1)

    def test_stalled_prefix_does_not_block_other_nodes(self):
        held = threading.Event()
        self.addCleanup(held.set)
        slow = []
        early = []
        def mutate(mid, kind, params, check, extra):
            if kind == 'ping' and extra['deadline']:
                with self.lock:
                    if not slow:
                        slow.append(mid)
                if mid == slow[0]:
                    held.wait(2)
            if kind == 'iperf_client' and not params['reverse'] and not held.is_set():
                early.append(mid)
                if len(early) >= 4:
                    held.set()
        self.mutate = mutate
        run, _ = self.execute('split', n=6)
        self.assertEqual(run['status'], 'finished')
        self.assertTrue(slow)
        self.assertNotIn(slow[0], early)

    def test_bad_prefix_retries_once_and_loss_is_not_retried(self):
        def mutate(mid, kind, params, check, extra):
            if kind == 'ping':
                if extra['deadline']:
                    return 1, 'missing statistics'
                return 1, f"{params['count']} packets transmitted, 0 received, 100% packet loss"
        self.mutate = mutate
        run, items = self.execute('split')
        self.assertEqual(run['status'], 'finished')
        self.assertTrue(all(i['metrics_obj']['loss_pct']==100 for i in items))
        self.assertIn('前置 Ping 无效', run['log'])
        for mid in self.backends[:5]:
            self.assertLessEqual(sum(t[0]==mid and t[1]=='ping' for t in self.trace), 2)

    def test_schedule_persistence_and_comparison(self):
        body = dict(target_id=self.target, backend_ids=self.backends, pipeline_mode='split', ping_cap=5)
        sched = db.create_schedule(scheduler.normalize_schedule(body))
        self.assertEqual(sched['ping_cap'], 5)
        self.assertEqual(scheduler.normalize_schedule({'name': 'rename'}, sched)['pipeline_mode'], 'split')
        with patch.object(runner, 'start_run', return_value=456) as start:
            scheduler.trigger(sched['id'], manual=True)
            self.assertEqual(start.call_args.kwargs['params']['pipeline_mode'], 'split')
        for mode in ('legacy','precise','precise'):
            rid = db.create_run(db.get_machine(self.target), self.backends[:1], pipeline_mode=mode)
            db.record_schedule_run(sched['id'], rid, scheduler.now_str(), status='finished')
        data = scheduler.comparison_data(sched['id'])
        self.assertEqual((data['total_rounds'], data['excluded_rounds']), (2,1))

    def test_preview_is_read_only_and_uses_matching_history(self):
        before = len(db.get_runs())
        data = dict(target_id=self.target, backend_ids=self.backends, pipeline_mode='split')
        r = self.client.post('/api/runs/estimate', json=data)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json['strategy'], 'split')
        self.assertLess(r.json['estimate'], r.json['baseline'])
        self.assertEqual(len(db.get_runs()), before)
        rid = db.create_run(db.get_machine(self.target), self.backends)
        item = db.get_run_items(rid)[0]
        db.update_item(item['id'], status='done', metrics=json.dumps({'lane_seconds': 39}))
        self.assertEqual(self.client.post('/api/runs/estimate', json=data).json['slot'], 39)
        data['udp'] = True
        self.assertEqual(self.client.post('/api/runs/estimate', json=data).json['slot'], 24)
        data['ping_cap'] = -1
        self.assertEqual(self.client.post('/api/runs/estimate', json=data).status_code, 400)

    def test_invalid_options(self):
        for opt in ({'pipeline_mode':'bogus'}, {'ping_cap': 0}, {'ping_cap': 65}, {'ping_cap':'1.5'}):
            with self.assertRaises(ValueError):
                pipeline.options(opt)
            with self.assertRaises(scheduler.InvalidSchedule):
                scheduler.normalize_schedule(dict(target_id=self.target, backend_ids=self.backends, **opt))
        with self.assertRaises(RuntimeError):
            runner.start_run(self.target, self.backends * 2)


if __name__ == '__main__':
    try:
        unittest.main(verbosity=2)
    finally:
        db.get_db().close()
        gc.collect()
        DATA.cleanup()
