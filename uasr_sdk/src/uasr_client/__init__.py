"""uasr-client: Python SDK + CLI for the AURA UASR self-healing service."""
from .client import (
    AsyncUASRClient,
    ReceiptError,
    UASRAPIError,
    UASRClient,
    UASRConnectionError,
    UASRError,
)
from .heal import MODES, HealResult, to_rows
from .models import (
    BaselineResult,
    DeploymentInfo,
    GateResult,
    IngestResult,
    MetricsSnapshot,
    SourceInfo,
)
from .receipt import ReceiptCheck, verify_receipt

__version__ = "0.2.0"

__all__ = [
    "UASRClient",
    "AsyncUASRClient",
    "UASRError",
    "UASRConnectionError",
    "UASRAPIError",
    "ReceiptError",
    "HealResult",
    "ReceiptCheck",
    "verify_receipt",
    "to_rows",
    "MODES",
    "BaselineResult",
    "IngestResult",
    "GateResult",
    "DeploymentInfo",
    "MetricsSnapshot",
    "SourceInfo",
    "__version__",
]
