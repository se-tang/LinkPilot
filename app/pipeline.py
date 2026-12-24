"""Pure scheduling rules shared by the live coordinator and offline simulator.

All times are durations in seconds. Predictions never release a resource: only
an actual completion can free an Agent, a ping slot, or the throughput lane.
"""
import heapq
import math
from collections import deque
from dataclasses import dataclass

MODES = {'whole': '均衡', 'split': '智能快速', 'precise': '精准隔离', 'legacy': '原流程'}
MIN_SEGMENT = 20
GUARD = 15
OVERHEAD = 3


def options(data):
    mode = str(data.get('pipeline_mode', 'whole'))
    if mode not in MODES:
        raise ValueError('无效的测试调度模式')
    try:
        cap = int(str(data.get('ping_cap', 12)))
    except (TypeError, ValueError):
        cap = 0
    if not 1 <= cap <= 64:
        raise ValueError('Ping 并发上限需在 1–64 之间')
    return {'pipeline_mode': mode, 'ping_cap': cap}


def prefix(mode, count, window, guard=GUARD, overhead=OVERHEAD, minimum=MIN_SEGMENT):
    """An Agent cannot pause ping. Leave enough time for reporting and handoff."""
    if mode not in ('whole', 'split'):
        return 0
    budget = math.floor(window - guard - overhead)
    if budget >= count:
        return count
    size = min(budget, count - minimum)
    return size if mode == 'split' and size >= minimum else 0


@dataclass(frozen=True)
class Span:
    node: int
    kind: str
    start: int
    end: int
    packets: int = 0


def project(n, slot, count, mode, cap=12, guard=GUARD, overhead=OVERHEAD, minimum=MIN_SEGMENT):
    """Event simulation for uniform lane slots. 'post' is legacy with a cap."""
    if mode not in (*MODES, 'post') or min(n, slot, count, cap, minimum) < 1 or min(guard, overhead) < 0:
        raise ValueError('无效的调度推演参数')
    if mode == 'legacy':
        cap = n
    spans = [Span(i, 'iperf', i * slot, (i + 1) * slot) for i in range(n)]
    remaining = [count] * n
    goal = max(n * slot, min(n, 2) * slot + count + overhead)
    active, post = [], deque()
    now = finished = 0
    candidate = 2 if mode in ('whole', 'split') else n
    while True:
        while active and active[0] <= now:
            heapq.heappop(active)
        while finished < n and (finished + 1) * slot <= now:
            if remaining[finished]:
                post.append(finished)
            finished += 1
        while len(active) < cap and (post or candidate < n):
            if mode == 'precise' and finished < n:
                break
            if post:
                i = post.popleft()
                kind, packets = 'post', remaining[i]
            else:
                i = candidate
                candidate += 1
                if i <= finished + 1 or (i + 1) * slot + count + overhead <= goal:
                    continue
                packets = prefix(mode, count, i * slot - now, guard, overhead, minimum)
                if not packets:
                    continue
                kind = 'pre'
            end = now + packets + overhead
            remaining[i] -= packets
            spans.append(Span(i, kind, now, end, packets))
            heapq.heappush(active, end)
        if finished == n and not active:
            break
        next_lane = (finished + 1) * slot if finished < n else math.inf
        now = min(next_lane, active[0] if active else math.inf)
    return now, spans


def recommend(n, slot, count, requested, cap):
    """Never relax a configured cap to match the old unlimited baseline."""
    choices = ['post', 'whole', 'split'][:{'whole': 2, 'split': 3}.get(requested, 0)]
    costs = {m: project(n, slot, count, m, cap)[0] for m in choices or [requested]}
    best = min(costs, key=costs.get)
    if best == 'split':
        continuous = min(('post', 'whole'), key=costs.get)
        if costs[continuous] - costs[best] < max(10, costs[continuous] * .05):
            best = continuous
    return best, costs[best], n * slot + count + OVERHEAD


class Forecast:
    """Bounded rolling samples. Use fast lane / slow ping estimates for admission."""
    def __init__(self, initial, samples=()):
        self.initial = initial
        self.slots = deque(samples, maxlen=24)
        self.overheads = deque(maxlen=24)

    @property
    def slot(self):
        return self._quantile(self.slots, .5, self.initial)

    @property
    def safe_slot(self):
        return min(self.slot, self._quantile(self.slots, .2, self.initial))

    @property
    def overhead(self):
        return max(OVERHEAD, self._quantile(self.overheads, .95, OVERHEAD))

    @staticmethod
    def _quantile(values, q, default):
        if not values:
            return default
        return max(1, math.ceil(sorted(values)[math.ceil(len(values) * q) - 1]))
