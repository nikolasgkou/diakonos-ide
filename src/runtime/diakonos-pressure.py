#!/usr/bin/env python3
"""Replay workload selection under memory pressure without stopping live units."""
from dataclasses import dataclass
import json
import sys

ORDER = {'browser': 0, 'agent': 1, 'ide': 2}


@dataclass(frozen=True)
class Workload:
    unit: str
    invocation: str
    kind: str
    memory_bytes: int


class PressurePolicy:
    def __init__(self, min_pressure_seconds, settle_seconds):
        self.min_pressure_seconds = min_pressure_seconds
        self.settle_seconds = settle_seconds
        self.pressure_since = None
        self.last_sample = None
        self.pending = None
        self.settle_until = 0

    def choose(self, now, under_pressure, workloads):
        """Return at most one candidate and wait for its exit before escalating."""
        if self.last_sample is not None and now <= self.last_sample:
            raise ValueError('Pressure sample times must increase')
        self.last_sample = now
        active = {(item.unit, item.invocation): item for item in workloads}
        if self.pending is not None:
            if self.pending in active:
                return None
            self.pending = None
            self.settle_until = now + self.settle_seconds
            self.pressure_since = None
        if not under_pressure:
            self.pressure_since = None
            return None
        if now < self.settle_until:
            return None
        if self.pressure_since is None:
            self.pressure_since = now
        if not active or now - self.pressure_since < self.min_pressure_seconds:
            return None
        candidate = min(active.values(), key=lambda item: (ORDER[item.kind], -item.memory_bytes, item.unit))
        self.pending = candidate.unit, candidate.invocation
        self.pressure_since = None
        return candidate


def main():
    policy = PressurePolicy(min_pressure_seconds=5, settle_seconds=3)
    for line in sys.stdin:
        sample = json.loads(line)
        candidate = policy.choose(sample['seconds'], sample['under_pressure'],
                                  [Workload(**item) for item in sample['workloads']])
        print(json.dumps({'seconds': sample['seconds'], 'stop': candidate.unit if candidate else None,
                          'invocation': candidate.invocation if candidate else None}))


if __name__ == '__main__':
    main()
