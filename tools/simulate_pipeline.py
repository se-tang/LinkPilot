"""Offline LinkPilot scheduling model. No network, DB or Agent calls; times in seconds."""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.pipeline import project  # noqa: E402


def simulate(n, slot, count, mode, cap=12, guard=15, overhead=0, minimum=20):
    end, spans = project(n, slot, count, mode, cap, guard, overhead, minimum)
    validate(spans, n, count, n if mode == 'legacy' else cap, guard)
    return end, spans


def validate(spans, n, count, cap, guard):
    by_node = [[] for _ in range(n)]
    events = []
    for s in spans:
        by_node[s.node].append(s)
        if s.kind != 'iperf':
            events.extend([(s.start, 1), (s.end, -1)])
    used = 0
    for _, delta in sorted(events):
        used += delta
        assert 0 <= used <= cap
    last = 0
    for group in by_node:
        iperf, *pings = group
        assert iperf.start == last and iperf.end > last
        last = iperf.end
        assert 1 <= len(pings) <= 2 and sum(s.packets for s in pings) == count
        for p in pings:
            assert p.packets > 0 and p.start < p.end
            if p.kind == 'pre':
                assert p.end + guard <= iperf.start
            else:
                assert p.start >= iperf.end


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name, default in [('nodes', 10), ('slot', 30), ('count', 200), ('cap', 12),
                          ('guard', 15), ('overhead', 0), ('minimum', 20)]:
        p.add_argument('--' + name, type=int, default=default)
    p.add_argument('--detail', action='store_true')
    a = p.parse_args()
    if min(a.nodes, a.slot, a.count, a.cap, a.minimum) < 1 or min(a.guard, a.overhead) < 0:
        p.error('nodes, slot, count, cap and minimum must be positive; other values nonnegative')
    for mode in ('legacy', 'whole', 'split'):
        end, spans = simulate(a.nodes, a.slot, a.count, mode, a.cap, a.guard,
                              a.overhead, a.minimum)
        if mode == 'legacy':
            baseline = end
        print(f'{mode:6s}  {end:5d}s   saved {1 - end / baseline:6.1%}')
        if a.detail:
            for i in range(a.nodes):
                row = sorted((s for s in spans if s.node == i), key=lambda s: s.start)
                print(f'  #{i + 1:02d}', '  '.join(f'{s.kind} {s.start}-{s.end}' for s in row))


if __name__ == '__main__':
    main()
