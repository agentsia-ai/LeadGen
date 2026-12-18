"""Per-organization outreach throttle — open rounds and complaint/opt-out pauses."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from leadgen._time import now_utc, parse_iso
from leadgen.config.loader import LeadGenConfig, OrgLimitsConfig
from leadgen.crm.suppression import (
    SUPPRESSION_STATUSES,
    classify_suppression_reason,
)
from leadgen.models import Lead, LeadStatus

if TYPE_CHECKING:
    from leadgen.crm.database import LeadDatabase


def registrable_email_domain(email: str | None) -> str | None:
    """Last two dot labels of the email domain (med.uvm.edu -> uvm.edu)."""
    if not email or "@" not in email:
        return None
    domain = email.split("@", 1)[1].strip().lower()
    if not domain:
        return None
    parts = domain.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return domain


def email_matches_registrable_domain(email: str | None, registrable: str) -> bool:
    if not email or "@" not in email:
        return False
    host = email.split("@", 1)[1].lower()
    reg = registrable.lower()
    return host == reg or host.endswith("." + reg)


def org_key_for_lead(lead: Lead, mode: str) -> str | None:
    if mode == "email_domain":
        return registrable_email_domain(lead.contact.email)
    name = (lead.company.name or "").strip().lower()
    return name or None


def org_label(lead: Lead, mode: str) -> str:
    key = org_key_for_lead(lead, mode)
    if key:
        return key
    return "unknown organization"


def lead_has_open_round(lead: Lead) -> bool:
    """Open from first send until reply, suppression terminal, converted, or no_response."""
    if lead.touches_sent_in_round() < 1:
        return False
    if lead.has_reply_in_round():
        return False
    if lead.status in (
        LeadStatus.CONVERTED,
        LeadStatus.NO_RESPONSE,
        *SUPPRESSION_STATUSES,
    ):
        return False
    if lead.status in (LeadStatus.CONTACTED, LeadStatus.FOLLOWING_UP):
        return True
    return False


def _org_limits_cfg(config: LeadGenConfig) -> OrgLimitsConfig | None:
    limits = config.outreach.org_limits
    if not limits.enabled:
        return None
    return limits


async def leads_at_org(
    db: LeadDatabase,
    config: LeadGenConfig,
    org_value: str,
    *,
    limit: int = 500,
) -> list[Lead]:
    limits = _org_limits_cfg(config)
    if not limits:
        return []
    mode = limits.org_key
    needle = org_value.strip().lower()
    leads = await db.list(limit=limit)
    matched: list[Lead] = []
    for lead in leads:
        key = org_key_for_lead(lead, mode)
        if key and key == needle:
            matched.append(lead)
    return matched


async def org_pause_status(
    db: LeadDatabase,
    config: LeadGenConfig,
    org_value: str,
) -> dict[str, Any] | None:
    limits = _org_limits_cfg(config)
    if not limits:
        return None
    mode = limits.org_key
    pause_on = {r.strip().lower() for r in limits.pause_on if r.strip()}
    if not pause_on:
        return None

    leads = await leads_at_org(db, config, org_value)
    as_of = now_utc()
    window_start = as_of - timedelta(days=limits.pause_days)

    suppressions = await db.list_suppressions(limit=1000)
    key_to_lead = {
        db.identity_key_from_lead(lead): lead
        for lead in leads
        if db.identity_key_from_lead(lead)
    }

    best_pause: dict[str, Any] | None = None
    for row in suppressions:
        stored = row.get("reason") or ""
        info = classify_suppression_reason(stored)
        if info["canonical"] not in pause_on:
            continue
        created = parse_iso(row.get("created_at"))
        if created and created < window_start:
            continue
        key = row.get("suppression_key") or ""
        trigger = key_to_lead.get(key)
        if not trigger:
            src_id = row.get("source_lead_id")
            if src_id:
                trigger = next((l for l in leads if l.id == src_id), None)
        if not trigger:
            continue
        pause_until = (created or as_of) + timedelta(days=limits.pause_days)
        if pause_until <= as_of:
            continue
        candidate = {
            "paused": True,
            "reason": info["canonical"],
            "note": info.get("note") or "",
            "trigger_lead_id": trigger.id,
            "trigger_lead_name": trigger.display_name,
            "pause_until": pause_until.isoformat(),
        }
        if best_pause is None or candidate["pause_until"] > best_pause["pause_until"]:
            best_pause = candidate
    if best_pause:
        return best_pause

    # Fall back: scan suppression table for domain-level blocks matching org
    if mode == "email_domain":
        suppressions = await db.list_suppressions(limit=500)
        for row in suppressions:
            stored = row.get("reason") or ""
            info = classify_suppression_reason(stored)
            if info["canonical"] not in pause_on:
                continue
            created = parse_iso(row.get("created_at"))
            if created and created < window_start:
                continue
            key = row.get("suppression_key") or ""
            if key == db.domain_suppression_key(org_value):
                pause_until = (created or as_of) + timedelta(days=limits.pause_days)
                return {
                    "paused": True,
                    "reason": info["canonical"],
                    "note": info.get("note") or "",
                    "trigger_lead_id": row.get("source_lead_id"),
                    "trigger_lead_name": row.get("display_name"),
                    "pause_until": pause_until.isoformat(),
                }

    return {"paused": False}


async def open_rounds_at_org(
    db: LeadDatabase,
    config: LeadGenConfig,
    org_value: str,
) -> list[Lead]:
    leads = await leads_at_org(db, config, org_value)
    return [lead for lead in leads if lead_has_open_round(lead)]


async def check_org_outreach_allowed(
    db: LeadDatabase,
    config: LeadGenConfig,
    lead: Lead,
    *,
    opening_new_round: bool,
) -> tuple[bool, str | None]:
    """Return (True, None) if org limits allow outreach; else (False, reason)."""
    limits = _org_limits_cfg(config)
    if not limits:
        return True, None

    mode = limits.org_key
    org = org_key_for_lead(lead, mode)
    if not org:
        return True, None

    pause = await org_pause_status(db, config, org)
    if pause and pause.get("paused"):
        name = pause.get("trigger_lead_name") or "a lead"
        reason = pause.get("reason") or "suppression"
        return (
            False,
            f"Organization {org!r} is paused ({reason}) after {name!r} — "
            f"cannot approve or send to {lead.display_name!r}",
        )

    if not opening_new_round:
        return True, None

    open_leads = await open_rounds_at_org(db, config, org)
    # This lead may already count if it has an open round
    others = [l for l in open_leads if l.id != lead.id]
    if len(others) >= limits.max_active_per_org:
        blocker = others[0]
        return (
            False,
            f"Organization {org!r} already has {len(others)} open outreach rounds "
            f"(max {limits.max_active_per_org}) — blocked by {blocker.display_name!r} "
            f"({blocker.id})",
        )
    return True, None


def opening_new_round_on_send(lead: Lead, record) -> bool:
    """True when this send would be the first touch in the active round."""
    return record.sequence_step == 0 and lead.touches_sent_in_round() < 1


async def build_org_status(
    db: LeadDatabase,
    config: LeadGenConfig,
    org: str,
) -> dict[str, Any]:
    limits = _org_limits_cfg(config)
    if not limits:
        return {"error": "outreach.org_limits is disabled in config"}

    org_value = org.strip().lower()
    open_leads = await open_rounds_at_org(db, config, org_value)
    pause = await org_pause_status(db, config, org_value)

    return {
        "org": org_value,
        "org_key_mode": limits.org_key,
        "max_active_per_org": limits.max_active_per_org,
        "open_rounds": [
            {
                "lead_id": l.id,
                "name": l.display_name,
                "status": l.status.value,
                "active_round": l.active_round,
                "touches_sent": l.touches_sent_in_round(),
            }
            for l in open_leads
        ],
        "open_round_count": len(open_leads),
        "pause": pause or {"paused": False},
    }