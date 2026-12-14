"""Exercise the installed skill against tiny, synthetic, local-only projects."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from researchmcp.project import evidence, project_status, recall

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "research-mcp"


class SkillTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        install = self.base / "skills" / SKILL.name
        shutil.copytree(SKILL, install)
        self.script = install / "scripts" / "attempts.py"
        self.project = self.base / "project"
        self.project.mkdir()
        self.ledger = self.project / "benchmark/skill-loops/knowledge/attempts.jsonl"
        self.source = self.write("source.txt", "a")
        self.plan = self.write("plan.md", "measure time")
        self.baseline = self.write("baseline.json", {"build": "a"})
        self.data = self.write("observations.txt", "synthetic observations")
        self.candidate = {
            "schema": "researchmcp-candidate.v1",
            "hypothesis_id": "repeated-allocation",
            "intervention_id": "reuse-buffer",
            "description": "reuse one buffer",
            "target": {"project": str(self.project), "component": "formatter", "project_id": "demo"},
            "scope": {"metric": "latency", "window": "request", "architecture": "local",
                      "workload_sha256": hashlib.sha256(b"synthetic workload").hexdigest(),
                      "config": {"threads": 1}},
            "dependencies": [{"key": "source", "path": str(self.source)}],
            "baseline": str(self.baseline), "plan": str(self.plan)
        }
        self.cfile = self.write("candidate.json", self.candidate)
        self.gates = {
            name: {"status": "pass", "reason": "synthetic check", "evidence": [str(self.data)],
                   "executed": 1}
            for name in ("validity", "correctness", "structure", "benefit", "regression", "audit")
        }
        self.result = {"verdict": "accepted", "reason": "synthetic", "evidence": [str(self.data)],
                       "gates": self.gates, "revisit_when": "workload changes"}

    def write(self, name, data):
        file = self.project / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return file

    def cli(self, *args, code=0):
        # Allow imports from the trusted checkout only, never the data directory.
        env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONNOUSERSITE="1")
        proc = subprocess.run([sys.executable, "-B", str(self.script), "--ledger", str(self.ledger),
                               *map(str, args)], cwd=self.project, env=env, capture_output=True,
                              encoding="utf-8", timeout=12)
        self.assertEqual(proc.returncode, code, (proc.stdout, proc.stderr))
        return json.loads(proc.stdout) if proc.stdout else None

    def begin(self):
        return self.cli("begin", "--attempt", "trial-1", "--candidate", self.cfile)

    def finish(self, code=0):
        return self.cli("finish", "--attempt", "trial-1", "--result",
                        self.write("result.json", self.result), code=code)

    def test_install_preflight_resume_and_receipts(self):
        self.assertIn("name: research-mcp", (self.script.parents[1] / "SKILL.md").read_text("utf8"))
        self.assertEqual(self.cli("lookup"), [])
        self.assertFalse(self.ledger.exists())
        self.cli("--out", self.ledger, "lookup", code=2)
        receipt = self.project / "check.json"
        self.assertTrue(self.cli("--out", receipt, "check", "--candidate", self.cfile)["can_execute"])
        self.cli("--out", receipt, "check", "--candidate", self.cfile, code=2)
        self.assertTrue(self.begin()["can_execute"])
        self.assertEqual(project_status(self.project)["active"], ["trial-1"])
        dup = self.cli("begin", "--attempt", "trial-2", "--candidate", self.cfile, code=3)
        self.assertEqual(dup["decision"], "resume")
        self.gates["correctness"]["executed"] = 0
        self.finish(code=2)
        self.gates["correctness"]["executed"] = 1
        self.assertTrue(self.finish()["recorded"])
        self.finish(code=2)
        self.assertEqual(recall(self.project, "buffer")["attempts"][0]["verdict"], "accepted")
        self.assertEqual(self.cli("check", "--candidate", self.cfile, code=3)["decision"], "reuse")

    def test_stable_project_id_across_worktrees(self):
        self.begin()
        self.finish()
        moved = self.base / "another-checkout"
        moved.mkdir()
        self.candidate["target"]["project"] = str(moved)
        self.write("candidate.json", self.candidate)
        self.assertEqual(self.cli("check", "--candidate", self.cfile, code=3)["decision"], "reuse")
        self.candidate["target"]["project_id"] = "different-project"
        self.write("candidate.json", self.candidate)
        self.assertEqual(self.cli("check", "--candidate", self.cfile)["decision"], "allow")

    def test_negative_decision_alias_and_revisit(self):
        self.begin()
        self.result["verdict"] = "no_effect"
        self.gates["benefit"]["status"] = "fail"
        self.finish()
        self.cli("alias", "--kind", "hypothesis", "--alias", "alloc", "--canonical", "repeated-allocation")
        self.candidate["hypothesis_id"] = "alloc"
        self.write("candidate.json", self.candidate)
        self.assertEqual(self.cli("check", "--candidate", self.cfile, code=3)["decision"], "skip")
        self.source.write_text("b", encoding="utf-8")
        self.assertEqual(self.cli("check", "--candidate", self.cfile, code=4)["decision"], "review")
        revisit = self.write("revisit.json", {
            "reason": "dependency changed", "prior_attempts": ["trial-1"],
            "expected_observation": "allocation count changes", "changes": [
                {"kind": "dependency", "description": "updated formatter", "evidence": str(self.source)}]})
        response = self.cli("begin", "--attempt", "trial-2", "--candidate", self.cfile, "--revisit", revisit)
        self.assertEqual(response["decision"], "allow_revisit")

    def test_unchanged_plan_required_and_incomplete_tail_blocks_writes(self):
        self.begin()
        self.plan.write_text("other plan", encoding="utf-8")
        self.finish(code=2)
        self.result["verdict"] = "invalid"
        self.gates["validity"]["status"] = "fail"
        self.finish()
        with self.ledger.open("ab") as handle:
            handle.write(b"{")
        before = self.ledger.read_bytes()
        self.cli("alias", "--kind", "intervention", "--alias", "a", "--canonical", "b", code=2)
        self.assertEqual(before, self.ledger.read_bytes())

    def test_historical_ledger_keeps_original_schema_and_hash(self):
        self.candidate["schema"] = "eng-test-candidate.v1"
        self.candidate["target"].pop("project_id")
        self.write("candidate.json", self.candidate)
        self.begin()
        line = json.loads(self.ledger.read_text("utf-8"))
        line.pop("event_hash")
        line["schema"] = "eng-test-attempts.v1"
        raw = json.dumps(line, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
        line["event_hash"] = hashlib.sha256(raw).hexdigest()
        original = json.dumps(line).encode() + b"\n"
        self.ledger.write_bytes(original)
        self.finish()
        self.assertTrue(self.ledger.read_bytes().startswith(original))
        end = json.loads(self.ledger.read_bytes().splitlines()[1])
        self.assertEqual(end["schema"], line["schema"])
        self.assertEqual(end["prev_hash"], line["event_hash"])
        self.assertEqual(project_status(self.project)["active_count"], 0)

    def test_archive_requires_verified_bytes_never_masks_local_changes(self):
        self.begin()
        self.finish()
        original = self.ledger.read_bytes()
        raw = self.data.read_bytes()
        archive = self.project / "mem/evidence.zip"
        ref = {"id": "observations", "path": "mem/evidence.zip", "member": "obs.txt",
               "sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
        self.write("mem/evidence.jsonl", json.dumps(ref) + "\n")
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("obs.txt", raw)
        self.data.write_text("changed", encoding="utf-8")
        check = ("--evidence-root", self.project, "check", "--candidate", self.cfile)
        self.assertEqual(self.cli(*check, code=4)["decision"], "review")
        self.data.rename(self.base / "relocated")
        self.assertEqual(self.cli("check", "--candidate", self.cfile, code=4)["decision"], "review")
        self.assertEqual(self.cli(*check, code=3)["decision"], "reuse")
        self.assertTrue(all(r["status"] == "verified" for r in evidence(self.project, "trial-1", True)["items"]))
        with zipfile.ZipFile(archive, "w") as zf:
            zf.writestr("obs.txt", b"wrong bytes")
        self.assertEqual(self.cli(*check, code=4)["decision"], "review")
        self.assertEqual(original, self.ledger.read_bytes())
