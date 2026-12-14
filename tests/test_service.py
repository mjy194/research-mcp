"""Hermetic project fixtures. No real experiments, external requests or model calls."""
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from email.message import Message
from pathlib import Path
from unittest.mock import patch

from researchmcp import verify_evidence
from researchmcp.bm import PublishedSearch
from researchmcp.files import LEDGER, LOOPS
from researchmcp.project import compare, disk_preview, evidence, project_status, recall


def event(kind, schema="researchmcp-attempts.v1", previous=None, **payload):
    row = {"schema": schema, "type": kind, "attempt_id": "round-1", "prev_hash": previous, **payload}
    data = json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    row["event_hash"] = hashlib.sha256(data).hexdigest()
    return row


class ProjectTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.project = Path(tmp.name).resolve() / "project"
        self.project.mkdir()
        self.blob = b"test data"
        self.sha = hashlib.sha256(self.blob).hexdigest()
        self.measurements = {
            "cell": {"metric": "latency", "unit": "ms", "machine": "local", "config": "1t",
                     "workload": "small", "window": "request"},
            "build": "a", "values": [10, 10, None, 11], "correctness": "pass",
        }

    def write(self, name, value):
        path = self.project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if not isinstance(value, (str, bytes)):
            value = json.dumps(value)
        path.write_bytes(value.encode() if isinstance(value, str) else value)
        return path

    def write_index(self, *entries):
        self.write("mem/evidence.jsonl", "".join(json.dumps(
            {"id": "trial", "sha256": self.sha, **entry}) + "\n" for entry in entries))

    def test_all_tools_over_stdio(self):
        self.write("mem/README.md", "# test\nslow path")
        self.write("mem/item", self.blob)
        self.write_index({"path": "mem/item"})
        self.write("a.json", self.measurements)
        self.write("b.json", {**self.measurements, "build": "b", "values": [6]})
        self.write(f"{LOOPS}/example/state.json", {"status": "handoff"})
        before = {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()}
        calls = {"project_status": {}, "recall": {"query": "slow"},
                 "evidence": {"id": "trial", "verify": True},
                 "compare": {"baseline": "a.json", "candidate": "b.json"},
                 "disk_preview": {"planned_bytes": 11, "reserve_bytes": 1, "staging_bytes": 1}}
        messages = [
            {"method": "initialize", "id": 1, "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"}}},
            {"method": "notifications/initialized"},
            {"method": "tools/list", "id": 2},
            *({"method": "tools/call", "id": i, "params": {"name": name, "arguments": args}}
              for i, (name, args) in enumerate(calls.items(), start=3)),
            {"method": "tools/call", "id": 8, "params": {"name": "recall", "arguments": {
                "query": "test", "include_bm": 1}}},
            {"method": "tools/call", "id": 9, "params": {"name": "disk_preview",
                                                       "arguments": {"delete": True}}},
            {"method": "tools/call", "id": 10, "params": {"name": "evidence",
                                                        "arguments": {"id": "not-indexed"}}},
            {"method": "ping", "id": 11},
        ]
        lines = "".join(json.dumps({"jsonrpc": "2.0", **m}) + "\n" for m in messages)
        result = subprocess.run([sys.executable, "-B", "-m", "researchmcp", "--root", str(self.project)],
                                input=lines, capture_output=True, text=True, timeout=10, check=True,
                                cwd=Path(__file__).resolve().parents[1])
        responses = {row["id"]: row for row in map(json.loads, result.stdout.splitlines())}
        self.assertEqual(len(responses), len(messages) - 1)
        self.assertEqual(responses[1]["result"]["serverInfo"]["name"], "ResearchMCP")
        self.assertEqual({t["name"] for t in responses[2]["result"]["tools"]}, set(calls))
        data = [responses[i]["result"]["structuredContent"] for i in range(3, 8)]
        self.assertEqual(data[0]["recent_runs"][0]["status"], "handoff")
        self.assertEqual(data[1]["notes"][0]["line"], 2)
        self.assertEqual(data[2]["items"][0]["status"], "verified")
        self.assertEqual(data[3]["median_delta"], -4)
        self.assertEqual(data[4]["required_bytes"], 13)
        for i in (8, 9):
            self.assertEqual(responses[i]["error"]["code"], -32602)
        self.assertTrue(responses[10]["result"]["isError"])
        self.assertEqual(responses[11]["result"], {})
        self.assertEqual(before, {p: p.read_bytes() for p in self.project.rglob("*") if p.is_file()})

    def test_ledger_relocation_does_not_rewrite_history(self):
        for schema in ("eng-test-attempts.v1", "researchmcp-attempts.v1"):
            begin = event("begin", schema, candidate={"hypothesis_id": "slow-path"})
            end = event("finish", schema, begin["event_hash"], result={
                "verdict": "no_effect", "evidence": [{"path": str(self.project.parent / "old"),
                                                     "sha256": self.sha}]})
            content = json.dumps(begin) + "\n" + json.dumps(end) + "\n"
            ledger = self.write(LEDGER, content)
            self.write_index({"path": "old"}, {"path": "mem/data.zip", "member": "x.txt",
                                                "size": len(self.blob)})
            with zipfile.ZipFile(self.project / "mem/data.zip", "w") as archive:
                archive.writestr("x.txt", self.blob)
            for key in ("trial", self.sha, "round-1"):
                self.assertEqual(evidence(self.project, key, True)["items"][0]["status"], "verified")
            self.assertTrue(verify_evidence(self.project, self.sha))
            self.assertEqual(recall(self.project, "slow")["attempts"][0]["verdict"], "no_effect")
            self.assertEqual(ledger.read_bytes(), content.encode())
            self.assertFalse((self.project / "x.txt").exists())
            self.write(LEDGER, content.replace("slow-path", "changed"))
            with self.assertRaises(ValueError):
                project_status(self.project)
            self.write(LEDGER, content.rstrip())
            with self.assertRaises(ValueError):
                project_status(self.project)

    def test_zip_directory_limits_checked_before_opening(self):
        self.write_index({"path": "mem/data.zip", "member": "x.txt"})
        path = self.project / "mem/data.zip"
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.comment = b"compact test"
            archive.writestr("x.txt", self.blob)
            archive.writestr("y.txt", b"y")
        self.assertTrue(verify_evidence(self.project, self.sha))
        for key in ("MAX_ZIP_ENTRIES", "MAX_ZIP_DIRECTORY"):
            with self.subTest(key=key), patch(f"researchmcp.evidence.{key}", 1):
                with patch("researchmcp.evidence.ZipFile") as opened:
                    self.assertFalse(verify_evidence(self.project, self.sha))
                    opened.assert_not_called()

    def test_zip64_excluded_before_opening(self):
        self.write_index({"path": "mem/data.zip", "member": "x.txt"})
        with zipfile.ZipFile(self.project / "mem/data.zip", "w") as archive:
            with archive.open("x.txt", "w", force_zip64=True) as member:
                member.write(self.blob)
        with patch("researchmcp.evidence.ZipFile") as opened:
            self.assertFalse(verify_evidence(self.project, self.sha))
            opened.assert_not_called()

    def test_only_stored_or_deflate_accepted(self):
        self.write_index({"path": "mem/data.zip", "member": "x.txt"})
        try:
            with zipfile.ZipFile(self.project / "mem/data.zip", "w", zipfile.ZIP_BZIP2) as archive:
                archive.writestr("x.txt", self.blob)
        except RuntimeError:
            self.skipTest("optional bzip2 unavailable")
        self.assertFalse(verify_evidence(self.project, self.sha))

    def test_hash_mismatch_never_becomes_verified(self):
        self.write("mem/item", b"modified data")
        self.write_index({"path": "mem/item"})
        self.assertEqual(evidence(self.project, "trial")["items"][0]["status"], "unverified")
        self.assertEqual(evidence(self.project, "trial", True)["items"][0]["status"], "mismatch")
        self.assertFalse(verify_evidence(self.project, self.sha))

    def test_outside_ledger_reference_is_unavailable(self):
        path = self.write("../outside", self.blob)
        begin = event("begin", candidate={"plan": {"path": str(path), "sha256": self.sha}})
        self.write(LEDGER, json.dumps(begin) + "\n")
        items = evidence(self.project, "round-1", True)["items"]
        self.assertEqual(items, [{"sha256": self.sha, "status": "unavailable"}])

    def test_digest_conflict_and_unsafe_refs_fail_closed(self):
        self.write("mem/item", self.blob)
        self.write_index({"path": "mem/item", "size": 100})
        self.assertFalse(verify_evidence(self.project, self.sha))
        self.write_index({"path": "mem/item"}, {"path": "mem/item", "sha256": "0" * 64})
        self.assertFalse(verify_evidence(self.project, self.sha))
        self.write("../outside", self.blob)
        for name in ("../outside", "mem/../mem/item", "/outside", "C:\\outside", "mem/item:alt"):
            self.write_index({"path": name})
            self.assertFalse(verify_evidence(self.project, self.sha))
        with zipfile.ZipFile(self.project / "mem/data.zip", "w") as archive:
            archive.writestr("../outside", self.blob)
        self.write_index({"path": "mem/data.zip", "member": "../outside"})
        self.assertFalse(verify_evidence(self.project, self.sha))

    def test_linked_file_and_parent_not_followed(self):
        outside = self.write("../outside", self.blob)
        try:
            (self.project / "ref").symlink_to(outside)
            (self.project / "dir").symlink_to(outside.parent, target_is_directory=True)
        except OSError:
            self.skipTest("symlink support required")
        for name in ("ref", "dir/outside"):
            self.write_index({"path": name})
            self.assertFalse(verify_evidence(self.project, self.sha))

    def test_hardlinks_are_unavailable(self):
        source = self.write("../outside", self.blob)
        try:
            (self.project / "copy").hardlink_to(source)
        except OSError:
            self.skipTest("hard links unavailable")
        self.write_index({"path": "copy"})
        self.assertFalse(verify_evidence(self.project, self.sha))

    def test_disk_preview_respects_active_and_protected(self):
        self.write("build/a.o", b"abc")
        self.write("build/b.obj", self.blob)
        self.write("mem/a.tmp", b"abc")
        self.write_index({"path": "build/b.obj"})
        preview = disk_preview(self.project, 2**62)
        self.assertFalse(preview["fits"])
        self.assertEqual(preview["review_only_bytes"], 3)
        self.assertIsNone(preview["reclaimable_bytes"])
        self.write(LEDGER, json.dumps(event("begin", candidate={})) + "\n")
        self.assertFalse(disk_preview(self.project)["review_only"])
        self.assertEqual((self.project / "build/a.o").read_bytes(), b"abc")

    def test_compare_rejects_mismatches_and_keeps_invalid(self):
        self.write("a.json", self.measurements)
        for extra, state in [
            ({"cell": {**self.measurements["cell"], "unit": "s"}}, "cell_mismatch"),
            ({"correctness": "unknown"}, "correctness_not_passed"),
            ({"values": [None, True, "1"]}, "insufficient_data"),
            ({"values": [2]}, "descriptive_only"),
        ]:
            self.write("b.json", {**self.measurements, **extra})
            result = compare(self.project, "a.json", "b.json")
            self.assertEqual(result["status"], state)
            self.assertEqual(result["baseline"]["invalid"], 1)
            if state != "descriptive_only":
                self.assertIsNone(result["median_delta"])
            else:
                self.assertIsNone(result["candidate"]["cv"])
        with self.assertRaises(ValueError):
            compare(self.project, "../a.json", "b.json")

    def test_bounded_local_recall_and_bm_opt_in(self):
        self.write("mem/README.md", "topic\n" + "a" * 70000)
        self.write("mem/folder/LESSONS.md", "topic")
        self.write("mem/ignored.md", "topic")
        mirror = self.write("../published/card.md", "topic").parent
        result = recall(self.project, "topic", 1, published=mirror)
        self.assertEqual(result["basic_memory"]["status"], "disabled")
        self.assertTrue(result["scan"]["truncated"])
        self.assertEqual(len(result["notes"]), 1)
        result = recall(self.project, "topic", include_bm=True, published=mirror)
        self.assertEqual(result["basic_memory"]["hits"][0]["path"], "card.md")


class Reply(io.BytesIO):
    def __init__(self, status, payload, sse=False):
        super().__init__(payload)
        self.status = status
        self.headers = Message()
        self.headers["Content-Type"] = "text/event-stream" if sse else "application/json"


class BMTests(unittest.TestCase):
    @patch("researchmcp.bm.http.client.HTTPSConnection")
    def test_compact_search_no_project_context_sent(self, connection):
        init = Reply(200, b'{"jsonrpc":"2.0","id":1,"result":{"protocolVersion":"2025-11-25"}}')
        init.headers["Mcp-Session-Id"] = "session"
        rows = {"results": [{"title": "card", "permalink": "topic", "content": "not returned"}]}
        packet = {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": rows}}
        reply = Reply(200, b"data: " + json.dumps(packet).encode() + b"\n\n", True)
        connection.return_value.getresponse.side_effect = [init, Reply(202, b""), reply]
        remote = PublishedSearch("https://example.invalid/mcp", "published")
        result = remote.search("summary", 2)
        self.assertEqual(result, [{"title": "card", "permalink": "topic"}])
        requests = connection.return_value.request.call_args_list
        self.assertEqual(len(requests), 3)
        request = json.loads(requests[-1].args[2])
        self.assertEqual(request["params"]["name"], "bm_search")
        self.assertEqual(request["params"]["arguments"], {
            "query": "summary", "project": "published", "page_size": 2,
            "compact": True, "output_format": "json"})
        self.assertEqual(requests[-1].args[3]["Mcp-Session-Id"], "session")

    @patch("researchmcp.bm.http.client.HTTPSConnection")
    def test_deny_redirect_and_no_silent_query(self, connection):
        with self.assertRaises(ValueError):
            PublishedSearch("http://example.invalid", "notes")
        remote = PublishedSearch("https://example.invalid", "notes")
        connection.return_value.getresponse.return_value = Reply(302, b"")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recall(root, "local only", remote=remote)
            with self.assertRaises(ValueError):
                recall(root, "local only", include_bm=True, remote=remote)
            connection.assert_not_called()
            result = recall(root, "local only", include_bm=True, bm_query="topic", remote=remote)
            self.assertEqual(result["basic_memory"], {"status": "unavailable"})
            self.assertEqual(connection.call_count, 1)
            self.assertNotIn(b"local only", connection.return_value.request.call_args.args[2])


if __name__ == "__main__":
    unittest.main()
