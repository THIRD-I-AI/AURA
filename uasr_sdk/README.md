# uasr-client

Python SDK + CLI for the **AURA UASR** self-healing layer for data pipelines.

UASR compares each batch with its source's own history. It repairs a batch only
when the batch itself proves the repair, holds back everything it cannot prove
with the reason, and signs a receipt for what it did. This package is the client
surface: a typed Python client (sync + async) and a `uasr` command-line tool
over the service's REST API.

## Install

```bash
pip install -e uasr_sdk        # from the repo
```

## Python

```python
from uasr_client import UASRClient

history = [{"order_id": i, "amount": 20 + i % 400 / 4} for i in range(1000)]
new_batch = [{"order_id": i, "AMOUNT": str(20 + i % 400 / 4)} for i in range(1000, 1400)]   # renamed, and text

with UASRClient("http://localhost:8000/api/v1", api_key=TOKEN) as uasr:
    uasr.baseline("orders", history)
    clean, held, repairs, alerts, receipt = uasr.heal("orders", new_batch, mode="auto_heal_proven")
    print(len(clean), "rows to load,", len(held), "held")
    for r in repairs:
        print(r["type"], r["column"])    # rename amount, retype amount
```

`uasr.ingest(...)` only reports: it says whether a batch drifted and returns no rows.

Async is symmetric:

```python
from uasr_client import AsyncUASRClient

async with AsyncUASRClient("http://localhost:8000") as uasr:
    await uasr.register_baseline("orders", rows=history)
    result = await uasr.ingest("orders", rows=new_batch)      # the verdict; `heal` is on the sync client
```

## Drop-in healing for vendor feeds

```python
from uasr_client import UASRClient

uasr = UASRClient("https://HOST/api/v1", api_key=TOKEN)          # quarantine_only unless you say otherwise
clean, quarantined, repairs, alerts, receipt = uasr.heal("vendor_orders", df)   # a DataFrame or a list of dicts
```

`heal` returns the rows UASR let through, the rows it held back (each exactly as sent, with its position and the
reason), the repairs it applied or only proposed, any alerts (duplicate ids, null spikes), and a signed receipt it has
already verified. `mode="quarantine_only"` changes nothing you sent; `mode="auto_heal_proven"` applies only repairs the
batch itself proves, behind a canary that rolls them back. The guarantees, the limits and how receipts and signing keys
work are in [`docs/UASR_QUICKSTART.md`](../docs/UASR_QUICKSTART.md); `examples/vendor_feed_demo.py` runs a messy
week of partner data through both modes in two minutes, in-process or against a live deployment.

## CLI

```bash
export UASR_URL=http://localhost:8000

uasr deployment                              # show backend config
uasr baseline orders --file history.csv      # register a baseline
uasr ingest   orders --file batch.csv --batch-id b42
uasr drift    --source orders                # recent drift events
uasr metrics                                 # pipeline-health (Hᵤ)
uasr sources                                 # all sources + shim state
uasr approve  <recovery_id> --approver alice --note "verified"
uasr reject   <recovery_id> --approver alice --reason "false positive"
uasr proposals --source orders               # repairs held for a person: e.g. a unit change in integer cents
uasr approve-proposal <proposal_id> --approver alice --note "the vendor moved to cents"
uasr reject-proposal  <proposal_id> --approver alice --reason "that is a euro feed"
uasr revoke-proposal  <proposal_id> --approver alice --reason "the feed changed currency"
uasr rollback orders                         # stop applying the last approved repair
```

Batches load from **CSV** (header row → columns; numeric cells auto-cast)
or **JSON** (a list of objects, or `{"columns": [...], "rows": [...]}`).
Use `-` to read JSON from stdin.

## Configuration

| Option      | Env var        | Default                  |
|-------------|----------------|--------------------------|
| `--url`     | `UASR_URL`     | `http://localhost:8000`  |
| `--api-key` | `UASR_API_KEY` | *(none)*                 |
| `--timeout` | —              | `30.0` s                 |

## Errors

All failures raise a subclass of `UASRError`:

- `UASRConnectionError` — the service is unreachable.
- `UASRAPIError` — the service returned a non-2xx response
  (`.status_code`, `.detail`).

## Testing

```bash
cd uasr_sdk && pytest
```

Unit tests run against a mock ASGI transport (fast, no backend). The
integration test drives the **real** UASR FastAPI app in-process over an
ASGI transport — a genuine detect → gate → heal → persist round-trip with
no network server — and is skipped automatically if `aurabackend` is not
importable.
