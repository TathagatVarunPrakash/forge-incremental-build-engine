import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from forge.engine import Engine, graph_from_spec
from forge.graph import BuildGraph, CycleError, Target
from forge.scheduler import level_makespan, list_schedule, sequential_makespan
from forge.simulator import generate_monorepo


def diamond():
    g = BuildGraph()
    g.add(Target("a", duration=2))
    g.add(Target("b", deps=["a"], duration=3))
    g.add(Target("c", deps=["a"], duration=1))
    g.add(Target("d", deps=["b", "c"], duration=4))
    return g


class TestGraph(unittest.TestCase):
    def test_cycle_detection_shows_path(self):
        g = BuildGraph()
        g.add(Target("x", deps=["y"]))
        g.add(Target("y", deps=["z"]))
        g.add(Target("z", deps=["x"]))
        with self.assertRaises(CycleError) as ctx:
            g.check_acyclic()
        self.assertEqual(ctx.exception.cycle[0], ctx.exception.cycle[-1])
        self.assertIn("x", ctx.exception.cycle)

    def test_self_cycle(self):
        g = BuildGraph(); g.add(Target("a", deps=["a"]))
        with self.assertRaises(CycleError):
            g.check_acyclic()

    def test_unknown_dependency(self):
        g = BuildGraph(); g.add(Target("a", deps=["ghost"]))
        with self.assertRaises(ValueError):
            g.check_acyclic()

    def test_topo_order_valid(self):
        g = generate_monorepo(123)
        pos = {n: i for i, n in enumerate(g.topo_order())}
        for t in g.targets.values():
            for d in t.deps:
                self.assertLess(pos[d], pos[t.name])

    def test_levels(self):
        self.assertEqual(diamond().levels(), [["a"], ["b", "c"], ["d"]])

    def test_dependents_minimal_set(self):
        g = diamond()
        self.assertEqual(g.dependents_of({"c"}), {"c", "d"})
        self.assertEqual(g.dependents_of({"a"}), {"a", "b", "c", "d"})
        self.assertEqual(g.dependents_of({"d"}), {"d"})

    def test_critical_path_hand_graph(self):
        path, total = diamond().critical_path()  # a(2)->b(3)->d(4)
        self.assertEqual(path, ["a", "b", "d"])
        self.assertEqual(total, 9)

    def test_critical_path_lengths(self):
        cp = diamond().critical_path_lengths()
        self.assertEqual(cp["d"], 4)
        self.assertEqual(cp["c"], 5)
        self.assertEqual(cp["a"], 9)


class TestScheduler(unittest.TestCase):
    def test_list_schedule_respects_dependencies(self):
        g = generate_monorepo(99)
        sched = list_schedule(g, workers=4)
        for t in g.targets.values():
            for d in t.deps:
                self.assertLessEqual(sched["finish"][d], sched["start"][t.name] + 1e-9)

    def test_worker_limit_never_exceeded(self):
        g = generate_monorepo(7)
        sched = list_schedule(g, workers=3)
        events = []
        for n in g.targets:
            events.append((sched["start"][n], 1))
            events.append((sched["finish"][n], -1))
        running = peak = 0
        for _, delta in sorted(events, key=lambda e: (e[0], e[1])):
            running += delta
            peak = max(peak, running)
        self.assertLessEqual(peak, 3)

    def test_one_worker_equals_sequential(self):
        g = diamond()
        self.assertAlmostEqual(list_schedule(g, 1)["makespan"],
                               sequential_makespan(g))

    def test_more_workers_never_slower(self):
        g = generate_monorepo(42)
        makespans = [list_schedule(g, w)["makespan"] for w in (1, 2, 4, 8)]
        self.assertEqual(makespans, sorted(makespans, reverse=True))

    def test_list_beats_or_matches_level_barrier(self):
        g = generate_monorepo(42)
        self.assertLessEqual(list_schedule(g, 8)["makespan"],
                             level_makespan(g, 8) + 1e-9)

    def test_makespan_at_least_critical_path(self):
        g = generate_monorepo(42)
        self.assertGreaterEqual(list_schedule(g, 64)["makespan"] + 1e-9,
                                g.critical_path()[1])


SPEC = {"targets": [
    {"name": "util", "inputs": ["src/util.txt"], "output": "build/util.out",
     "command": "minify", "duration": 1},
    {"name": "parser", "deps": ["util"], "inputs": ["src/parser.txt"],
     "output": "build/parser.out", "command": "minify", "duration": 2},
    {"name": "ui", "deps": ["util"], "inputs": ["src/ui.txt"],
     "output": "build/ui.out", "command": "minify", "duration": 1},
    {"name": "app", "deps": ["parser", "ui"], "inputs": ["src/main.txt"],
     "output": "build/app.out", "command": "bundle", "duration": 1},
]}
FILES = {"src/util.txt": "# u\nutil v1\n", "src/parser.txt": "parser v1\n",
         "src/ui.txt": "ui v1\n", "src/main.txt": "main v1\n"}


class TestEngine(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        for rel, content in FILES.items():
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content)
        self.engine = Engine(self.root, graph_from_spec(SPEC))

    def tearDown(self):
        self.tmp.cleanup()

    def test_clean_build_builds_everything(self):
        report = self.engine.build()
        self.assertEqual(sorted(report["rebuilt"]),
                         ["app", "parser", "ui", "util"])
        self.assertTrue((self.root / "build/app.out").exists())

    def test_second_build_is_noop(self):
        self.engine.build()
        report = self.engine.build()
        self.assertEqual(report["rebuilt"], [])
        self.assertEqual(len(report["skipped"]), 4)

    def test_touch_without_content_change_no_rebuild(self):
        self.engine.build()
        os.utime(self.root / "src/util.txt", (2_000_000_000, 2_000_000_000))
        report = self.engine.build()
        self.assertEqual(report["rebuilt"], [])

    def test_leaf_change_rebuilds_only_dependents(self):
        self.engine.build()
        (self.root / "src/ui.txt").write_text("ui v2\n")
        report = self.engine.build()
        self.assertEqual(sorted(report["rebuilt"]), ["app", "ui"])

    def test_core_change_propagates_to_all_dependents(self):
        self.engine.build()
        (self.root / "src/util.txt").write_text("# u\nutil v2\n")
        report = self.engine.build()
        self.assertEqual(sorted(report["rebuilt"]),
                         ["app", "parser", "ui", "util"])

    def test_plan_explains_why(self):
        self.engine.build()
        (self.root / "src/ui.txt").write_text("ui v2\n")
        plan = {r["target"]: r for r in self.engine.plan()}
        self.assertIn("input changed: src/ui.txt", plan["ui"]["reason"])
        self.assertIn("dependency changed: ui", plan["app"]["reason"])
        self.assertEqual(plan["parser"]["action"], "skip")

    def test_cache_hit_on_revert(self):
        self.engine.build()
        (self.root / "src/ui.txt").write_text("ui v2\n")
        self.engine.build()
        (self.root / "src/ui.txt").write_text(FILES["src/ui.txt"])  # revert
        report = self.engine.build()
        self.assertEqual(report["rebuilt"], [])
        self.assertEqual(sorted(report["cache_hits"]), ["app", "ui"])

    def test_output_deleted_restored_from_cache(self):
        self.engine.build()
        (self.root / "build/app.out").unlink()
        report = self.engine.build()
        self.assertEqual(report["cache_hits"], ["app"])
        self.assertTrue((self.root / "build/app.out").exists())

    def test_fingerprint_transitivity(self):
        before = self.engine.fingerprints()
        (self.root / "src/util.txt").write_text("# u\nutil v2\n")
        after = self.engine.fingerprints()
        for name in ("util", "parser", "ui", "app"):
            self.assertNotEqual(before[name]["fingerprint"],
                                after[name]["fingerprint"], name)

    def test_fingerprint_ignores_mtime_and_is_stable(self):
        a = self.engine.fingerprints()
        os.utime(self.root / "src/util.txt", (2_000_000_000, 2_000_000_000))
        b = self.engine.fingerprints()
        self.assertEqual(a, b)

    def test_manifest_persistence_across_engines(self):
        self.engine.build()
        fresh = Engine(self.root, graph_from_spec(SPEC))
        self.assertEqual(fresh.build()["rebuilt"], [])
        manifest = json.loads((self.root / ".forge-manifest.json").read_text())
        self.assertEqual(set(manifest), {"util", "parser", "ui", "app"})

    def test_command_change_rebuilds(self):
        self.engine.build()
        spec2 = json.loads(json.dumps(SPEC))
        spec2["targets"][2]["command"] = "upper"  # ui
        engine2 = Engine(self.root, graph_from_spec(spec2))
        plan = {r["target"]: r for r in engine2.plan()}
        self.assertIn("command changed", plan["ui"]["reason"])

    def test_clean_removes_outputs_keeps_cache(self):
        self.engine.build()
        removed = self.engine.clean()
        self.assertIn("build/app.out", removed)
        report = self.engine.build()  # all from cache
        self.assertEqual(report["rebuilt"], [])
        self.assertEqual(len(report["cache_hits"]), 4)


if __name__ == "__main__":
    unittest.main()
