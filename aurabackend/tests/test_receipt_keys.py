"""UASR receipt keys: key ids, rotation, revocation and offline verification.

The reason this exists is the BUG-189 follow-up: a receipt is only worth the key that signed it,
and a key that may have leaked has to be replaceable without invalidating every receipt it ever
signed. These tests use real Ed25519 keys on disk."""
from __future__ import annotations

import json
import os
import sys
import threading

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from shared.receipt_keys import Keyring, KeyringError, verify  # noqa: E402

PAYLOAD = b'{"batch":"b1","quarantined":3}'


@pytest.fixture
def ring(tmp_path):
    return Keyring(tmp_path / "receipts")


def test_the_first_use_creates_one_active_key_and_a_keyring_file(ring, tmp_path):
    kid, _ = ring.current()
    keys = ring.public_keys()
    assert [k["kid"] for k in keys] == [kid] and keys[0]["status"] == "active"
    assert keys[0]["created_at"].endswith("Z") and keys[0]["retired_at"] is None
    assert (tmp_path / "receipts" / "keyring.json").exists()
    assert (tmp_path / "receipts" / f"receipt-{kid}.pem").exists()


def test_the_key_id_comes_from_the_public_key_and_survives_a_restart(ring, tmp_path):
    kid, _ = ring.current()
    assert len(kid) == 16 and kid == ring.public_keys()[0]["kid"]
    assert Keyring(tmp_path / "receipts").current()[0] == kid  # a new process, the same key


@pytest.mark.skipif(os.name == "nt", reason="POSIX file modes")
def test_the_private_key_is_readable_by_its_owner_only(ring, tmp_path):
    kid, _ = ring.current()
    assert (tmp_path / "receipts" / f"receipt-{kid}.pem").stat().st_mode & 0o777 == 0o600


def test_a_signature_verifies_and_any_change_breaks_it(ring):
    kid, signature = ring.sign(PAYLOAD)
    keys = ring.public_keys()
    ok = verify(PAYLOAD, kid, signature, keys)
    assert ok.valid and ok.trusted and ok.key_status == "active"
    assert not verify(PAYLOAD + b" ", kid, signature, keys).valid
    assert not verify(PAYLOAD, kid, signature[:-4] + "AAAA", keys).valid
    assert not verify(PAYLOAD, kid, "not base64!", keys).valid
    unknown = verify(PAYLOAD, "0" * 16, signature, keys)
    assert not unknown.valid and "no key" in unknown.reason


def test_rotation_retires_the_old_key_but_its_receipts_still_verify(ring):
    old_kid, old_signature = ring.sign(PAYLOAD)
    new_kid = ring.rotate("scheduled")
    assert new_kid != old_kid
    keys = {k["kid"]: k for k in ring.public_keys()}
    assert keys[old_kid]["status"] == "retired" and keys[old_kid]["retired_at"]
    assert keys[new_kid]["status"] == "active"
    still = verify(PAYLOAD, old_kid, old_signature, list(keys.values()))
    assert still.valid and still.trusted and still.key_status == "retired"
    assert ring.sign(PAYLOAD)[0] == new_kid  # new receipts use the new key


def test_a_new_key_cannot_forge_an_old_keys_signature(ring):
    old_kid, _ = ring.sign(PAYLOAD)
    ring.rotate()
    _, forged = ring.sign(PAYLOAD)  # signed by the new key
    assert not verify(PAYLOAD, old_kid, forged, ring.public_keys()).valid


def test_a_revoked_key_still_checks_but_is_not_trusted(ring):
    kid, signature = ring.sign(PAYLOAD)
    ring.revoke(kid, "may have been read from the server")
    keys = ring.public_keys()
    result = verify(PAYLOAD, kid, signature, keys)
    assert result.valid and not result.trusted and result.key_status == "revoked"
    assert "revoked" in result.reason
    # revoking the current key puts a new one in its place
    assert [k["status"] for k in keys].count("active") == 1
    assert ring.current()[0] != kid


def test_revoking_an_unknown_key_is_an_error(ring):
    ring.current()
    with pytest.raises(KeyringError):
        ring.revoke("ffffffffffffffff")


def test_a_rotation_made_by_another_process_is_seen_at_once(tmp_path):
    service, script = Keyring(tmp_path / "r"), Keyring(tmp_path / "r")
    first = service.current()[0]
    new = script.rotate("run from the rotate script")
    assert service.current()[0] == new != first


def test_an_unreadable_keyring_is_an_error_not_a_reason_to_start_a_new_one(ring, tmp_path):
    kid, _ = ring.current()
    (tmp_path / "receipts" / "keyring.json").write_text("{ not json", encoding="utf-8")
    with pytest.raises(KeyringError):
        Keyring(tmp_path / "receipts").current()
    # the existing key file was not touched
    assert (tmp_path / "receipts" / f"receipt-{kid}.pem").exists()


def test_a_keyring_that_lists_no_keys_beside_key_files_is_a_truncated_one_not_a_new_one(ring, tmp_path):
    kid, _ = ring.current()
    (tmp_path / "receipts" / "keyring.json").write_text('{"version": 1, "keys": []}', encoding="utf-8")
    with pytest.raises(KeyringError, match="restore the keyring"):
        Keyring(tmp_path / "receipts").current()
    assert (tmp_path / "receipts" / f"receipt-{kid}.pem").exists()
    # with no key file beside it, an empty list is only a keyring that has not issued anything yet
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    (fresh / "keyring.json").write_text('{"version": 1, "keys": []}', encoding="utf-8")
    assert len(Keyring(fresh).current()[0]) == 16


def test_a_keyring_file_deleted_beside_key_files_is_not_a_reason_to_start_a_new_one(ring, tmp_path):
    kid, _ = ring.current()
    (tmp_path / "receipts" / "keyring.json").unlink()
    with pytest.raises(KeyringError, match="restore the keyring"):
        Keyring(tmp_path / "receipts").current()
    assert (tmp_path / "receipts" / f"receipt-{kid}.pem").exists()


def test_a_missing_private_key_stops_signing_instead_of_issuing_a_new_one(ring, tmp_path):
    kid, _ = ring.current()
    (tmp_path / "receipts" / f"receipt-{kid}.pem").unlink()
    with pytest.raises(KeyringError):
        Keyring(tmp_path / "receipts").sign(PAYLOAD)
    assert [k["kid"] for k in Keyring(tmp_path / "receipts").public_keys()] == [kid]


def test_the_public_key_list_carries_no_private_material(ring, tmp_path):
    ring.current()
    ring.rotate()
    text = json.dumps(ring.public_keys())
    assert "PRIVATE" not in text and '"d"' not in text
    assert "PRIVATE" not in (tmp_path / "receipts" / "keyring.json").read_text(encoding="utf-8")


def test_concurrent_first_use_creates_exactly_one_key(tmp_path):
    ring = Keyring(tmp_path / "receipts")
    seen = []
    threads = [threading.Thread(target=lambda: seen.append(ring.current()[0])) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(seen)) == 1 and len(ring.public_keys()) == 1
