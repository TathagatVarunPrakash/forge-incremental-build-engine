# Forge — an incremental build engine

![Targets rebuilt after a change](results/benchmark.svg)

Monorepo and CI builds waste enormous time rebuilding everything after a
one-line change. Timestamp-based tools (Make) rebuild when a file is merely
*touched*, miss changes whose mtime goes backwards (branch switches, clock
skew), and cannot explain *why* something rebuilt. Naive parallel builds add
a barrier between dependency levels, so one slow target stalls everything
behind it.

Forge is a small build engine, in pure Python with no dependencies, built
around the ideas that fix this in systems like Bazel and Buck:

- **Merkle content-hash fingerprints.** A target's fingerprint is SHA-256 over
  its command, its inputs' content hashes, and its dependencies'
  fingerprints. A change anywhere below a target changes its fingerprint;
  touching a file without changing its bytes changes nothing.
- **Minimal rebuild sets.** Dirty propagation over the reverse graph finds
  exactly the targets that must rebuild — and `forge plan` explains why, per
  target ("input changed: src/ui.txt", "dependency changed: ui").
- **Critical-path list scheduling.** Ready targets are prioritised by the
  longest duration-weighted path to a sink, so long chains start early
  instead of being discovered late.
- **Content-addressed cache.** Outputs are stored by fingerprint. Revert a
  change (or switch back to a branch) and the old outputs are restored, not
  rebuilt.

## Measured results

Seeded simulator: 20 synthetic monorepos, 600 targets each
(core 40 → lib 160 → svc 250 → app 150, lognormal durations). Medians;
full data in [`results/benchmark.json`](results/benchmark.json), regenerate
with `python -m forge benchmark`.

**Incremental rebuilds (8 workers):**

| Change | Targets rebuilt | % of repo | Simulated time | vs full sequential build |
|---|---|---|---|---|
| One app file | 1 | 0.17% | 1.5 s | 99.9% saved |
| One library change | 17 | 2.83% | 7.3 s | 99.4% saved |
| One core-library change | 151 | 25.1% | 36.2 s | 96.8% saved |
| Full rebuild (sequential) | 600 | 100% | 1,144 s | — |

**Parallel full build (makespan, median):** 1 worker 1,144 s · 2 workers
572 s · 4 workers 286 s · 8 workers 143 s. Scaling is near-linear here
because the graph is wide — its critical path is only 26 s, so workers, not
dependencies, are the bottleneck. Where the graph is narrow, scheduling
strategy matters: on the dirty subgraph of a library change, critical-path
list scheduling finishes **15.5% faster** than level-by-level barriers
(7.3 s vs 9.0 s), because targets start the moment their dependencies finish
instead of waiting for a whole level.

These are simulated durations on synthetic graphs — they measure the
algorithms, not any real codebase. The demo below runs on real files.

## Demo (real files, 30 seconds)

```bash
python -m forge demo
```

```
== 1. clean build (everything) ==
rebuilt=['banner', 'util', 'parser', 'ui', 'app'] cache_hits=[] up_to_date=[]

== 2. after `touch src/util.txt` (no content change) ==
rebuilt=[] cache_hits=[] up_to_date=['banner', 'util', 'parser', 'ui', 'app']

== 3. plan after editing src/ui.txt (why?) ==
[BUILD] ui: input changed: src/ui.txt
[BUILD] app: dependency changed: ui

== 4. after reverting src/ui.txt (cache should serve it) ==
rebuilt=[] cache_hits=['ui', 'app'] up_to_date=['banner', 'util', 'parser']
```

## Usage

A project is a directory with a `forge.json` (see
[`examples/sample-project`](examples/sample-project)):

```json
{"targets": [
  {"name": "util", "inputs": ["src/util.txt"], "output": "build/util.out",
   "command": "minify", "duration": 1.0},
  {"name": "app", "deps": ["util"], "inputs": ["src/main.txt"],
   "output": "build/app.out", "command": "bundle", "duration": 1.0}
]}
```

```bash
python -m forge plan  --root examples/sample-project   # dry-run: what + why
python -m forge build --root examples/sample-project
python -m forge clean --root examples/sample-project   # --cache also drops cache
python -m forge benchmark                              # results/benchmark.{json,svg}
python -m unittest discover -s tests                   # 27 tests
```

Builtin actions are deterministic file transforms (`concat`, `upper`,
`minify`, `bundle`) so the engine is self-contained; the graph, fingerprint,
cache and scheduling layers are action-agnostic.

## Architecture

```mermaid
flowchart LR
    A[forge.json<br/>targets, deps, inputs] --> B[BuildGraph<br/>cycle check, topo order]
    B --> C[Fingerprints<br/>SHA-256 Merkle hash]
    C --> D{Compare with<br/>manifest}
    D -->|unchanged| E[Skip]
    D -->|changed, in cache| F[Restore from<br/>content-addressed cache]
    D -->|changed| G[Dirty set via<br/>reverse-graph BFS]
    G --> H[List scheduler<br/>critical-path heap]
    H --> I[Execute actions<br/>store outputs by fingerprint]
    I --> J[Update manifest]
```

## Algorithms and complexity

| Piece | Algorithm | Complexity |
|---|---|---|
| Cycle detection | DFS, white/grey/black coloring, reports the cycle path | O(V + E) |
| Topological order | Kahn's algorithm with a heap tie-break | O((V + E) log V) |
| Fingerprints | SHA-256 over command + input hashes + dep fingerprints | O(total input bytes + E) |
| Dirty propagation | BFS on the reverse graph from changed targets | O(V + E) worst case |
| Critical path | Longest-path DP in reverse topological order | O(V + E) |
| List scheduling | Event-driven simulation, ready heap by critical-path length | O((V + E) log V) |

## Design decisions

- **Content hashes, not timestamps.** Hashing costs a read of every input,
  but it is correct under touches, branch switches and clock skew, and it is
  what makes the cache and the "why" explanations possible. Make's model
  cannot distinguish "touched" from "changed".
- **Transitive (Merkle) fingerprints** mean one comparison per target decides
  rebuild-or-skip, and the manifest diff directly yields the reason: which
  input or which dependency changed.
- **Cache keyed by fingerprint, not by target name.** Two targets with
  identical inputs and command share an entry, and reverting a change is a
  cache hit — the same property that makes Bazel's remote cache effective.
- **Scheduling simulated, execution sequential.** The scheduler is a pure
  function over duration estimates, so makespan claims are testable without
  flaky timing; a real executor would dispatch in the computed order.

## Limitations

- Actions are builtin deterministic transforms, not arbitrary shell commands;
  there is no sandboxing, so undeclared inputs (the classic build-correctness
  hole) are not detected.
- Duration estimates are inputs, not learned from history.
- The cache is a local directory; no remote/shared cache or eviction policy.
- Benchmark graphs are synthetic and layered; real monorepos have messier
  dependency shapes, and real actions have I/O and variance this model omits.

## Future work

- Shell actions with declared inputs/outputs and sandbox enforcement
- Remote cache (HTTP) shared across CI workers
- Learned duration estimates from build history for better scheduling
- Watch mode: filesystem events feeding the dirty-propagation BFS
- Dynamic dependencies (dep-files emitted by actions, like compiler `.d` files)

## Tests

27 unit tests: cycle paths, topo-order validity on a 600-target graph,
touch-without-change, leaf vs core propagation, cache hit on revert,
deleted-output restore, fingerprint transitivity and mtime-independence,
manifest persistence, scheduler dependency/worker-limit invariants, and
critical-path correctness on a hand-checkable graph.
