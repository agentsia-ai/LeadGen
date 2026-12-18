"""Lead suppression — permanent opt-out from fetch/enrich/contact.

Suppression is keyed on email-independent identity (name + company, same as
dedup) and optionally on company domain. Records live in a separate table so
they survive lead-row deletion (cleanup delete must NOT add suppressions).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from leadgen.models import Lead, LeadStatus

if TYPE_CHECKING:
    from leadgen.crm.database import LeadDatabase

# Canonical reasons written on new suppression rows.
SUPPRESSION_REASONS = frozenset({
    "declined",
    "opted_out",
    "bounce_hard",
    "complaint",
    "converted",
    "icp_mismatch",
    "manual",
})

# Legacy DB / tag / status strings mapped for operator reporting only.
LEGACY_SUPPRESSION_REASON_MAP: dict[str, str] = {
    "closed_lost": "declined",
    "unsubscribed": "opted_out",
    "bounced": "bounce_hard",
    "replied-no": "declined",
    "replied_no": "declined",
    "do-not-contact": "manual",
    "dnc": "manual",
}

STATUS_TO_SUPPRESSION_REASON: dict[LeadStatus, str] = {
    LeadStatus.CLOSED_LOST: "declined",
    LeadStatus.UNSUBSCRIBED: "opted_out",
    LeadStatus.BOUNCED: "bounce_hard",
    LeadStatus.CONVERTED: "converted",
}

SUPPRESSION_STATUSES = frozenset(STATUS_TO_SUPPRESSION_REASON.keys())

SUPPRESSION_TAGS = frozenset({
    "replied-no",
    "do-not-contact",
    "dnc",
})


def classify_suppression_reason(stored_reason: str) -> dict[str, str]:
    """Map a stored reason to a canonical label for reporting.

    Returns ``{"kind": "canonical"|"legacy", "canonical": ..., "stored": ...,
    "note": ...}``. If *stored_reason* is already canonical, ``canonical``
    equals ``stored``. Values like ``icp_mismatch: off-vertical note`` map to
    the canonical prefix with the remainder in ``note``. Unmapped values return
    ``kind: legacy`` and ``canonical: legacy``.
    """
    stored = (stored_reason or "").strip()
    if stored in SUPPRESSION_REASONS:
        return {
            "kind": "canonical",
            "canonical": stored,
            "stored": stored,
            "note": "",
        }
    for canonical in SUPPRESSION_REASONS:
        prefix = f"{canonical}:"
        if stored.startswith(prefix):
            note = stored[len(prefix) :].strip()
            return {
                "kind": "canonical",
                "canonical": canonical,
                "stored": stored,
                "note": note,
            }
    mapped = LEGACY_SUPPRESSION_REASON_MAP.get(stored.lower())
    if mapped:
        return {
            "kind": "canonical",
            "canonical": mapped,
            "stored": stored,
            "note": "",
        }
    return {
        "kind": "legacy",
        "canonical": "legacy",
        "stored": stored,
        "note": "",
    }


def lead_triggers_suppression(lead: Lead) -> str | None:
    """Return the canonical suppression reason if *lead* should be suppressed."""
    if lead.status in SUPPRESSION_STATUSES:
        return STATUS_TO_SUPPRESSION_REASON[lead.status]
    for tag in lead.tags:
        low = tag.lower()
        if low == "replied-no":
            return "declined"
        if low in ("do-not-contact", "dnc"):
            return "manual"
    return None


async def sync_suppression_from_lead(
    db: LeadDatabase,
    lead: Lead,
    *,
    evidence: str | None = None,
) -> bool:
    """Add *lead* to the suppression set when status/tags warrant it.

    Only the name+company identity key is recorded — not the domain — so
    closing one person does not suppress an entire company. Domain-level
    blocks are operator-initiated via the suppress CLI.

    Returns True if a new suppression row was inserted.
    """
    reason = lead_triggers_suppression(lead)
    if not reason:
        return False

    key = db.identity_key_from_lead(lead)
    if not key:
        return False
    return await db.add_suppression(
        key,
        reason,
        source_lead_id=lead.id,
        display_name=lead.display_name,
        company_name=lead.company.name,
        evidence=evidence or "",
    )


async def check_lead_suppressed(db: LeadDatabase, lead: Lead) -> tuple[bool, str | None]:
    """Return (True, reason) if *lead* matches the suppression set."""
    return await db.check_lead_suppressed(lead)


def _suppression_target_modes(
    *,
    lead_id: str | None = None,
    name: str | None = None,
    company: str | None = None,
    domain: str | None = None,
    suppression_key: str | None = None,
) -> int:
    """Count how many explicit identification modes were provided."""
    return sum(
        bool(x)
        for x in (
            lead_id,
            domain,
            name and company,
            suppression_key,
        )
    )


async def add_operator_suppression(
    db: LeadDatabase,
    *,
    lead_id: str | None = None,
    name: str | None = None,
    company: str | None = None,
    domain: str | None = None,
    reason: str = "manual",
    evidence: str = "",
) -> dict:
    """Add a manual suppression (MCP/CLI). One explicit target required."""
    if _suppression_target_modes(
        lead_id=lead_id, name=name, company=company, domain=domain
    ) != 1:
        return {
            "error": "Specify exactly one of: lead_id, domain, or both name and company.",
        }

    reason = (reason or "manual").strip()
    if reason not in SUPPRESSION_REASONS:
        return {
            "error": (
                f"Invalid reason {reason!r}. Must be one of: "
                f"{', '.join(sorted(SUPPRESSION_REASONS))}"
            ),
        }

    if lead_id:
        lead = await db.get(lead_id)
        if not lead:
            return {"error": f"Lead not found: {lead_id}"}
        key = db.identity_key_from_lead(lead)
        if not key:
            return {
                "error": "Lead lacks both person name and company — cannot suppress.",
            }
        added = await db.add_suppression(
            key,
            reason,
            source_lead_id=lead.id,
            display_name=lead.display_name,
            company_name=lead.company.name,
            evidence=evidence,
        )
        return {
            "added": added,
            "suppression_key": key,
            "reason": reason,
            "display_name": lead.display_name,
            "company_name": lead.company.name,
        }

    if domain:
        key = db.domain_suppression_key(domain)
        added = await db.add_suppression(
            key,
            reason,
            company_name=domain,
            evidence=evidence,
        )
        return {
            "added": added,
            "suppression_key": key,
            "reason": reason,
            "company_name": domain,
        }

    contact = {"full_name": name, "first_name": "", "last_name": ""}
    company_dict = {"name": company}
    key = db._name_company_key(contact, company_dict)
    if not key:
        return {"error": "name and company must both be non-empty."}
    added = await db.add_suppression(
        key,
        reason,
        display_name=name,
        company_name=company,
        evidence=evidence,
    )
    return {
        "added": added,
        "suppression_key": key,
        "reason": reason,
        "display_name": name,
        "company_name": company,
    }


async def remove_operator_suppression(
    db: LeadDatabase,
    *,
    suppression_key: str | None = None,
    lead_id: str | None = None,
    name: str | None = None,
    company: str | None = None,
    domain: str | None = None,
) -> dict:
    """Remove a manual suppression. One explicit target required."""
    if _suppression_target_modes(
        suppression_key=suppression_key,
        lead_id=lead_id,
        name=name,
        company=company,
        domain=domain,
    ) != 1:
        return {
            "error": (
                "Specify exactly one of: suppression_key, lead_id, domain, "
                "or both name and company."
            ),
        }

    if suppression_key:
        key = suppression_key
        label_company = None
        label_name = None
    elif lead_id:
        lead = await db.get(lead_id)
        if not lead:
            return {"error": f"Lead not found: {lead_id}"}
        key = db.identity_key_from_lead(lead)
        if not key:
            return {
                "error": "Lead lacks both person name and company — cannot unsuppress.",
            }
        label_name = lead.display_name
        label_company = lead.company.name
    elif domain:
        key = db.domain_suppression_key(domain)
        label_company = domain
        label_name = None
    else:
        contact = {"full_name": name, "first_name": "", "last_name": ""}
        company_dict = {"name": company}
        key = db._name_company_key(contact, company_dict)
        if not key:
            return {"error": "name and company must both be non-empty."}
        label_name = name
        label_company = company

    removed = await db.remove_suppression(key)
    result: dict = {"removed": removed, "suppression_key": key}
    if label_name:
        result["display_name"] = label_name
    if label_company:
        result["company_name"] = label_company
    return result