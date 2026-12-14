"""Constrain every read to regular files under the configured root."""
import json
import ntpath
import os
import stat
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath

MIB = 1024 * 1024
LOOPS = "benchmark/skill-loops"
LEDGER = f"{LOOPS}/knowledge/attempts.jsonl"


def reserved(part):
    if hasattr(ntpath, "isreserved"):
        return ntpath.isreserved(part)
    return PureWindowsPath(part).is_reserved()


def safe_parts(value):
    if not isinstance(value, str) or len(value) > 1024:
        raise ValueError("expected a project-relative path")
    parts = value.split("/")
    if (len(parts) > 32 or any(c in value for c in "\\:\0")
            or any(p in ("", ".", "..") or p.endswith((".", " "))
                   or reserved(p) for p in parts)):
        raise ValueError("unsafe path; use relative paths with / separators")
    return parts


def linked(st):
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & 0x400)


def local_path(root, name):
    path = root
    for part in safe_parts(name):
        path = path / part
        if linked(path.lstat()):
            raise ValueError("links and reparse points are not supported")
    if not path.resolve(strict=True).is_relative_to(root):
        raise ValueError("path outside project")
    return path


@contextmanager
def open_local(root, name):
    parts = safe_parts(name)
    if os.name == "posix":
        flags = os.O_RDONLY | os.O_NOFOLLOW
        parent = os.open(root, flags | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
    else:
        path = local_path(root, name)
        if not path.is_file():
            raise ValueError("expected a regular file")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        os.close(fd)
        raise ValueError("expected a regular file without hard links")
    with os.fdopen(fd, "rb") as stream:
        yield stream


def read_bytes(root, name, limit=MIB):
    with open_local(root, name) as stream:
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise ValueError("file exceeds read budget")
        return data


def json_object(data):
    obj = json.loads(data)
    if not isinstance(obj, dict):
        raise ValueError("expected JSON object")
    return obj


def rows(root, name, *, chain=False):
    try:
        data = read_bytes(root, name, 8 * MIB)
    except FileNotFoundError:
        return
    if chain and data and not data.endswith(b"\n"):
        raise ValueError("incomplete ledger line; retry after the writer finishes")
    for n, line in enumerate(data.splitlines()):
        if n >= 10000 or len(line) > MIB:
            raise ValueError("record budget exceeded")
        yield json_object(line)
