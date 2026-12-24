"""BUG-669: the gateway's workers, and services that share the audit volume, append to one file.
Each process chained onto its own last record, so the file failed ``verify_chain`` as if it had
been tampered with."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared import audit_log


@pytest.fixture(autouse=True)
def enabled(monkeypatch):
    monkeypatch.setattr(audit_log, "AUDIT_ENABLED", True)


def _records(folder: Path) -> list:
    (path,) = folder.glob("audit-*.jsonl")
    assert audit_log.verify_chain(path)["failures"] == []
    return [json.loads(line)["payload"]["i"] for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("extra", ["", "x" * 30_000], ids=["short records", "records longer than one read"])
def test_two_writers_taking_turns_leave_one_chain(tmp_path, monkeypatch, extra):
    monkeypatch.setattr(audit_log, "MAX_FIELD_BYTES", 40_000)
    first, second = (audit_log._AuditWriter(tmp_path, "aura") for _ in range(2))
    for i in range(3):
        first.append("request", {"i": f"a{i}", "extra": extra})
        second.append("request", {"i": f"b{i}", "extra": extra})
        second.append("request", {"i": f"c{i}", "extra": extra})

    assert _records(tmp_path) == [f"{w}{i}" for i in range(3) for w in "abc"]


@pytest.mark.skipif(sys.platform == "win32", reason="the file lock is POSIX")
def test_processes_writing_at_the_same_time_leave_one_chain_and_lose_nothing(tmp_path):
    code = ("import sys\nfrom shared.audit_log import audit_event\n"
            "for i in range(50): audit_event('request', {'i': f'{sys.argv[1]}-{i}'})")
    env = {**os.environ, "AURA_AUDIT_ENABLED": "true", "AURA_AUDIT_DIR": str(tmp_path)}
    workers = [subprocess.Popen([sys.executable, "-c", code, str(n)], env=env,
                                cwd=Path(audit_log.__file__).parents[1]) for n in range(4)]
    assert [w.wait(timeout=120) for w in workers] == [0, 0, 0, 0]

    assert sorted(_records(tmp_path)) == sorted(f"{n}-{i}" for n in range(4) for i in range(50))


def test_a_record_lost_because_the_folder_cannot_be_made_is_counted_too(tmp_path):
    folder = tmp_path / "volume"
    folder.write_text("not a folder yet")
    writer = audit_log._AuditWriter(folder, "aura")
    writer.append("request", {"i": 1})
    folder.unlink()
    folder.mkdir()
    writer.append("request", {"i": 2})

    (path,) = folder.glob("audit-*.jsonl")
    assert audit_log.verify_chain(path)["gaps"] == [{"line": 1, "dropped_records": 1}]


@pytest.mark.parametrize("damage", [b'{"ts": "2026-', b'{"ts": "2026-\n', b"42\n"],
                         ids=["half a line", "half a line and a newline", "no record"])
def test_a_damaged_line_is_the_only_failure_and_costs_no_other_record(tmp_path, monkeypatch, damage):
    """BUG-677: the next record was written onto the half line, so it was lost and the one after it did not fit."""
    audit_log._AuditWriter(tmp_path, "aura").append("request", {"i": 1})
    (path,) = tmp_path.glob("audit-*.jsonl")
    with path.open("ab") as fh:
        fh.write(damage)
    writer = audit_log._AuditWriter(tmp_path, "aura")
    for i in (2, 3):
        writer.append("request", {"i": i})

    assert audit_log.verify_chain(path)["failures"] == [{"line": 2, "error": "not a record"}]
    kept = [json.loads(line) for n, line in enumerate(path.read_bytes().splitlines(), 1) if n != 2]
    assert [rec["payload"]["i"] for rec in kept] == [1, 2, 3]
    monkeypatch.setattr(audit_log, "AUDIT_DIR", tmp_path)
    assert audit_log.read_day_record_hashes(path.stem[-8:], "aura") == [rec["record_hash"] for rec in kept]


def _forge_the_last_record(path: Path) -> None:
    *lines, last = path.read_bytes().splitlines(keepends=True)
    rec = {k: v for k, v in json.loads(last).items() if k != "record_hash"}
    rec["payload"] = {"i": "something that did not happen"}
    rec["record_hash"] = hashlib.sha256(json.dumps(rec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    path.write_bytes(b"".join(lines) + json.dumps(rec).encode() + b"\n")
    assert audit_log.verify_chain(path)["ok"], "the forged file alone must pass, or this test proves nothing"


@pytest.mark.parametrize("tamper", [
    lambda path: path.write_bytes(b"".join(path.read_bytes().splitlines(keepends=True)[:-3])),
    lambda path: path.write_bytes(b""),
    lambda path: path.unlink(),
    _forge_the_last_record,
], ids=["last records removed", "file emptied", "file deleted", "last record replaced"])
def test_what_somebody_did_to_the_last_records_shows_after_the_next_one(tmp_path, tamper):
    writer, other = (audit_log._AuditWriter(tmp_path, "aura") for _ in range(2))
    for i in range(3):
        other.append("request", {"i": f"other {i}"})
        writer.append("request", {"i": i})
    (path,) = tmp_path.glob("audit-*.jsonl")
    tamper(path)
    writer.append("request", {"i": 3})

    assert [f["error"] for f in audit_log.verify_chain(path)["failures"]] == ["prev_hash mismatch"]
