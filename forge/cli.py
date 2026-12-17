"""Forge CLI: build / plan / clean / demo / benchmark.

A project is a directory containing forge.json:
  {"targets": [{"name": "lib", "deps": [], "inputs": ["src/lib.txt"],
                "output": "build/lib.out", "command": "minify", "duration": 2.0}]}
"""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from .engine import Engine, graph_from_spec
from .scheduler import list_schedule, sequential_makespan
from .simulator import save_benchmark

SPEC = "forge.json"


def load_engine(root: str) -> Engine:
    spec_path = Path(root) / SPEC
    if not spec_path.exists():
        raise SystemExit(f"no {SPEC} in {root} (run `python -m forge demo` first)")
    return Engine(root, graph_from_spec(json.loads(spec_path.read_text())))


def cmd_plan(args) -> int:
    engine = load_engine(args.root)
    rows = engine.plan()
    dirty = {r["target"] for r in rows if r["action"] != "skip"}
    for r in rows:
        mark = {"build": "BUILD", "cache": "CACHE", "skip": "skip "}[r["action"]]
        print(f"[{mark}] {r['target']:<24} {r['reason']}")
    if dirty:
        sched = list_schedule(engine.graph, args.workers, subset=dirty)
        print(f"\n{len(dirty)}/{len(rows)} targets to rebuild; simulated makespan "
              f"with {args.workers} workers: {sched['makespan']:.1f}s "
              f"(sequential dirty set: {sequential_makespan(engine.graph, dirty):.1f}s)")
    else:
        print("\nNothing to do — everything is up to date.")
    return 0


def cmd_build(args) -> int:
    engine = load_engine(args.root)
    t0 = time.perf_counter()
    report = engine.build()
    dt = time.perf_counter() - t0
    for name in report["rebuilt"]:
        print(f"[BUILD] {name}")
    for name in report["cache_hits"]:
        print(f"[CACHE] {name} (restored, not rebuilt)")
    print(f"\nbuilt {len(report['rebuilt'])}, cache hits {len(report['cache_hits'])}, "
          f"up to date {len(report['skipped'])}  ({dt*1000:.0f} ms)")
    return 0


def cmd_clean(args) -> int:
    engine = load_engine(args.root)
    removed = engine.clean(include_cache=args.cache)
    print("removed: " + (", ".join(removed) if removed else "nothing"))
    return 0


DEMO_FILES = {
    "src/util.txt": "# utility helpers\ndef add(a, b):\n    return a + b\n",
    "src/parser.txt": "# parser\ndef parse(text):\n    return text.split()\n",
    "src/ui.txt": "# ui\ndef render(items):\n    return ', '.join(items)\n",
    "src/main.txt": "# entry point\nprint(render(parse('hello forge')))\n",
    "assets/banner.txt": "FORGE DEMO\n",
}
DEMO_SPEC = {"targets": [
    {"name": "util", "inputs": ["src/util.txt"], "output": "build/util.out",
     "command": "minify", "duration": 1.0},
    {"name": "parser", "deps": ["util"], "inputs": ["src/parser.txt"],
     "output": "build/parser.out", "command": "minify", "duration": 2.0},
    {"name": "ui", "deps": ["util"], "inputs": ["src/ui.txt"],
     "output": "build/ui.out", "command": "minify", "duration": 1.5},
    {"name": "banner", "inputs": ["assets/banner.txt"], "output": "build/banner.out",
     "command": "upper", "duration": 0.5},
    {"name": "app", "deps": ["parser", "ui", "banner"], "inputs": ["src/main.txt"],
     "output": "build/app.out", "command": "bundle", "duration": 1.0},
]}


def cmd_demo(args) -> int:
    root = Path(args.root)
    for rel, content in DEMO_FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    (root / SPEC).write_text(json.dumps(DEMO_SPEC, indent=1))
    engine = load_engine(str(root))

    def show(title, report):
        print(f"\n== {title} ==")
        print(f"rebuilt={report['rebuilt']} cache_hits={report['cache_hits']} "
              f"up_to_date={report['skipped']}")

    show("1. clean build (everything)", engine.build())

    # Touch a file: mtime changes, content does not. Make would rebuild.
    os.utime(root / "src/util.txt", None)
    show("2. after `touch src/util.txt` (no content change)", engine.build())

    (root / "src/ui.txt").write_text(DEMO_FILES["src/ui.txt"] + "# v2\ndef footer():\n    return 'bye'\n")
    print("\n== 3. plan after editing src/ui.txt (why?) ==")
    for r in engine.plan():
        if r["action"] != "skip":
            print(f"[{r['action'].upper()}] {r['target']}: {r['reason']}")
    show("   build", engine.build())

    (root / "src/ui.txt").write_text(DEMO_FILES["src/ui.txt"])  # revert
    show("4. after reverting src/ui.txt (cache should serve it)", engine.build())
    print(f"\nDemo project at {root}/ — try: python -m forge plan --root {root}")
    return 0


def cmd_benchmark(args) -> int:
    results = save_benchmark(args.out, n_repos=args.repos)
    print(json.dumps(results, indent=2))
    print(f"\nwrote {args.out}/benchmark.json and {args.out}/benchmark.svg")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="forge", description="Incremental build engine")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in [("plan", cmd_plan), ("build", cmd_build), ("clean", cmd_clean)]:
        p = sub.add_parser(name)
        p.add_argument("--root", default=".")
        p.set_defaults(fn=fn)
    sub.choices["plan"].add_argument("--workers", type=int, default=8)
    sub.choices["clean"].add_argument("--cache", action="store_true",
                                       help="also delete the content-addressed cache")
    p = sub.add_parser("demo"); p.add_argument("--root", default="forge-demo")
    p.set_defaults(fn=cmd_demo)
    p = sub.add_parser("benchmark")
    p.add_argument("--out", default="results"); p.add_argument("--repos", type=int, default=20)
    p.set_defaults(fn=cmd_benchmark)
    args = ap.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
