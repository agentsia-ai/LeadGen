"""Outcome kinds and recording side effects for the outcomes log (A3)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import uuid4

from leadgen._time import now_utc
from leadgen.crm.suppression import sync_suppression_from_lead
from leadgen.models import Lead, LeadStatus

if TYPE_CHECKING:
    from leadgen.crm.database import LeadDatabase
    from leadgen.outreach.email import EmailSender

OUTCOME_KINDS = frozenset({
    "reply_positive",
    "reply_question",
    "reply_referral",
    "reply_not_now",
    "reply_declined",
    "ooo",
    "bounce_hard",
    "bounce_soft",
    "complaint",
    "unsubscribe",
    "signup_account",
    "signup_alerts",
    "paid",
})

REPLY_OUTCOME_KINDS = frozenset(
    k for k in OUTCOME_KINDS if k.startswith("reply_")
)


async def record_lead_outcome(
    db: LeadDatabase,
    lead: Lead,
    *,
    kind: str,
    occurred_at: datetime,
    touch_id: str | None = None,
    ooo_until: datetime | None = None,
    evidence: str = "",
    classified_by: str = "operator",
    notes: str = "",
    sender: EmailSender | None = None,
) -> dict:
    """Persist an outcome and apply pipeline side effects. Returns a summary dict."""
    kind = (kind or "").strip()
    if kind not in OUTCOME_KINDS:
        return {
            "error": f"Invalid kind {kind!r}. Must be one of: "
            f"{', '.join(sorted(OUTCOME_KINDS))}",
        }

    resolved_touch_id = touch_id
    if not resolved_touch_id:
        latest = await db.get_latest_touch(lead.id)
        if latest:
            resolved_touch_id = latest["touch_id"]

    recorded_at = now_utc()
    outcome_id = str(uuid4())

    if kind in REPLY_OUTCOME_KINDS:
        lead.status = LeadStatus.RESPONDED
        if resolved_touch_id:
            for record in lead.outreach_history:
                if record.id == resolved_touch_id:
                    record.replied_at = occurred_at
                    break

    if kind == "reply_declined":
        key = db.identity_key_from_lead(lead)
        if key:
            await db.add_suppression(
                key,
                "declined",
                source_lead_id=lead.id,
                display_name=lead.display_name,
                company_name=lead.company.name,
                evidence=evidence,
            )

    if kind == "unsubscribe":
        lead.status = LeadStatus.UNSUBSCRIBED
        await sync_suppression_from_lead(db, lead, evidence=evidence)

    if kind == "complaint":
        key = db.identity_key_from_lead(lead)
        if key:
            await db.add_suppression(
                key,
                "complaint",
                source_lead_id=lead.id,
                display_name=lead.display_name,
                company_name=lead.company.name,
                evidence=evidence,
            )

    if kind == "bounce_hard":
        if sender is None:
            return {"error": "bounce_hard requires an email sender context"}
        email = lead.contact.email or ""
        await sender.handle_bounce(lead, email, bounce_code=evidence or None)
        # handle_bounce already upserts; outcome insert still runs below
        await db.insert_outcome(
            outcome_id=outcome_id,
            lead_id=lead.id,
            touch_id=resolved_touch_id,
            kind=kind,
            occurred_at=occurred_at,
            recorded_at=recorded_at,
            ooo_until=None,
            evidence=evidence,
            classified_by=classified_by,
            notes=notes,
        )
        return {
            "outcome_id": outcome_id,
            "lead_id": lead.id,
            "touch_id": resolved_touch_id,
            "kind": kind,
            "status": lead.status.value,
        }

    if kind in ("signup_account", "signup_alerts", "paid"):
        lead.status = LeadStatus.CONVERTED
        await sync_suppression_from_lead(db, lead, evidence=evidence)

    if kind == "ooo":
        if ooo_until is None:
            return {"error": "ooo outcomes require ooo_until (ISO-8601 datetime)"}
        lead.next_eligible_at = ooo_until

    lead.touch()
    await db.upsert(lead)

    await db.insert_outcome(
        outcome_id=outcome_id,
        lead_id=lead.id,
        touch_id=resolved_touch_id,
        kind=kind,
        occurred_at=occurred_at,
        recorded_at=recorded_at,
        ooo_until=ooo_until if kind == "ooo" else None,
        evidence=evidence,
        classified_by=classified_by,
        notes=notes,
    )

    return {
        "outcome_id": outcome_id,
        "lead_id": lead.id,
        "touch_id": resolved_touch_id,
        "kind": kind,
        "status": lead.status.value,
        "next_eligible_at": (
            lead.next_eligible_at.isoformat() if lead.next_eligible_at else None
        ),
    }