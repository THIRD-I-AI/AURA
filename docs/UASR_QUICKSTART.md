# UASR quickstart: messy vendor data in, provable rows out

UASR sits between a third-party feed (vendor CSVs, SFTP drops, partner APIs) and your pipeline. It learns what a
source normally looks like, and when a batch drifts it does one of three things: lets the rows through untouched,
repairs them **only when the batch itself proves the repair**, or holds them back with the reason in plain English.
It never guesses. Every decision comes back with a signed receipt.

## Five lines

```python
import os
from uasr_client import UASRClient            # pip install ./uasr_sdk   (Python 3.9+, httpx, cryptography)

uasr = UASRClient("https://YOUR-HOST/api/v1", api_key=os.environ["AURA_TOKEN"])     # quarantine_only by default
clean, quarantined, repairs, alerts, receipt = uasr.heal("vendor_orders", df)       # a DataFrame or a list of dicts
load(clean)                                                                          # only what UASR let through
dead_letter(quarantined)                                                             # exact rows, each with its reason
```

The first batch you send for a source becomes its baseline, so start with a batch you trust (or call
`uasr.baseline(source, good_df)`). `heal` verifies the receipt before it returns and raises `ReceiptError` if it is
missing or does not match the data. Two minutes to see it work on a messy feed:
`python uasr_sdk/examples/vendor_feed_demo.py` (in-process, no server) or `--url https://HOST/api/v1 --api-key ...`.

## Two modes

| | `quarantine_only` (default) | `auto_heal_proven` |
|---|---|---|
| Rows nothing is wrong with | pass, exactly as sent | pass, exactly as sent |
| A repair the batch proves (rename, retype, unit change) | **nothing changes**: the rows it would touch are held as sent, with the repair returned as a proposal (`applied: False`) | **applied**, returned as `applied: True` with its proof |
| A fault nothing proves | the whole batch, or the rows involved, held with the reason | held with the reason (never guessed) |
| Duplicate ids, null spike, volume change | alert; rows pass untouched | alert; rows pass untouched |
| After a repair | n/a | a canary watches it on later batches and **rolls it back** if they contradict it; a rolled-back repair is not applied to that source again |

Start in `quarantine_only`: read what UASR would do for a week, then switch a source to `auto_heal_proven`.

## What is repaired, exactly

UASR repairs only these, and only when the batch satisfies the rule on its own data:

- **Rename**: a column that went missing and a new one that matches it by name or by its values (at least 90% of the
  values fit the old column's distribution).
- **Retype**: values that arrive as text but are numbers in the baseline, when every one casts back losslessly. Cells
  that do not (`N/A`, `three`) are held, one by one, with that reason; the rest are repaired.
- **Unit change by a power of ten**: only when exactly one factor brings the batch back inside the baseline, no
  neighbouring factor (x0.8, x1.25) also fits, and **every value restores exactly** at the column's recorded precision.
- **New column**: kept.

Everything else is held, not repaired, and the receipt says why. Known limits, measured and not hidden:

- A **rename and a unit change in the same batch** is held whole ("restoring it would be a guess").
- A unit change in **integer cents** on an ordinary money column is usually held, not repaired: on the demo feed the
  scale is not pinned down tightly enough, and on narrower columns 8 to 17% of cent values fail the exact round trip,
  which holds the whole batch (BUG-622). This is the most common real unit fault, so expect to see it in quarantine.
- Duplicates and null spikes are alerts, not repairs.

On the project's benchmark (public datasets plus synthetic feeds, thousands of faulted batches per lane) the
repairs it applied were right in **every** case (precision 1.0000 on all four lanes) and no clean batch was falsely
flagged. The share it healed automatically is lower: about 71% of synthetic faults, 52% of faults on real datasets,
79% in steady-state runs; detection is 94% to 100%. Your feeds will differ, which is why the default mode changes nothing.

## The receipt

Each heal returns a receipt signed with Ed25519 and chained into a per-tenant audit ledger. It records fingerprints of the
rows sent, returned and held, the repairs applied or proposed with a digest of their proof, the reason each row was
held, and the canary's keep and roll-back decisions. It contains no row data. `result.verify()` checks it offline
against the key list at `GET /api/v1/uasr/receipts/keys`; save that list once (`uasr.save_public_keys("keys.json")`) and
pass `pinned_keys="keys.json"` if you do not want to trust the server for it.

A receipt proves what UASR says it did to those rows and that the record has not been altered since. It does not prove the
vendor's data is right, and it does not replace your own checks.

**Signing keys.** Receipts use a new key set with key ids, rotation and revocation: a retired key's receipts still
verify, and a revoked key's are reported untrusted. They are not signed with the older audit-certificate key, which sat on
a server whose files any signed-in user could read for two months (BUG-189) with no logs to say whether anyone did.
The first receipt key was created on **DATE-OF-FIRST-LIVE-KEY (to be filled in at the first live run)**; the key list
shows each key's start date and status.

## What leaves your network

Rows are sent to the UASR service you point at: use the hosted instance only with data you may share, or run it yourself
(`deploy/aws-free-tier`). Receipts contain fingerprints, not rows.
