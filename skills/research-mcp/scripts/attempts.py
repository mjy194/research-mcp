"""ResearchMCP local attempt ledger and preflight checks. Never runs experiments."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import sys

SCHEMA = "researchmcp-attempts.v1"
CANDIDATE = "researchmcp-candidate.v1"
# Preserve the format of an existing ledger; old hash links are never rewritten.
LEGACY = "eng-test-attempts.v1"
LEGACY_CANDIDATE = "eng-test-candidate.v1"
VERDICTS = {"accepted", "no_effect", "regression", "correctness_failed", "invalid", "inconclusive"}
GATES = {"validity", "correctness", "structure", "benefit", "regression", "audit"}
ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,119}$")


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def hash_file(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False, separators=(",", ":")).encode()).hexdigest()


def text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be nonempty text")
    return value.strip()


def identifier(value, label):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f"invalid {label}; use lowercase letters, digits, '.', '_' or '-'")
    return value


def file_ref(value):
    if isinstance(value, str):
        value = {"path": value}
    if not isinstance(value, dict):
        raise ValueError("file reference must be an object or absolute path")
    path = Path(text(value.get("path"), "file path"))
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"file reference must exist and be absolute: {path}")
    actual = hash_file(path)
    expected = value.get("sha256")
    if expected is not None:
        if not isinstance(expected, str) or expected.lower() != actual:
            raise ValueError(f"file hash mismatch: {path}")
    return {"path": str(path.resolve()), "sha256": actual}


@contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        stream.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError("ledger is busy; retry after its writer finishes") from error
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def events(path):
    path = Path(path)
    if not path.exists():
        return []
    raw = path.read_bytes().decode("utf-8")
    if raw and not raw.endswith("\n"):
        raise ValueError("ledger has an incomplete final line; preserve it and investigate")
    history, previous = [], None
    for line in raw.split("\n")[:-1]:
        event = json.loads(line)
        recorded = event.pop("event_hash", None)
        schema = history[0]["schema"] if history else event.get("schema")
        if (schema not in {SCHEMA, LEGACY} or event.get("schema") != schema
                or event.get("prev_hash") != previous or fingerprint(event) != recorded):
            raise ValueError("ledger hash chain is invalid")
        if event.get("type") not in ("begin", "finish", "alias"):
            raise ValueError("unknown ledger event")
        event["event_hash"] = recorded
        history.append(event)
        previous = recorded
    return history


def append(path, history, kind, payload):
    event = {"schema": history[0]["schema"] if history else SCHEMA,
             "type": kind, "at": datetime.now(timezone.utc).isoformat(),
             "prev_hash": history[-1]["event_hash"] if history else None, **payload}
    event["event_hash"] = fingerprint(event)
    with path.open("a", encoding="utf-8", newline="\n") as stream:
        stream.write(json.dumps(event, ensure_ascii=False, sort_keys=True, allow_nan=False) + "\n")
        stream.flush()
        os.fsync(stream.fileno())
    return event


def project(history):
    attempts, aliases = {}, {"hypothesis": {}, "intervention": {}}
    for event in history:
        kind = event["type"]
        if kind == "alias":
            mapping = aliases[event["kind"]]
            if event["alias"] in mapping or event["alias"] == event["canonical"]:
                raise ValueError("conflicting alias event")
            mapping[event["alias"]] = event["canonical"]
        elif kind == "begin":
            aid = event["attempt_id"]
            if aid in attempts:
                raise ValueError("duplicate attempt id in ledger")
            attempts[aid] = {"attempt_id": aid, "candidate": event["candidate"],
                             "preflight": event["preflight"], "result": None}
        else:
            aid = event["attempt_id"]
            if aid not in attempts or attempts[aid]["result"] is not None:
                raise ValueError("finish without unique active attempt")
            attempts[aid]["result"] = event["result"]
    return attempts, aliases


def canonical(value, mapping):
    seen = set()
    while value in mapping:
        if value in seen:
            raise ValueError("alias cycle")
        seen.add(value)
        value = mapping[value]
    return value


def candidate(value):
    if not isinstance(value, dict) or value.get("schema") not in (CANDIDATE, LEGACY_CANDIDATE):
        raise ValueError(f"candidate schema must be {CANDIDATE} or {LEGACY_CANDIDATE}")
    normalized = {"schema": value["schema"],
                  "hypothesis_id": identifier(value.get("hypothesis_id"), "hypothesis_id"),
                  "intervention_id": identifier(value.get("intervention_id"), "intervention_id"),
                  "description": text(value.get("description"), "description")}
    target = value.get("target", {})
    if not isinstance(target, dict):
        raise ValueError("target must be an object")
    directory = Path(text(target.get("project"), "target.project"))
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("target.project must be an existing absolute directory")
    normalized["target"] = {"project": str(directory.resolve()), "component": text(target.get("component"), "component")}
    if "project_id" in target:
        normalized["target"]["project_id"] = identifier(target["project_id"], "target.project_id")
    scope = value.get("scope")
    if not isinstance(scope, dict):
        raise ValueError("scope must be an object")
    for key in ("metric", "window", "architecture"):
        text(scope.get(key), f"scope.{key}")
    if not isinstance(scope.get("workload_sha256"), str) or not re.fullmatch(r"[a-fA-F0-9]{64}", scope["workload_sha256"]):
        raise ValueError("scope.workload_sha256 requires the full workload manifest SHA256")
    if not isinstance(scope.get("config"), dict) or not scope["config"]:
        raise ValueError("scope.config must explicitly identify the run/build configuration")
    normalized["scope"] = json.loads(json.dumps(scope, allow_nan=False))
    normalized["scope"]["workload_sha256"] = scope["workload_sha256"].lower()
    dependencies = value.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise ValueError("candidate needs relevant source/artifact dependencies")
    normalized["dependencies"] = []
    for dep in dependencies:
        if not isinstance(dep, dict):
            raise ValueError("dependency must have key and file reference")
        normalized["dependencies"].append({"key": text(dep.get("key"), "dependency.key"), **file_ref(dep)})
    keys = [d["key"] for d in normalized["dependencies"]]
    if len(set(keys)) != len(keys):
        raise ValueError("dependency keys must be unique")
    normalized["dependencies"].sort(key=lambda d: d["key"])
    normalized["baseline"] = file_ref(value.get("baseline"))
    normalized["plan"] = file_ref(value.get("plan"))
    return normalized


def same_target(old, new):
    # A stable project ID allows a deliberate move without reopening settled work.
    # In-place upgrades of old path-based ledgers remain comparable.
    if old["component"] != new["component"]:
        return False
    if "project_id" in old and "project_id" in new:
        return old["project_id"] == new["project_id"]
    return old["project"] == new["project"]


def accessible(ref, evidence_root):
    path = Path(ref["path"])
    try:
        local = path.is_absolute() and (evidence_root is None or (
            path.is_relative_to(evidence_root) and path.resolve().is_relative_to(evidence_root)))
        if local and path.exists():
            # Never mask a changed file by falling back to another copy.
            return path.is_file() and hash_file(path) == ref["sha256"]
        if evidence_root is not None:
            # Optional local backend. No network, no path derived from project data
            # added to sys.path; an unavailable index cannot authorize reuse.
            from researchmcp import verify_evidence
            return verify_evidence(evidence_root, ref["sha256"]) is True
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, TypeError):
        return False
    return False


def evidence_issues(attempt, evidence_root=None):
    c = attempt["candidate"]
    refs = [c["baseline"], c["plan"]]
    if attempt["result"]:
        refs += attempt["result"]["evidence"]
    issues = []
    for ref in refs:
        if not accessible(ref, evidence_root):
            issues.append(ref["path"])
    return sorted(set(issues))


def dependency_identity(c):
    # A relocated worktree is not a changed implementation dependency.
    return {d["key"]: d["sha256"] for d in c["dependencies"]}


def evaluate(c, history, evidence_root=None):
    attempts, aliases = project(history)
    hid = canonical(c["hypothesis_id"], aliases["hypothesis"])
    iid = canonical(c["intervention_id"], aliases["intervention"])
    related, matches = [], []
    for a in attempts.values():
        old = a["candidate"]
        if canonical(old["hypothesis_id"], aliases["hypothesis"]) == hid and same_target(old["target"], c["target"]):
            related.append(a)
            if canonical(old["intervention_id"], aliases["intervention"]) == iid:
                matches.append(a)
    output = {"decision": "allow", "can_execute": True, "reason": "new intervention; review related attempts before execution",
              "candidate_sha256": fingerprint(c), "matched_attempts": [a["attempt_id"] for a in matches],
              "related_attempts": [{"attempt_id": a["attempt_id"], "verdict": a["result"]["verdict"] if a["result"] else "active",
                                    "description": a["candidate"]["description"]} for a in related], "evidence_issues": []}
    if not matches:
        return output
    exact = [a for a in matches if a["candidate"]["scope"] == c["scope"] and dependency_identity(a["candidate"]) == dependency_identity(c)]
    applicable = exact if exact else matches
    if exact and all(a["result"] is not None for a in exact):
        settled = [a for a in exact if a["result"]["verdict"] in ("accepted", "no_effect", "regression", "correctness_failed")]
        if settled:
            # Obsolete invalid-measurement logs cannot reopen a later valid conclusion.
            applicable = settled
    damaged = {a["attempt_id"]: evidence_issues(a, evidence_root) for a in applicable}
    output["evidence_issues"] = [{"attempt_id": aid, "paths": paths} for aid, paths in damaged.items() if paths]
    if output["evidence_issues"]:
        output.update(decision="review", can_execute=False, reason="historical evidence missing or changed; restore or explicitly replace it")
    elif not exact:
        output.update(decision="review", can_execute=False, reason="scope or relevant dependencies changed; document why the old conclusion may no longer apply")
    elif any(a["result"] is None for a in exact):
        output.update(decision="resume", can_execute=False, reason="matching unfinished attempt exists; inspect and resume its artifacts")
    else:
        conclusive = [a for a in exact if a["result"]["verdict"] in ("accepted", "no_effect", "regression", "correctness_failed")]
        verdicts = {a["result"]["verdict"] for a in conclusive}
        if "accepted" in verdicts and verdicts - {"accepted"}:
            output.update(decision="review", can_execute=False, reason="conflicting valid conclusions; preregister an independent confirmation plan")
            return output
        verdict = (conclusive[-1] if conclusive else exact[-1])["result"]["verdict"]
        if verdict == "accepted":
            output.update(decision="reuse", can_execute=False, reason="matching successful attempt exists; reuse its evidence and keep regression coverage")
        elif verdict in ("no_effect", "regression", "correctness_failed"):
            output.update(decision="skip", can_execute=False, reason=f"applicable prior conclusion: {verdict}; do not repeat an unchanged intervention")
        else:
            output.update(decision="review", can_execute=False, reason=f"prior attempt is {verdict}; a repaired measurement or stronger validation plan is needed")
    return output


def validate_revisit(value, c, history, preflight):
    if not isinstance(value, dict):
        raise ValueError("revisit must be an object")
    if preflight["decision"] != "review":
        raise ValueError("revisit cannot override skip/reuse/resume; change a relevant condition or resume the existing attempt")
    text(value.get("reason"), "revisit.reason")
    text(value.get("expected_observation"), "revisit.expected_observation")
    prior = value.get("prior_attempts")
    if not isinstance(prior, list) or not prior or not set(preflight["matched_attempts"]).issubset(set(prior)):
        raise ValueError("revisit must acknowledge all matched attempts")
    attempts, _ = project(history)
    if any(a not in attempts for a in prior):
        raise ValueError("unknown prior_attempts")
    changes = value.get("changes")
    if not isinstance(changes, list) or not changes:
        raise ValueError("revisit needs concrete changes")
    normalized = []
    for change in changes:
        if not isinstance(change, dict):
            raise ValueError("revisit change must be an object")
        kind = change.get("kind")
        if kind not in ("scope", "dependency", "measurement", "evidence_recovery"):
            raise ValueError("unsupported revisit change kind")
        text(change.get("description"), "change.description")
        normalized.append({**change, "evidence": file_ref(change.get("evidence"))})
    old = [attempts[a] for a in preflight["matched_attempts"]]
    if any(a["result"] is None and a["candidate"]["scope"] == c["scope"] and
           dependency_identity(a["candidate"]) == dependency_identity(c) for a in old):
        raise ValueError("restore or close the matching unfinished attempt first")
    scope_changed = any(a["candidate"]["scope"] != c["scope"] for a in old)
    deps_changed = any(dependency_identity(a["candidate"]) != dependency_identity(c) for a in old)
    plan_changed = any(a["candidate"]["plan"]["sha256"] != c["plan"]["sha256"] and a["result"] and
                       a["result"]["verdict"] in ("invalid", "inconclusive") for a in old)
    recovery = bool(preflight["evidence_issues"]) and all(a["result"] is not None for a in old)
    kinds = {change["kind"] for change in normalized}
    if not ((scope_changed and "scope" in kinds) or (deps_changed and "dependency" in kinds) or
            (plan_changed and "measurement" in kinds) or (recovery and "evidence_recovery" in kinds)):
        raise ValueError("revisit has no verifiable material change; an unchanged baseline rebuild is insufficient")
    return {**value, "changes": normalized}


def result(value):
    if not isinstance(value, dict) or value.get("verdict") not in VERDICTS:
        raise ValueError(f"verdict must be one of {sorted(VERDICTS)}")
    text(value.get("reason"), "result.reason")
    refs = value.get("evidence")
    if not isinstance(refs, list) or not refs:
        raise ValueError("result requires file evidence, including failed/invalid attempts")
    refs = [file_ref(r) for r in refs]
    paths = {r["path"] for r in refs}
    gates = value.get("gates")
    if not isinstance(gates, dict) or set(gates) != GATES:
        raise ValueError(f"record all gates, including unknown/not_applicable: {sorted(GATES)}")
    for name, gate in gates.items():
        if not isinstance(gate, dict):
            raise ValueError(f"{name} must be a gate object")
        status = gate.get("status")
        if status not in ("pass", "fail", "unknown", "not_applicable"):
            raise ValueError("invalid gate status")
        text(gate.get("reason"), f"{name}.reason")
        if status == "not_applicable" and name != "structure":
            raise ValueError("only structure can be not_applicable, with a justification")
        evidence = gate.get("evidence")
        if not isinstance(evidence, list) or any(str(Path(p).resolve()) not in paths for p in evidence):
            raise ValueError(f"{name} evidence must reference registered files")
        if status in ("pass", "fail") and not evidence:
            raise ValueError(f"{name} needs evidence")
        if name in ("correctness", "structure") and status == "pass" and "executed" not in gate:
            raise ValueError(f"{name} needs an actual executed check/test count")
        if "executed" in gate and (type(gate["executed"]) is not int or gate["executed"] < 0 or
                                  (status == "pass" and gate["executed"] == 0)):
            raise ValueError(f"{name} passed zero executed tests")
    status = lambda name: gates[name]["status"]
    verdict = value["verdict"]
    if status("correctness") == "fail" and verdict != "correctness_failed":
        raise ValueError("a correctness failure must remain correctness_failed")
    if verdict == "accepted" and any(status(k) != "pass" for k in GATES - {"structure"}):
        raise ValueError("accepted requires every applicable gate to pass")
    if verdict == "accepted" and status("structure") not in ("pass", "not_applicable"):
        raise ValueError("accepted requires structure pass or justified not_applicable")
    if verdict in ("no_effect", "regression") and any(status(k) != "pass" for k in ("validity", "correctness")):
        raise ValueError("negative performance conclusions require valid measurement and correctness")
    if verdict == "no_effect" and status("benefit") != "fail":
        raise ValueError("no_effect requires a measured failure to meet the benefit criterion")
    if verdict == "regression" and status("regression") != "fail":
        raise ValueError("regression requires a failed regression gate")
    if verdict == "correctness_failed" and status("correctness") != "fail":
        raise ValueError("correctness_failed requires correctness failure")
    if verdict == "invalid" and status("validity") == "pass":
        raise ValueError("invalid cannot have a passed validity gate")
    text(value.get("revisit_when"), "result.revisit_when")
    return {**value, "evidence": refs}


def begin(path, aid, value, revisit=None, evidence_root=None):
    path = Path(path)
    identifier(aid, "attempt_id")
    c = candidate(value)
    with lock(path):
        history = events(path)
        attempts, _ = project(history)
        if aid in attempts:
            raise ValueError("attempt_id already exists; use lookup --attempt to resume")
        preflight = evaluate(c, history, evidence_root)
        if not preflight["can_execute"]:
            if revisit is None:
                return preflight
            preflight["revisit"] = validate_revisit(revisit, c, history, preflight)
            preflight.update(decision="allow_revisit", can_execute=True)
        elif revisit is not None:
            raise ValueError("new intervention does not need a revisit override")
        append(path, history, "begin", {"attempt_id": aid, "candidate": c, "preflight": preflight})
        return {**preflight, "attempt_id": aid}


def finish(path, aid, value):
    path = Path(path)
    normalized = result(value)
    with lock(path):
        history = events(path)
        attempts, _ = project(history)
        if aid not in attempts or attempts[aid]["result"] is not None:
            raise ValueError("finish requires a unique active attempt")
        issues = evidence_issues(attempts[aid])
        if issues:
            if normalized["verdict"] not in ("invalid", "correctness_failed") or normalized["gates"]["validity"]["status"] != "fail":
                raise ValueError(f"baseline or plan changed during attempt: {issues}; close as invalid with validity=fail if it cannot be restored")
            normalized["frozen_evidence_issues"] = issues
        append(path, history, "finish", {"attempt_id": aid, "result": normalized})
    return {"attempt_id": aid, "verdict": normalized["verdict"], "recorded": True}


def add_alias(path, kind, alias, target):
    identifier(alias, "alias")
    identifier(target, "canonical")
    path = Path(path)
    with lock(path):
        history = events(path)
        _, mappings = project(history)
        mapping = mappings[kind]
        target = canonical(target, mapping)
        if alias == target or alias in mapping:
            raise ValueError("alias already mapped or cyclic")
        append(path, history, "alias", {"kind": kind, "alias": alias, "canonical": target})
    return {"kind": kind, "alias": alias, "canonical": target}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    parser.add_argument("--evidence-root", type=Path,
                        help="for check/begin, verify missing references via this project's local ResearchMCP index")
    parser.add_argument("--out", type=Path, help="save a fresh JSON receipt; existing files are not overwritten")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "begin"):
        command = commands.add_parser(name)
        command.add_argument("--candidate", required=True, type=Path)
        if name == "begin":
            command.add_argument("--attempt", required=True)
            command.add_argument("--revisit", type=Path)
    command = commands.add_parser("finish")
    command.add_argument("--attempt", required=True)
    command.add_argument("--result", required=True, type=Path)
    command = commands.add_parser("lookup")
    command.add_argument("--hypothesis")
    command.add_argument("--attempt")
    command = commands.add_parser("alias")
    command.add_argument("--kind", required=True, choices=["hypothesis", "intervention"])
    command.add_argument("--alias", required=True)
    command.add_argument("--canonical", required=True)
    args = parser.parse_args(argv)
    try:
        if args.evidence_root is not None:
            if args.command not in ("check", "begin") or not args.evidence_root.is_dir():
                raise ValueError("--evidence-root requires an existing directory and check or begin")
            args.evidence_root = args.evidence_root.resolve()
        if args.out and args.out.resolve() in {args.ledger.resolve(), Path(str(args.ledger) + ".lock").resolve()}:
            raise ValueError("receipt cannot be the ledger or its lock")
        if args.out and args.out.exists():
            raise ValueError("receipt already exists; select a fresh path")
        if args.command == "check":
            output = evaluate(candidate(read(args.candidate)), events(args.ledger), args.evidence_root)
        elif args.command == "begin":
            output = begin(args.ledger, args.attempt, read(args.candidate),
                           read(args.revisit) if args.revisit else None, args.evidence_root)
        elif args.command == "finish":
            output = finish(args.ledger, args.attempt, read(args.result))
        elif args.command == "alias":
            output = add_alias(args.ledger, args.kind, args.alias, args.canonical)
        else:
            attempts, aliases = project(events(args.ledger))
            output = list(attempts.values())
            if args.attempt:
                if args.attempt not in attempts:
                    raise ValueError("unknown attempt_id")
                output = [attempts[args.attempt]]
            if args.hypothesis:
                hid = canonical(args.hypothesis, aliases["hypothesis"])
                output = [a for a in output if canonical(a["candidate"]["hypothesis_id"], aliases["hypothesis"]) == hid]
        rendered = json.dumps(output, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            with args.out.open("x", encoding="utf-8") as stream:
                stream.write(rendered)
        print(rendered, end="")
        if isinstance(output, dict) and "can_execute" in output and not output["can_execute"]:
            return 4 if output["decision"] == "review" else 3
        return 0
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        print(f"attempts: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
