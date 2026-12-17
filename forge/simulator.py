"""Seeded monorepo simulator + benchmark.

Generates a layered 600-target graph (core libs -> libs -> services -> apps)
with realistic fan-in and duration spread, then measures:
- incremental rebuild set size / simulated time for three change types
- parallel makespan for 1/2/4/8 workers vs sequential and level-by-level
All numbers are computed from the generated graphs; nothing is asserted.
"""
from __future__ import annotations

import json
import random
import statistics
from pathlib import Path

from .graph import BuildGraph, Target
from .scheduler import level_makespan, list_schedule, sequential_makespan

LAYERS = [("core", 40), ("lib", 160), ("svc", 250), ("app", 150)]  # 600 targets


def generate_monorepo(seed: int) -> BuildGraph:
    rng = random.Random(seed)
    g = BuildGraph()
    earlier: list[str] = []
    for layer, count in LAYERS:
        names = []
        for i in range(count):
            name = f"{layer}-{i:03d}"
            if earlier:
                # Fan-in grows with layer; bias deps toward recent layers.
                k = rng.randint(1, 4) if layer == "lib" else rng.randint(2, 6)
                pool = earlier[-220:] if len(earlier) > 220 else earlier
                deps = sorted(rng.sample(pool, min(k, len(pool))))
            else:
                deps = []
            duration = round(rng.lognormvariate(0.4, 0.7), 3)  # ~0.3-6 s, long tail
            g.add(Target(name=name, deps=deps, duration=duration))
            names.append(name)
        earlier.extend(names)
    g.check_acyclic()
    return g


def _pick(graph: BuildGraph, prefix: str, want: str) -> str:
    """Pick a representative target in a layer by dependent count."""
    cands = [n for n in graph.targets if n.startswith(prefix)]
    scored = sorted(cands, key=lambda n: len(graph.dependents_of({n})))
    if want == "min":
        return scored[0]
    if want == "median":
        return scored[len(scored) // 2]
    return scored[-1]


def benchmark(n_repos: int = 20, seed_start: int = 7000) -> dict:
    scenarios = {
        "one_app_file": ("app-", "min"),
        "one_lib_change": ("lib-", "median"),
        "one_core_change": ("core-", "median"),
    }
    agg: dict[str, list[dict]] = {k: [] for k in scenarios}
    scaling: dict[int, list[float]] = {w: [] for w in (1, 2, 4, 8)}
    level8, seq_all, cp_all = [], [], []

    for s in range(n_repos):
        g = generate_monorepo(seed_start + s)
        seq = sequential_makespan(g)
        seq_all.append(seq)
        cp_all.append(g.critical_path()[1])
        level8.append(level_makespan(g, 8))
        for w in scaling:
            scaling[w].append(list_schedule(g, w)["makespan"])
        for key, (prefix, want) in scenarios.items():
            changed = _pick(g, prefix, want)
            dirty = g.dependents_of({changed})
            inc_time = list_schedule(g, 8, subset=dirty)["makespan"]
            lvl_time = level_makespan(g, 8, subset=dirty)
            agg[key].append({
                "changed": changed,
                "rebuilt": len(dirty),
                "rebuilt_pct": 100.0 * len(dirty) / len(g),
                "incremental_makespan_s": inc_time,
                "time_saved_pct_vs_full_sequential": 100.0 * (1 - inc_time / seq),
                "level_makespan_s": lvl_time,
                "list_vs_level_pct_faster": 100.0 * (1 - inc_time / lvl_time) if lvl_time else 0.0,
            })

    def med(rows, key):
        return round(statistics.median(r[key] for r in rows), 2)

    result = {
        "config": {"monorepos": n_repos, "targets_per_repo": 600,
                   "layers": dict(LAYERS), "seed_start": seed_start,
                   "data": "seeded synthetic monorepo graphs (forge.simulator)"},
        "full_build": {
            "sequential_makespan_s_median": round(statistics.median(seq_all), 1),
            "critical_path_s_median": round(statistics.median(cp_all), 1),
            "level_by_level_8w_s_median": round(statistics.median(level8), 1),
            "list_schedule_makespan_s_median": {
                str(w): round(statistics.median(v), 1) for w, v in scaling.items()},
            "speedup_8w_vs_sequential": round(
                statistics.median(seq_all) / statistics.median(scaling[8]), 2),
            "list_vs_level_8w_pct_faster": round(
                100.0 * (1 - statistics.median(scaling[8]) / statistics.median(level8)), 1),
        },
        "incremental": {
            key: {"rebuilt_targets_median": med(rows, "rebuilt"),
                  "rebuilt_pct_median": med(rows, "rebuilt_pct"),
                  "incremental_makespan_s_median": med(rows, "incremental_makespan_s"),
                  "time_saved_pct_median": med(rows, "time_saved_pct_vs_full_sequential"),
                  "level_makespan_s_median": med(rows, "level_makespan_s"),
                  "list_vs_level_pct_faster_median": med(rows, "list_vs_level_pct_faster")}
            for key, rows in agg.items()
        },
    }
    return result


def write_svg(results: dict, path: Path) -> None:
    """Small dependency-free SVG bar chart (text, renders on GitHub)."""
    inc = results["incremental"]
    labels = [("One app file", inc["one_app_file"]["rebuilt_pct_median"]),
              ("One lib change", inc["one_lib_change"]["rebuilt_pct_median"]),
              ("One core change", inc["one_core_change"]["rebuilt_pct_median"]),
              ("Full rebuild", 100.0)]
    W, H, base, top = 640, 340, 290, 40
    maxv = 100.0
    bars = []
    for i, (label, v) in enumerate(labels):
        x = 70 + i * 140
        h = (base - top) * v / maxv
        color = "#6b7280" if label == "Full rebuild" else "#b45309"
        bars.append(
            f'<rect x="{x}" y="{base - h:.1f}" width="80" height="{h:.1f}" fill="{color}"/>'
            f'<text x="{x + 40}" y="{base - h - 8:.1f}" text-anchor="middle" '
            f'font-size="14" font-weight="bold">{v:.1f}%</text>'
            f'<text x="{x + 40}" y="{base + 22}" text-anchor="middle" '
            f'font-size="12">{label}</text>')
    svg = f'''<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" font-family="sans-serif">
<rect width="{W}" height="{H}" fill="white"/>
<text x="{W//2}" y="24" text-anchor="middle" font-size="15" font-weight="bold">Forge: targets rebuilt after a change (600-target monorepo, median of {results["config"]["monorepos"]})</text>
<line x1="50" y1="{base}" x2="{W-20}" y2="{base}" stroke="#333"/>
{''.join(bars)}
</svg>
'''
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(svg)


def save_benchmark(out_dir: str | Path = "results", n_repos: int = 20) -> dict:
    results = benchmark(n_repos=n_repos)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "benchmark.json").write_text(json.dumps(results, indent=2) + "\n")
    write_svg(results, out / "benchmark.svg")
    return results
