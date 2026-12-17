"""Build graph: DAG of targets, cycle detection, topo order, critical path."""
from __future__ import annotations

import heapq
from collections import defaultdict, deque
from dataclasses import dataclass, field


@dataclass
class Target:
    name: str
    deps: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)   # paths relative to project root
    output: str | None = None                          # path relative to project root
    command: str = "concat"                            # builtin action name
    duration: float = 1.0                              # estimated seconds (scheduling)


class CycleError(ValueError):
    def __init__(self, cycle: list[str]):
        self.cycle = cycle
        super().__init__("dependency cycle detected: " + " -> ".join(cycle))


class BuildGraph:
    def __init__(self):
        self.targets: dict[str, Target] = {}

    def add(self, target: Target) -> None:
        if target.name in self.targets:
            raise ValueError(f"duplicate target: {target.name}")
        self.targets[target.name] = target

    def __len__(self) -> int:
        return len(self.targets)

    def _validate_deps(self) -> None:
        for t in self.targets.values():
            for d in t.deps:
                if d not in self.targets:
                    raise ValueError(f"target {t.name!r} depends on unknown target {d!r}")

    def check_acyclic(self) -> None:
        """DFS with white/grey/black coloring; raises CycleError with the path."""
        self._validate_deps()
        WHITE, GREY, BLACK = 0, 1, 2
        color = {n: WHITE for n in self.targets}
        stack: list[str] = []

        def visit(node: str) -> None:
            color[node] = GREY
            stack.append(node)
            for dep in self.targets[node].deps:
                if color[dep] == GREY:
                    i = stack.index(dep)
                    raise CycleError(stack[i:] + [dep])
                if color[dep] == WHITE:
                    visit(dep)
            stack.pop()
            color[node] = BLACK

        for name in self.targets:
            if color[name] == WHITE:
                visit(name)

    def reverse_graph(self) -> dict[str, list[str]]:
        """dep -> [targets that depend on it]"""
        rev: dict[str, list[str]] = defaultdict(list)
        for t in self.targets.values():
            for d in t.deps:
                rev[d].append(t.name)
        return dict(rev)

    def topo_order(self) -> list[str]:
        """Kahn's algorithm; deterministic (alphabetical tie-break via heap)."""
        self.check_acyclic()
        indeg = {n: len(t.deps) for n, t in self.targets.items()}
        rev = self.reverse_graph()
        heap = [n for n, d in indeg.items() if d == 0]
        heapq.heapify(heap)
        order = []
        while heap:
            n = heapq.heappop(heap)
            order.append(n)
            for m in rev.get(n, []):
                indeg[m] -= 1
                if indeg[m] == 0:
                    heapq.heappush(heap, m)
        return order

    def levels(self) -> list[list[str]]:
        """Topological levels: level k = targets whose longest dep chain is k."""
        level: dict[str, int] = {}
        for n in self.topo_order():
            deps = self.targets[n].deps
            level[n] = 0 if not deps else 1 + max(level[d] for d in deps)
        out: list[list[str]] = [[] for _ in range(max(level.values(), default=-1) + 1)]
        for n, lv in level.items():
            out[lv].append(n)
        return [sorted(x) for x in out]

    def dependents_of(self, changed: set[str]) -> set[str]:
        """Reverse-graph BFS: everything that transitively depends on `changed`
        (including `changed` itself) — the minimal rebuild set."""
        rev = self.reverse_graph()
        seen = set(changed)
        queue = deque(changed)
        while queue:
            n = queue.popleft()
            for m in rev.get(n, []):
                if m not in seen:
                    seen.add(m)
                    queue.append(m)
        return seen

    def critical_path_lengths(self) -> dict[str, float]:
        """Longest duration-weighted path from each target to a sink, inclusive.
        Used as the list-scheduling priority: start long chains early."""
        rev = self.reverse_graph()
        cp: dict[str, float] = {}
        for n in reversed(self.topo_order()):
            succ = rev.get(n, [])
            cp[n] = self.targets[n].duration + (max(cp[s] for s in succ) if succ else 0.0)
        return cp

    def critical_path(self) -> tuple[list[str], float]:
        """One longest path through the graph and its total duration."""
        rev = self.reverse_graph()
        cp = self.critical_path_lengths()
        if not cp:
            return [], 0.0
        node = max(cp, key=lambda n: cp[n])
        path = [node]
        while True:
            succ = rev.get(node, [])
            if not succ:
                break
            node = max(succ, key=lambda s: cp[s])
            path.append(node)
        return path, cp[path[0]]
