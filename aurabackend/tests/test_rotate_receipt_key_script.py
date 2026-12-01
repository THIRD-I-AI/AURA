"""scripts/rotate_receipt_key.py: the operator's way to rotate or revoke the receipt signing key."""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.receipt_keys import Keyring  # noqa: E402

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "rotate_receipt_key.py"
_spec = importlib.util.spec_from_file_location("rotate_receipt_key", _SCRIPT)
script = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(script)


@pytest.fixture
def ring(tmp_path):
    return Keyring(tmp_path / "receipts")


def test_list_on_a_service_that_has_signed_nothing_says_so(ring, capsys):
    assert script.main(["list"], ring) == 0
    assert "no receipt keys yet" in capsys.readouterr().out


def test_rotate_retires_the_current_key_and_the_old_one_stays_listed(ring, capsys):
    first, _ = ring.current()
    assert script.main(["rotate", "--note", "scheduled"], ring) == 0
    out = capsys.readouterr().out
    new = ring.current()[0]
    assert new != first and f"new signing key: {new}" in out
    assert {k["kid"]: k["status"] for k in ring.public_keys()} == {first: "retired", new: "active"}
    assert first in out and "retired" in out


def test_revoke_marks_the_key_untrusted_and_a_new_one_takes_over(ring, capsys):
    first, _ = ring.current()
    assert script.main(["revoke", first, "--reason", "the directory was exposed"], ring) == 0
    assert ring.current()[0] != first
    statuses = {k["kid"]: k["status"] for k in ring.public_keys()}
    assert statuses[first] == "revoked" and "revoked" in capsys.readouterr().out


def test_revoking_an_unknown_key_is_an_error_not_a_traceback(ring, capsys):
    ring.current()
    assert script.main(["revoke", "0" * 16], ring) == 1
    assert "no receipt key" in capsys.readouterr().err
