"""List, rotate or revoke the key UASR receipts are signed with.

    python -m uasr.rotate_receipt_key list
    python -m uasr.rotate_receipt_key rotate --note "scheduled, 2026-12"
    python -m uasr.rotate_receipt_key revoke KID --reason "the key directory was exposed"

Run it where the key directory is: inside the uasr_service container (``docker compose exec uasr_service
python -m uasr.rotate_receipt_key list``), with the same AURA_RECEIPT_KEY_DIR the service has. It names the
directory it used, because with the variable unset it would create a new, empty keyring in the working
directory. The running service re-reads the keyring on every use, so a rotation takes effect on the next
heal without a restart.

``rotate`` issues a new key and retires the current one: receipts the old key signed still verify and
say which key signed them. ``revoke`` is for a key that may have leaked: its receipts still check
mathematically but are reported as untrusted, and a new key takes over if it was the current one.
Neither deletes anything. The first key is created the first time a receipt is signed, so ``list`` on a
service that has never healed a batch shows nothing.
"""
from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from shared.receipt_keys import Keyring, KeyringError


def _table(keyring: Keyring) -> str:
    keys = keyring.public_keys()
    where = f"receipt keys in {keyring.directory.resolve()}"
    if not keys:
        return f"no {where} yet"
    rows = [("kid", "status", "created_at", "retired_at", "revoked_at")] + [
        (k["kid"], str(k.get("status")), str(k.get("created_at")), str(k.get("retired_at") or "-"),
         str(k.get("revoked_at") or "-")) for k in keys]
    widths = [max(len(r[i]) for r in rows) for i in range(5)]
    return where + "\n" + "\n".join("  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)) for row in rows)


def main(argv: Optional[List[str]] = None, keyring: Optional[Keyring] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="show every key, with the dates it was current and its status")
    rotate = sub.add_parser("rotate", help="issue a new key and retire the current one")
    rotate.add_argument("--note", default="", help="why, kept beside the key")
    revoke = sub.add_parser("revoke", help="mark a key untrusted (a new one takes over if it was current)")
    revoke.add_argument("kid")
    revoke.add_argument("--reason", default="", help="why, kept beside the key")
    args = parser.parse_args(argv)

    ring = keyring or Keyring()
    try:
        if args.command == "rotate":
            print(f"new signing key: {ring.rotate(args.note)}")
        elif args.command == "revoke":
            ring.revoke(args.kid, args.reason)
            print(f"revoked {args.kid}")
        print(_table(ring))
    except KeyringError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
