"""Parallel scheduling simulation.

Three strategies over the same DAG and duration estimates:
- sequential: one worker, topological order (makespan = sum of durations)
- level-by-level: barrier between topological levels (what naive parallel
  build scripts do — a level waits for its slowest target)
- list scheduling: a target starts as soon as its deps finish and a worker
  is free; ready targets are prioritised by critical-path length via a heap.
"""
from __future__ import annotations

import heapq
from collections import defaultdict

from .graph import BuildGraph


def sequential_makespan(graph: BuildGraph, subset: set[str] | None = None) -> float:
    names = subset if subset is not None else set(graph.targets)
    return sum(graph.targets[n].duration for n in names)


def level_makespan(graph: BuildGraph, workers: int,
                   subset: set[str] | None = None) -> float:
    if workers < 1:
        raise ValueError("workers must be >= 1")
    names = subset if subset is not None else set(graph.targets)
    total = 0.0
    for level in graph.levels():
        tasks = sorted((graph.targets[n].duration for n in level if n in names),
                       reverse=True)
        # Greedy assignment within the level, then a barrier.
        loads = [0.0] * workers
        for d in tasks:
            i = min(range(workers), key=lambda k: loads[k])
            loads[i] += d
        total += max(loads) if tasks else 0.0
    return total


def list_schedule(graph: BuildGraph, workers: int,
                  subset: set[str] | None = None) -> dict:
    """Event-driven list scheduling. Returns makespan + per-target start/finish.

    Dependencies outside `subset` are treated as already built (incremental
    rebuilds only schedule the dirty set).
    """
    if workers < 1:
        raise ValueError("workers must be >= 1")
    names = set(graph.targets) if subset is None else set(subset)
    if not names:
        return {"makespan": 0.0, "start": {}, "finish": {}}
    cp = graph.critical_path_lengths()
    rev = graph.reverse_graph()
    remaining_deps = {n: sum(1 for d in graph.targets[n].deps if d in names)
                      for n in names}
    ready: list[tuple[float, str]] = []          # heap by -critical_path
    for n in names:
        if remaining_deps[n] == 0:
            heapq.heappush(ready, (-cp[n], n))
    running: list[tuple[float, str]] = []        # heap by finish time
    start: dict[str, float] = {}
    finish: dict[str, float] = {}
    now = 0.0
    free = workers
    done = 0
    while done < len(names):
        while ready and free > 0:
            _, n = heapq.heappop(ready)
            start[n] = now
            finish[n] = now + graph.targets[n].duration
            heapq.heappush(running, (finish[n], n))
            free -= 1
        if not running:  # pragma: no cover - cycle would have raised earlier
            raise RuntimeError("scheduler deadlock (cycle?)")
        now = running[0][0]
        while running and running[0][0] == now:
            _, n = heapq.heappop(running)
            free += 1
            done += 1
            for m in rev.get(n, []):
                if m in names:
                    remaining_deps[m] -= 1
                    if remaining_deps[m] == 0:
                        heapq.heappush(ready, (-cp[m], m))
    return {"makespan": max(finish.values()), "start": start, "finish": finish}
