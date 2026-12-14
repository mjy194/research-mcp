"""Resolve content identities without changing the originals or unpacking archives."""
import hashlib
import json
import os
import re
import stat
from struct import Struct
import zlib
from pathlib import Path
from zipfile import BadZipFile, ZipFile, ZIP_STORED, ZIP_DEFLATED

from .files import LEDGER, MIB, open_local, rows, safe_parts

SHA = re.compile(r"[a-fA-F0-9]{64}")
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,119}")
SCHEMAS = {"eng-test-attempts.v1", "researchmcp-attempts.v1"}
INDEX = "mem/evidence.jsonl"
VERIFY_LIMIT = 512 * MIB
MAX_ZIP_ENTRIES = 4096
MAX_ZIP_DIRECTORY = MIB
EOCD = Struct("<4s4H2IH")
CENTRAL = Struct("<4s6H3I5H2I")
READ_ERRORS = (OSError, BadZipFile, zlib.error, ValueError, TypeError, RuntimeError, EOFError, OverflowError)


def digest(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("expected SHA-256")
    return value.lower()


def attempts(root):
    previous, schema = None, None
    history = {}
    for event in rows(root, LEDGER, chain=True):
        recorded = event.pop("event_hash", None)
        encoded = json.dumps(event, sort_keys=True, ensure_ascii=False,
                             allow_nan=False, separators=(",", ":")).encode()
        schema = schema or event.get("schema")
        if (schema not in SCHEMAS or event.get("schema") != schema
                or event.get("prev_hash") != previous
                or hashlib.sha256(encoded).hexdigest() != recorded):
            raise ValueError("invalid ledger chain")
        previous = recorded
        kind = event.get("type")
        if kind == "alias":
            continue  # Canonicalization and preflight remain the skill writer's job.
        aid = event.get("attempt_id")
        if not isinstance(aid, str) or not ID.fullmatch(aid):
            raise ValueError("invalid attempt ID")
        if kind == "begin" and aid not in history and isinstance(event.get("candidate"), dict):
            history[aid] = {"candidate": event["candidate"], "result": None}
        elif (kind == "finish" and aid in history and history[aid]["result"] is None
              and isinstance(event.get("result"), dict)):
            history[aid]["result"] = event["result"]
        else:
            raise ValueError("invalid attempt transition")
    return history


def catalog(root):
    by_id, by_sha = {}, {}
    for row in rows(root, INDEX):
        key = row.get("id")
        sha = digest(row.get("sha256"))
        if not isinstance(key, str) or not ID.fullmatch(key) or SHA.fullmatch(key):
            raise ValueError("invalid evidence ID")
        if key in by_id and by_id[key]["sha256"] != sha:
            raise ValueError("cannot change the digest of an existing ID")
        safe_parts(row.get("path"))
        ref = {"id": key, "sha256": sha, "path": row["path"]}
        if "member" in row:
            safe_parts(row["member"])
            ref["member"] = row["member"]
        if "size" in row:
            if type(row["size"]) is not int or row["size"] < 0:
                raise ValueError("invalid evidence size")
            ref["size"] = row["size"]
        by_id[key] = by_sha[sha] = ref
    return by_id, by_sha


def measure(stream):
    sha, size = hashlib.sha256(), 0
    while data := stream.read(MIB):
        size += len(data)
        if size > VERIFY_LIMIT:
            raise ValueError("verification budget exceeded")
        sha.update(data)
    return size, sha.hexdigest()


def check_zip_budget(stream):
    """Check a classic, single-volume directory before ZipFile allocates ZipInfo objects."""
    length = os.fstat(stream.fileno()).st_size
    if length > 64 * MIB:
        raise ValueError("archive exceeds verification budget")
    start = max(0, length - EOCD.size - 65535)
    stream.seek(start)
    tail = stream.read(length - start)
    pos = tail.rfind(b"PK\x05\x06")
    if pos < 0 or pos + EOCD.size > len(tail):
        raise ValueError("missing ZIP directory")
    _, disk, origin, local, total, size, offset, comment = EOCD.unpack_from(tail, pos)
    if (disk or origin or local != total or not 0 < total <= MAX_ZIP_ENTRIES
            or not 0 < size <= MAX_ZIP_DIRECTORY or offset + size != start + pos
            or pos + EOCD.size + comment != len(tail)):
        raise ValueError("unsupported ZIP layout")
    # Exclude the ZIP64 locator that would cause zipfile to use other bounds.
    if start + pos >= 20:
        stream.seek(start + pos - 20)
        if stream.read(4) == b"PK\x06\x07":
            raise ValueError("ZIP64 is unsupported")
    stream.seek(offset)
    directory = stream.read(size)
    cursor = 0
    for _ in range(total):
        if cursor + CENTRAL.size > len(directory):
            raise ValueError("short ZIP directory")
        fields = CENTRAL.unpack_from(directory, cursor)
        signature, _, needed, _, _, _, _, _, compressed, expanded = fields[:10]
        name_len, extra_len, comment_len, disk_start = fields[10:14]
        if (signature != b"PK\x01\x02" or disk_start or needed >= 45
                or 0xffffffff in (compressed, expanded, fields[-1])):
            raise ValueError("unsupported ZIP entry")
        cursor += CENTRAL.size + name_len + extra_len + comment_len
    if cursor != size or len(directory) != size:
        raise ValueError("inconsistent ZIP directory")


def inspect_ref(root, ref, verify):
    record = {**ref, "status": "unverified"}
    if not verify:
        return record
    try:
        with open_local(root, ref["path"]) as stream:
            if "member" in ref:
                check_zip_budget(stream)
                with ZipFile(stream) as archive:
                    entries = [i for i in archive.infolist() if i.filename == ref["member"]]
                    if len(entries) != 1:
                        raise ValueError("missing or ambiguous ZIP member")
                    info = entries[0]
                    if (info.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
                            or info.file_size > VERIFY_LIMIT or info.is_dir()
                            or info.orig_filename != info.filename
                            or stat.S_IFMT(info.external_attr >> 16) not in (0, stat.S_IFREG)):
                        raise ValueError("unsupported ZIP entry")
                    with archive.open(info) as member:
                        size, actual = measure(member)
            else:
                if os.fstat(stream.fileno()).st_size > VERIFY_LIMIT:
                    raise ValueError("file exceeds verification budget")
                size, actual = measure(stream)
        ok = actual == ref["sha256"] and ref.get("size", size) == size
        record.update(status="verified" if ok else "mismatch", actual_size=size)
    except READ_ERRORS:
        record["status"] = "unavailable"
    return record


def verify_evidence(root, sha256):
    """Fail closed. No ledger writes, fallback network requests, or archive extraction."""
    try:
        root = Path(root).resolve(strict=True)
        ref = catalog(root)[1].get(digest(sha256))
        return ref is not None and inspect_ref(root, ref, True)["status"] == "verified"
    except READ_ERRORS:
        return False


def ledger_refs(root, attempt):
    candidate, result = attempt["candidate"], attempt["result"] or {}
    for ref in (candidate.get("baseline"), candidate.get("plan"), *result.get("evidence", [])):
        if not isinstance(ref, dict):
            continue
        sha = digest(ref.get("sha256"))
        try:
            raw = Path(ref["path"])
            relative = raw.relative_to(root).as_posix() if raw.is_absolute() else raw.as_posix()
            safe_parts(relative)
            yield {"path": relative, "sha256": sha}
        except (ValueError, TypeError, KeyError):
            yield {"sha256": sha}  # Historical paths outside the root are never opened.


def evidence(root, id, verify=False):
    by_id, by_sha = catalog(root)
    key = id.lower() if SHA.fullmatch(id) else id
    ref = by_id.get(key) or by_sha.get(key)
    if ref:
        return {"items": [inspect_ref(root, ref, verify)], "truncated": False}
    results = []
    for aid, attempt in attempts(root).items():
        if aid != key and not SHA.fullmatch(key):
            continue
        for item in ledger_refs(root, attempt):
            if aid != key and key != item["sha256"]:
                continue
            if len(results) == 8:
                return {"items": results, "truncated": True}
            ref = by_sha.get(item["sha256"], item)
            if "path" in ref:
                results.append(inspect_ref(root, ref, verify))
            else:
                results.append({**ref, "status": "unavailable"})
    if not results:
        raise ValueError("unknown evidence or attempt ID")
    return {"items": results, "truncated": False}
