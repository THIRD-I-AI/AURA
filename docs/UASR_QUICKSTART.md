# UASR quickstart: messy vendor data in, provable rows out

UASR sits between a third-party feed (vendor CSVs, SFTP drops, partner APIs) and your pipeline. It learns what a
source normally looks like, and when a batch drifts it does one of three things: lets the rows through untouched,
repairs them **only when the batch itself proves the repair**, or holds them back with the reason in plain English.
It does not apply a repair it cannot prove. Every call comes back with a signed receipt.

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
missing, is not trusted, or does not describe the data and the response it came with; the error carries the result the
service had already produced (`error.result`), and retrying heals the batch a second time. Two minutes to see it work
on a messy feed: `python uasr_sdk/examples/vendor_feed_demo.py` (in-process, no server) or
`--url https://HOST/api/v1 --api-key ...`.

Sending data:

- **Batch size.** Send up to about 10,000 rows per call to the small hosted box (the UASR container is limited to
  220 MB there). 100,000 rows of six columns took about 8 seconds and half a gigabyte of memory on a development
  machine, and the response repeats each hold reason once per held row.
- **DataFrames.** Missing markers (`NaN`, `NaT`, `pd.NA`) are sent as null, timestamps as ISO text, and a `Decimal` as a
  float: beyond about 15 significant digits it loses precision, and one too large for a float becomes null, so send such
  a column as text. An integer column with a blank cell becomes `float64` in pandas and then reaches UASR as numbers it
  reads as a retyped column: use the nullable `Int64` dtype to keep integers. A DataFrame with duplicate column names is
  refused.
- **Records that omit a key.** The columns of the whole batch are sent, not those of the first row. So a column that some
  rows of the baseline have, and no row of a later batch has, is reported as a missing column (BUG-632): send an optional
  column as null in every row, which a DataFrame does for you.
- **Batch ids.** The service names the batch in every response and the receipt names it too. Pass your own unique
  `batch_id` per call and a response or receipt replayed from another call is refused; without one the id is the
  service's and nothing ties a response to the call that asked for it.
- **An empty batch** makes no call and returns no receipt.

## Two modes

| | `quarantine_only` (default of the Python client) | `auto_heal_proven` |
|---|---|---|
| Rows nothing is wrong with | pass, exactly as sent | pass, exactly as sent |
| A repair the batch proves (rename, retype, unit change) | **nothing changes**: the rows it would touch are held as sent, with the repair returned as a proposal (`applied: False`) | **applied**, returned as `applied: True` with its proof |
| A fault nothing proves | the rows involved, or the whole batch, held with the reason | held with the reason |
| Repeated ids, null spike | alert; rows pass untouched | alert; rows pass untouched |
| A repair a person approved earlier | **not applied**: rows come back as sent, so the fault it answers is held on every batch (nobody is asked again): run such a source in `auto_heal_proven` | applied to every batch, until one arrives that is right without it: that batch passes as sent and the repair ends, with an alert of type `repair_ended` |
| After a repair | n/a | a canary watches it on later batches and **rolls it back** if they contradict it. A rolled-back repair is blocked for an hour (6 hours, then 24, if it is rolled back again within a week); after that it is applied again only if a later batch proves it again |

Start in `quarantine_only`: read what UASR would do for a week, then switch a source to `auto_heal_proven`. In
`quarantine_only` the client checks for itself, whatever the receipt says, that the rows it got back are the rows you
sent (the clean ones are the sent rows minus the held ones, each held row is the row at its index) and raises
`UASRError` if they are not; it also refuses a service that does not echo the mode back, because an older one would
apply repairs.

**The HTTP API defaults to `auto_heal_proven`**, which is what `/uasr/heal` has always done, so existing callers do not
change. From another language, or with plain `requests`, send `"mode": "quarantine_only"` yourself.

**Alerts.** Repeated ids are reported most reliably when you name the key
(`metadata={"key_columns": ["order_id"]}` on the baseline): with a declared key every keyed
duplicate in the benchmark was caught, and without one a few repeated rows on a small table can pass unreported.
A name that is no column of the baseline's rows is refused.
A volume change is reported only for complete runs: put `metadata={"complete_run": True}` on the baseline and on the
batch, and the run sizes must differ a lot (a hundredfold).

## What is repaired, exactly

UASR repairs only these, and only when the batch satisfies the rule on its own data:

- **Rename**: a column that went missing and a new one that matches it: the same name once case and separators are
  ignored, or at least 99% of its values fit the old column's distribution with no second candidate that fits at 90%.
- **Retype**: values that arrive as text but are numbers in the baseline, when every one casts back losslessly. Cells
  that do not (`N/A`, `three`) are held, one by one, with that reason; the rest are repaired.
- **Unit change by a power of ten**: only when exactly one factor brings the batch back inside the baseline, no
  neighbouring factor (x0.8, x1.25) also fits, **every value restores exactly** at the column's recorded precision, and
  at least ten of the values carry the digits that only a multiplication leaves (`19.99 * 100` is `1998.9999999999998`
  in a feed that computes in floats). Without those digits (integer cents, for one) the repair is proposed, and applied
  only once a person approves the proposal (below). In a two-decimal column about one value in four carries them after
  x10 or after a division, one in ten after x100 and one in eighty after x1000, so a few hundred rows sent x1000 are
  only proposed.
- **New column**: kept.

Everything else is held, not repaired, and the response says why. Known limits, measured and not hidden:

- A column whose new name does not match the old one, so that the rename has to be proven by its values, and that is
  **also rescaled in the same batch**, is held whole ("restoring it would be a guess"): its values no longer match the
  baseline column. A rename the name shows (only case and separators differ) plus a unit change is repaired, and so is a
  rename by values plus a unit change on another column.
- A unit change is **held as sent and proposed**, in either mode, when a currency conversion could have left the same
  kind of values. `proposed_repairs` then carries the `rescale` with its factor and its proof. That is so for:
  - whole numbers: a two-decimal amount as integer cents (`19.99` as `1999`), a height of `172.3` as `1723`, whole
    thousands of dollars as thousands (`92000` as `92`). Each restores to a valid value, whatever was done to it;
  - whole numbers that end in zeros: a price of `126` at 104 yen is `13104`, a yen price list says `13100`, and that
    divides by 100 to a whole `131`;
  - a column that uses all the digits of a float (`36.84129731003271`), where every value restores by any factor. An
    approval often does not help such a column: a batch stays held if any of its values restores to more than one number
    (BUG-666).

  A rate within a few percent of 1 cannot be told from the unit change by any batch of ordinary size (a version that
  applied integer cents repaired 34 of 150 x0.98 conversions wrongly). A person approves the proposal once, and later
  batches are repaired (Proposals, below).
- The digits of a multiplication prove **the multiplication, not the currency**. Amounts converted at a rate near 1 and
  rounded to cents before they were multiplied come back as the converted amounts, marked healed. The same amounts with no
  unit change pass as clean: no batch of ordinary size shows a rate near 1, so a change of currency has to come from the
  vendor. Nor does anything show that a few rows of a batch are in another currency than the rest.
- On **the day a feed changes its unit**, rows still in the old unit can be among the new ones. A row that is an ordinary
  value as sent and out of range once restored is held, with that reason. A row that reads as ordinary both ways is
  restored with the rest: in a column that holds both `0.42` and `42.00`, nothing shows that `42.00` was sent in dollars.
- A unit change has to be **pinned down by the batch itself**: a few hundred rows of a wide column (a lognormal amount)
  cannot tell x100 from x80 or x125 and are held with "the values do not pin the scale down". On the demo feed, against
  its 1,000-row baseline, 92 of 100 batches of 1,000 rows pinned it and 100 of 100 of 2,000 rows; of batches of 120 rows
  against a 400-row baseline, none did (BUG-622). A column whose declared type changes
  with its unit (integer cents sent with a schema snapshot that says `int`) is held without a proposal (BUG-631).
- A unit change that makes the values **smaller** is repaired when the values carry the digits a division leaves
  (`19.99 / 100` is `0.19989999999999997`) and proposed when whole units arrive in a larger whole unit (above). Written
  to a few decimals (`0.1999`), or sent as dollars to a baseline of integer cents, it is held with a reason that does
  not name the unit change, and not proposed (BUG-635).
- Duplicates and null spikes are alerts, not repairs.

**What the benchmark says**, by lane (synthetic faults, public real datasets, steady-state streams; ADR-002): no wrong
repair in 5,163 synthetic, 4,553 real and 734 steady-state repaired batches, and no false alarm on clean batches.
It repaired automatically 68.3% of synthetic faults, 50.2% of faults on real datasets and 78.1% in steady state, and
detected 100%, 93.9% and 99.0%. What it does not catch: in the real-data lane 550 of 8,950 faulted batches were
not reported at all (448 repeated rows on tables with no declared key, 65 rescales by x2.5 or x7 that the detector
could not see, 25 rescales, 10 null spikes, 2 combinations). One wrong-value case is open (BUG-621): in a batch that
also contains a proven repair, a single value scaled by 100 in a small-count column can come back marked healed.
A lane of its own covers integer minor units (500 trials per fault, `tests/accuracy/test_heal_accuracy_fixed_point.py`):
no value returned or changed in any trial; the cents change proposed in 29.6% of its batches; the x0.8, x0.98
and x1.02 currency conversions rounded to whole units held in all 1,500 (x0.8 never proposed, the near-1 ones in
23% and 24%, which is the limit above).
Your feeds will differ, which is why the default mode changes nothing.

## Proposals: approve a repair once

A repair the data supports but cannot prove (a unit change in integer cents, for one) is held and proposed.
UASR files the proposal once per source, however many batches raise it:

```python
result = client.heal("vendor_orders", rows)
result.proposals     # [{'type': 'rescale', 'column': 'amount', 'proposal_id': '...', 'status': 'pending', 'times_seen': 3, ...}]
client.proposals()   # everything pending, newest first
client.approve_proposal(pid, approver="you@example.com", note="the vendor moved to cents on Thursday")
```

Approving authorizes **that one repair for that one source**, and means you vouch that the feed is in this unit and
this currency: a conversion rate near the factor looks the same in the data, so approve only after the vendor confirms
both. It applies nothing by itself and is not a standing transform: every later batch is still held to the whole proof
(the factor must be the one power of ten that fits, no neighbour fits, every value restores exactly, the rows land inside
the baseline's range), and the canary watches it like any other repair. The signed receipt of each batch names the
approved proposals it applied and the ones it held rows for (`proposals`, with `applied` true or false); the heal
response also says whose approval it was and until when it holds (`repairs[].proof.approval`).

When the feed changes again:

- **Back to dollars** needs nothing: a batch that fits the baseline is untouched.
- **To another power of ten** is judged on its own: repaired if the batch proves it, otherwise a new proposal.
- **To a conversion rate near 1** is still repaired under the approval, and the amounts are wrong. No batch can show it,
  so revoke the approval before the currency changes. A batch whose mean is more than 3 standard errors from the
  baseline's comes back with an `approval_mean_shift` alert, but do not rely on it. Of 100 batches of 2,000 rows of the
  demo feed per rate, 92 or more were repaired at every rate from x0.9 to x1.03 and 61 at x1.05; the alert came with 23
  of them at x0.9, none at x0.95 to x0.99, 4 at x1.02, 12 at x1.03 and 21 at x1.05.
- **To a rate further away** is held with the reason, and nothing is proposed.

An approval **lapses** after 90 days (`expires_in_days`, at most 365), and `revoke_proposal` ends it sooner. It was
given for bringing the feed back to one baseline, so it does not hold while the column has another one
(`client.baseline(..., replace=True)` says how many approvals that ended). Registering the same rows again changes
nothing, and registering the old baseline again brings the approval back unless somebody has decided on the repair since.
When an approval has lapsed or the baseline is
another one, the next batch that needs the repair is held and the proposal is `pending` again. A revoked one stays held
until someone approves it again, even in a batch whose own digits would prove it, and so does a rejected one
(`reject_proposal`), which also stops showing as pending.

Each decision is chained into your audit ledger with who made it and until when. An approval holds only once the ledger
has it. If the ledger does not answer, the approval is saved and answered with a 503, and it takes effect by itself when
the next drifted batch, list or decision finds the ledger back. A rejection or a revoke holds at once and its record follows in
the same way; `ledger_hash` is null until then.

Where it shows: the app (the Healing Queue, and the result of a pipeline run; both can end an approval), heal responses
and receipts (`proposed_repairs`), pipeline and ETL runs (`heal.proposals`, and `proposed_repairs` per source), the gateway (`/api/v1/uasr/proposals`) and the CLI (`uasr proposals`,
`uasr approve-proposal`). An approved repair comes back in `proposed_repairs`, marked `approved`, when it was not applied:
in `quarantine_only`, which never applies one, and in a batch that another column holds (every repair proposed for a
source has to be approved before its rows come through). Rows already held are not released by an approval; the next run,
or a re-send of the batch, is healed.

## The receipt

Each heal returns a receipt signed with Ed25519 and chained into a per-tenant audit ledger. It records fingerprints of
the rows sent, returned and held, the repairs applied or proposed with a digest of their proof, the proposals they
belong to, a digest of each group
of hold reasons and of each alert, and the canary's keep and roll-back decisions. **It contains no cell value**: only
counts, column and rule names, and SHA-256 digests. The text of a reason or an alert is in the response, and its digest
in the receipt binds the two; those digests are salted with a value (`receipt_salt`) that comes back in the response and
is not in the receipt, so a receipt handed on without its response does not let a reader guess a cell out of a reason.
The row fingerprints are not salted, so that whoever holds the data can check them: a digest of a row with little entropy
can be confirmed by someone who guesses the row, so give a receipt to the parties who may already see the data.

`result.verify()` checks it offline: the signature, the ledger link, the three row fingerprints, and that the repairs,
alerts, hold reasons, counts, mode, source and batch id in the response are the ones the receipt signed. (Other fields of
the response, such as `reason` or `severity`, are not part of the receipt. Of a proposal it signs the id, the type, the
column, the status and whether it was applied, not its `warning` or who decided and until when: the audit ledger has the
decision itself.) It checks
against the key list at `GET /api/v1/uasr/receipts/keys`, which the client keeps for five minutes (so a key revoked on the
service stops being trusted by a long-lived client within that time); save the list once
(`uasr.save_public_keys("keys.json")`) and pass `pinned_keys="keys.json"` if you do not want to trust the server for it.

A receipt proves what UASR says it did to those rows and that the record has not been altered since. It does not prove
the vendor's data is right, and it does not replace your own checks. If the audit ledger or the signing keys are
unavailable the heal still returns its rows, with `receipt: null` and the cause in `receipt_error`; the Python client
raises `ReceiptError` (carrying the rows) unless you pass `verify_receipts=False`. A heal waits for the audit ledger
about five seconds, up to roughly thirteen if a write is already in flight inside it.

**Signing keys.** Receipts use a new key set with key ids, rotation and revocation: a retired key's receipts still
verify, and a revoked key's are reported untrusted. Operators list, rotate and revoke with
`docker compose exec uasr_service python -m uasr.rotate_receipt_key list | rotate | revoke KID` (it names the key
directory it used; the service re-reads the keyring on every use). These keys are not the older audit-certificate key, which sat on a server whose files
any signed-in user could read for two months (BUG-189) with no logs to say whether anyone did.
The first receipt key was created on **DATE-OF-FIRST-LIVE-KEY (to be filled in at the first live run)**; the key list
shows each key's start date and status.

**Keep the key directory.** Both Compose deployments keep it on the data volume (`/data/keys/receipts`). The Helm chart
does not set `AURA_RECEIPT_KEY_DIR` and gives the UASR container no persistent volume: set it to a mounted directory
before you issue receipts, or each redeploy creates a new key and your old receipts name a key the service no longer
lists. Run one UASR replica, or share the directory; replicas with separate directories sign with separate keys.

## What leaves your network

Rows are sent to the UASR service you point at: use the hosted instance only with data you may share, or run it yourself
(`deploy/aws-free-tier`). Receipts contain digests, not cell values. **UASR calls no external AI.** Detection, diagnosis,
proofs and shims are deterministic code inside the service: it has no path to a model provider (no provider package, no
provider API address, no handle to a model), and a test in the build fails if one is added. Nothing about your data, not
the rows, the column names or the statistics of how they moved, is sent to an AI service, whatever keys the server's
environment holds.
