"""What a heal answer says about proposals that a person has already approved (ADR-002 phase 2c)."""
from __future__ import annotations

from typing import Any, List, Set


def approved_ids(repairs: Any) -> Set[str]:
    """The ids of the proposals a heal answer's applied ``repairs`` ran under.

    A repair applied under an approval comes back in ``repairs``, with the approval in its proof
    (``proof.approval.proposal_id``), and not in ``proposed_repairs``, so a run that read only those would keep calling
    the approved proposal pending."""
    found: List[str] = []
    for repair in repairs if isinstance(repairs, list) else []:
        proof = repair.get("proof") if isinstance(repair, dict) else None
        approval = proof.get("approval") if isinstance(proof, dict) else None
        if isinstance(approval, dict) and approval.get("proposal_id"):
            found.append(str(approval["proposal_id"]))
    return set(found)
