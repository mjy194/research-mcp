"""Local-first projections. These tools do not run code, write records or remove files."""
import heapq
import json
import math
import os
import shutil
import stat
import statistics
from collections import Counter
from pathlib import Path

from .evidence import attempts, catalog, evidence, ledger_refs
from .files import LOOPS, MIB, json_object, linked, local_path, open_local, read_bytes

NOTES = ("README.md", "LESSONS.md", "MEMORY.md", "结论与复现.md", "REPRODUCE.md",
         "BINARY_VERSIONS.md")


def children(root, folder, budget, depth=1):
    """Do not follow links. Enumeration is bounded even with few matching files."""
    try:
        parent = local_path(root, folder) if folder else root
        volume = root.stat().st_dev
        with os.scandir(parent) as entries:
            for entry in entries:
                if budget["left"] == 0:
                    budget["truncated"] = True
                    break
                budget["left"] -= 1
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    budget["skipped"] += 1
                    continue
                if linked(info) or info.st_dev != volume:
                    budget["skipped"] += 1
                    continue
                relative = (parent / entry.name).relative_to(root).as_posix()
                if stat.S_ISREG(info.st_mode):
                    yield relative, info
                elif stat.S_ISDIR(info.st_mode):
                    if depth > 1:
                        yield from children(root, relative, budget, depth - 1)
                    else:
                        budget["truncated"] = True
    except (ValueError, OSError):
        budget["skipped"] += 1


def search_notes(root, query, limit, published=False):
    budget = {"left": 2048, "skipped": 0, "truncated": False}
    remaining = 4 * MIB
    candidates = []
    needle = query.casefold()
    for path, info in children(root, "" if published else "mem", budget, 3):
        if published and not path.lower().endswith(".md"):
            continue
        if not published and Path(path).name not in NOTES:
            continue
        if not remaining:
            budget["truncated"] = True
            break
        try:
            with open_local(root, path) as stream:
                blob = stream.read(min(remaining, 64 * 1024))
            remaining -= len(blob)
            budget["truncated"] |= info.st_size > len(blob)
            body = blob.decode("utf-8-sig", errors="replace")
        except (OSError, ValueError):
            budget["skipped"] += 1
            continue
        matching_name = needle in path.casefold()
        for lineno, line in enumerate(body.splitlines(), 1):
            start = line.casefold().find(needle)
            if start >= 0 or matching_name and line.strip():
                excerpt = line[max(0, start - 60):max(0, start - 60) + 240]
                candidates.append((info.st_mtime_ns, path, lineno, excerpt))
                break
    hits = [{"path": path, "line": n, "excerpt": snippet}
            for _, path, n, snippet in heapq.nlargest(limit, candidates)]
    return hits, {**budget, "truncated": budget["truncated"] or len(candidates) > limit}


def project_status(root):
    history = attempts(root)
    by_id, _ = catalog(root)
    active = [key for key, row in history.items() if row["result"] is None]
    budget = {"left": 2048, "skipped": 0, "truncated": False}
    states = ((info.st_mtime_ns, path) for path, info in children(root, LOOPS, budget, 2)
              if path.endswith("/state.json"))
    runs = []
    for _, path in heapq.nlargest(11, states):
        if len(runs) == 10:
            budget["truncated"] = True
            break
        try:
            state = json_object(read_bytes(root, path))
            runs.append({"path": path, **{k: state[k][:240] for k in ("stage", "status", "next_action")
                                          if isinstance(state.get(k), str)}})
        except (OSError, ValueError):
            budget["skipped"] += 1
    return {"attempt_count": len(history), "active_count": len(active), "active": active[-20:],
            "indexed_evidence": len(by_id), "recent_runs": runs, "scan": budget}


def recall(root, query, limit=5, include_bm=False, bm_query=None, *, published=None, remote=None):
    if not query.strip():
        raise ValueError("empty query")
    if bm_query is not None and not include_bm:
        raise ValueError("bm_query requires include_bm=true")
    hits, scan = search_notes(root, query.strip(), limit)
    matches = []
    for key, record in reversed(attempts(root).items()):
        candidate, result = record["candidate"], record["result"] or {}
        row = {"attempt_id": key}
        for field, data in (("hypothesis_id", candidate), ("intervention_id", candidate),
                            ("description", candidate), ("verdict", result), ("reason", result),
                            ("revisit_when", result)):
            if isinstance(data.get(field), str):
                row[field] = data[field][:200]
        if any(query.strip().casefold() in value.casefold() for value in row.values()):
            matches.append(row)
            if len(matches) == limit:
                break
    bm = {"status": "disabled"}
    if include_bm and published:
        found, detail = search_notes(published, bm_query or query, limit, published=True)
        bm = {"status": "snapshot", "hits": found, "scan": detail}
    elif include_bm and remote:
        if not bm_query or not bm_query.strip():
            raise ValueError("explicit bm_query required; local query is never forwarded")
        try:
            bm = {"status": "remote", "hits": remote.search(bm_query, limit)}
        except Exception:
            # Never echo endpoint, authorization material, server text or query errors.
            bm = {"status": "unavailable"}
    return {"notes": hits, "attempts": matches, "scan": scan, "basic_memory": bm}


def summary(root, name):
    if not name.lower().endswith(".json"):
        raise ValueError("expected a relative JSON benchmark file")
    data = json_object(read_bytes(root, name))
    cell, values, build = data.get("cell"), data.get("values"), data.get("build")
    required = ("metric", "unit", "machine", "config", "workload", "window")
    if (not isinstance(cell, dict) or not isinstance(build, str) or not build.strip()
            or len(build) > 200
            or not all(isinstance(cell.get(k), str) and 0 < len(cell[k].strip()) <= 120 for k in required)
            or not isinstance(values, list) or len(values) > 10000):
        raise ValueError("invalid cell, build or measurements")
    valid = [v for v in values if type(v) in (int, float) and abs(v) <= 1e100 and math.isfinite(v)]
    mean = statistics.mean(valid) if valid else None
    cv = statistics.stdev(valid) / abs(mean) if len(valid) > 1 and mean else None
    correctness = data.get("correctness")
    if correctness not in ("pass", "fail", "unknown"):
        correctness = "unknown"
    return cell, {"build": build, "n": len(valid), "invalid": len(values) - len(valid),
                  "median": statistics.median(valid) if valid else None,
                  "min": min(valid, default=None), "cv": cv, "correctness": correctness}


def compare(root, baseline, candidate):
    left, a = summary(root, baseline)
    right, b = summary(root, candidate)
    result = {"baseline": a, "candidate": b, "median_delta": None, "percent_delta": None}
    if json.dumps(left, sort_keys=True, allow_nan=False) != json.dumps(right, sort_keys=True, allow_nan=False):
        return {**result, "status": "cell_mismatch"}
    if a["correctness"] != "pass" or b["correctness"] != "pass":
        return {**result, "status": "correctness_not_passed"}
    if not a["n"] or not b["n"]:
        return {**result, "status": "insufficient_data"}
    delta = b["median"] - a["median"]
    percent = 100 * delta / abs(a["median"]) if a["median"] else None
    return {**result, "status": "descriptive_only", "median_delta": delta, "unit": left["unit"],
            "percent_delta": percent if percent is not None and math.isfinite(percent) else None}


def disk_preview(root, planned_bytes=0, staging_bytes=0, reserve_bytes=0):
    """Count allocated blocks once. A review candidate is NOT permission to delete."""
    free = shutil.disk_usage(root).free
    required = planned_bytes + staging_bytes + reserve_bytes
    history = attempts(root)
    pending = any(rec["result"] is None for rec in history.values())
    protected = {Path(r["path"]) for r in catalog(root)[0].values()}
    for record in history.values():
        protected.update(Path(r["path"]) for r in ledger_refs(root, record) if "path" in r)
        for dep in record["candidate"].get("dependencies", []):
            if isinstance(dep, dict) and isinstance(dep.get("path"), str):
                path = Path(dep["path"])
                if path.is_absolute() and path.is_relative_to(root):
                    path = path.relative_to(root)
                protected.add(path)
    budget = {"left": 20000, "skipped": 0, "truncated": False}
    totals, seen, candidates = Counter(), set(), []
    allocation_known = True
    for name, info in children(root, "", budget, 24):
        ident = info.st_dev, info.st_ino
        if info.st_ino and ident in seen:
            continue
        seen.add(ident)
        totals["logical"] += info.st_size
        if hasattr(info, "st_blocks"):
            totals["allocated"] += info.st_blocks * 512
        else:
            allocation_known = False
        parts = Path(name).parts
        if (pending or info.st_nlink != 1 or Path(name) in protected
                or parts[0] in ("mem", ".git", "benchmark")
                or parts[0] not in ("build", "tmp", ".cache", "out")
                or Path(name).suffix.lower() not in (".obj", ".o", ".tmp", ".pdb", ".pyc")):
            continue
        totals["review"] += info.st_size
        heapq.heappush(candidates, (info.st_size, name))
        if len(candidates) > 10:
            heapq.heappop(candidates)
    return {"logical_bytes": totals["logical"],
            "allocated_bytes": totals["allocated"] if allocation_known else None,
            "free_bytes": free, "required_bytes": required, "fits": free >= required,
            "shortfall_bytes": max(0, required - free), "scan": budget,
            "active_attempts_block_review": pending, "review_only_bytes": totals["review"],
            "review_only": [{"path": path, "bytes": size} for size, path in sorted(candidates, reverse=True)],
            "reclaimable_bytes": None, "deleted_bytes": 0}
