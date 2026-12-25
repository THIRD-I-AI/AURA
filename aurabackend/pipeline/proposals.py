"""What a heal answer says about proposals that a person has already approved (ADR-002 phase 2c)."""
from __future__ import annotations

from typing import Any, Dict


def approvals_used(repairs: Any) -> Dict[str, Dict[str, Any]]:
    """The approvals a heal answer's applied ``repairs`` ran under, by the id of the proposal each was given for.

    A repair applied under an approval comes back in ``repairs``, with the approval in its proof
    (``proof.approval.proposal_id``), and not in ``proposed_repairs``, so a run that read only those would keep calling
    the approved proposal pending."""
    found: Dict[str, Dict[str, Any]] = {}
    for repair in repairs if isinstance(repairs, list) else []:
        proof = repair.get("proof") if isinstance(repair, dict) else None
        approval = proof.get("approval") if isinstance(proof, dict) else None
        if isinstance(approval, dict) and approval.get("proposal_id"):
            found[str(approval["proposal_id"])] = approval
    return found
