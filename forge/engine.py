"""Incremental engine: Merkle fingerprints, manifest, content-addressed cache.

A target's fingerprint is SHA-256 over its command, the content hashes of its
inputs, and the fingerprints of its dependencies — so a change anywhere below
a target changes the target's fingerprint (Merkle-style transitivity), while
touching a file without changing its bytes changes nothing. That is the core
difference from timestamp-based tools like Make.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path

from .graph import BuildGraph, Target

MANIFEST_NAME = ".forge-manifest.json"
CACHE_DIR = ".forge-cache"


def hash_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# --- builtin deterministic actions: (input bytes list, dep output bytes) -> bytes
def _concat(inputs, deps):
    return b"\n".join(deps + inputs)


def _upper(inputs, deps):
    return b"\n".join(deps + inputs).upper()


def _minify(inputs, deps):
    lines = []
    for blob in deps + inputs:
        for line in blob.decode("utf-8", "replace").splitlines():
            s = line.strip()
            if s and not s.startswith("#"):
                lines.append(s)
    return ("\n".join(lines) + "\n").encode()


def _bundle(inputs, deps):
    body = b"\n".join(deps + inputs)
    header = f"// forge bundle sha256={hash_bytes(body)[:16]} bytes={len(body)}\n"
    return header.encode() + body


ACTIONS = {"concat": _concat, "upper": _upper, "minify": _minify, "bundle": _bundle}


class Engine:
    def __init__(self, root: str | Path, graph: BuildGraph):
        self.root = Path(root)
        self.graph = graph
        self.manifest_path = self.root / MANIFEST_NAME
        self.cache_dir = self.root / CACHE_DIR

    # ---------- fingerprints ----------
    def fingerprints(self) -> dict[str, dict]:
        """name -> {fingerprint, command, inputs:{path:hash}, deps:{dep:fp}}"""
        out: dict[str, dict] = {}
        for name in self.graph.topo_order():
            t = self.graph.targets[name]
            input_hashes = {}
            for rel in t.inputs:
                p = self.root / rel
                if not p.exists():
                    raise FileNotFoundError(f"target {name}: missing input {rel}")
                input_hashes[rel] = hash_file(p)
            dep_fps = {d: out[d]["fingerprint"] for d in t.deps}
            h = hashlib.sha256()
            h.update(t.command.encode())
            for rel in sorted(input_hashes):
                h.update(rel.encode()); h.update(input_hashes[rel].encode())
            for d in sorted(dep_fps):
                h.update(d.encode()); h.update(dep_fps[d].encode())
            out[name] = {"fingerprint": h.hexdigest(), "command": t.command,
                         "inputs": input_hashes, "deps": dep_fps}
        return out

    # ---------- manifest / cache ----------
    def load_manifest(self) -> dict:
        if self.manifest_path.exists():
            return json.loads(self.manifest_path.read_text())
        return {}

    def save_manifest(self, fps: dict[str, dict]) -> None:
        self.manifest_path.write_text(json.dumps(fps, indent=1, sort_keys=True))

    def _cache_path(self, fingerprint: str) -> Path:
        return self.cache_dir / fingerprint[:2] / fingerprint

    def cache_has(self, fingerprint: str) -> bool:
        return self._cache_path(fingerprint).exists()

    def cache_store(self, fingerprint: str, data: bytes) -> None:
        p = self._cache_path(fingerprint)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)

    def cache_fetch(self, fingerprint: str) -> bytes:
        return self._cache_path(fingerprint).read_bytes()

    # ---------- planning ----------
    def plan(self) -> list[dict]:
        """Per-target decision with a human-readable reason (the 'why')."""
        fps = self.fingerprints()
        old = self.load_manifest()
        rows = []
        for name in self.graph.topo_order():
            t = self.graph.targets[name]
            cur, prev = fps[name], old.get(name)
            output_missing = bool(t.output) and not (self.root / t.output).exists()
            if prev is None:
                action, reason = "build", "new target (never built)"
            elif prev["fingerprint"] != cur["fingerprint"]:
                reasons = []
                if prev.get("command") != cur["command"]:
                    reasons.append(f"command changed ({prev.get('command')} -> {cur['command']})")
                for rel, h in cur["inputs"].items():
                    if prev.get("inputs", {}).get(rel) != h:
                        reasons.append(f"input changed: {rel}")
                for d, fp in cur["deps"].items():
                    if prev.get("deps", {}).get(d) != fp:
                        reasons.append(f"dependency changed: {d}")
                action, reason = "build", "; ".join(reasons) or "fingerprint changed"
            elif output_missing:
                action, reason = "build", "output missing (inputs unchanged)"
            else:
                action, reason = "skip", "up to date (fingerprint unchanged)"
            if action == "build" and self.cache_has(cur["fingerprint"]):
                action = "cache"
                reason += " — output already in content-addressed cache"
            rows.append({"target": name, "action": action, "reason": reason,
                         "fingerprint": cur["fingerprint"]})
        return rows

    # ---------- building ----------
    def build(self) -> dict:
        fps = self.fingerprints()
        rows = self.plan()
        rebuilt, cache_hits, skipped = [], [], []
        for row in rows:  # topo order, so dep outputs exist when needed
            name, action = row["target"], row["action"]
            t = self.graph.targets[name]
            if action == "skip":
                skipped.append(name)
                continue
            if action == "cache":
                data = self.cache_fetch(row["fingerprint"])
                cache_hits.append(name)
            else:
                if t.command not in ACTIONS:
                    raise ValueError(f"target {name}: unknown command {t.command!r} "
                                     f"(known: {sorted(ACTIONS)})")
                inputs = [(self.root / rel).read_bytes() for rel in t.inputs]
                dep_outs = []
                for d in t.deps:
                    dep = self.graph.targets[d]
                    if dep.output:
                        dep_outs.append((self.root / dep.output).read_bytes())
                data = ACTIONS[t.command](inputs, dep_outs)
                self.cache_store(row["fingerprint"], data)
                rebuilt.append(name)
            if t.output:
                out_path = self.root / t.output
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(data)
        self.save_manifest(fps)
        return {"rebuilt": rebuilt, "cache_hits": cache_hits, "skipped": skipped,
                "plan": rows}

    def clean(self, include_cache: bool = False) -> list[str]:
        removed = []
        for t in self.graph.targets.values():
            if t.output and (self.root / t.output).exists():
                (self.root / t.output).unlink()
                removed.append(t.output)
        if self.manifest_path.exists():
            self.manifest_path.unlink()
            removed.append(MANIFEST_NAME)
        if include_cache and self.cache_dir.exists():
            shutil.rmtree(self.cache_dir)
            removed.append(CACHE_DIR + "/")
        return removed


def graph_from_spec(spec: dict) -> BuildGraph:
    g = BuildGraph()
    for row in spec["targets"]:
        g.add(Target(name=row["name"], deps=row.get("deps", []),
                     inputs=row.get("inputs", []), output=row.get("output"),
                     command=row.get("command", "concat"),
                     duration=float(row.get("duration", 1.0))))
    g.check_acyclic()
    return g
