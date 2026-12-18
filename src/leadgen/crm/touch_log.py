"""Touch and outcome table DDL shared by SQLite and D1 adapters."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import TYPE_CHECKING, Any

from leadgen._time import now_utc

if TYPE_CHECKING:
    from leadgen.config.loader import LeadGenConfig
    from leadgen.models import OutreachRecord

TOUCH_OUTCOME_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS touches (
        touch_id TEXT PRIMARY KEY,
        lead_id TEXT NOT NULL,
        client TEXT,
        campaign TEXT,
        batch_tag TEXT,
        round INTEGER NOT NULL,
        touch_in_round INTEGER NOT NULL,
        touch_overall INTEGER NOT NULL,
        structure TEXT,
        angle TEXT,
        cta TEXT,
        subject TEXT,
        body TEXT NOT NULL,
        body_sha256 TEXT NOT NULL,
        word_count INTEGER NOT NULL,
        prompt_version TEXT,
        model TEXT,
        drafted_at TEXT,
        approved_at TEXT,
        scheduled_for TEXT,
        sent_at TEXT NOT NULL,
        send_index_today INTEGER NOT NULL,
        calendar_ref TEXT,
        days_to_calendar_ref INTEGER,
        message_id TEXT,
        in_reply_to TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_touches_lead_id ON touches(lead_id)",
    "CREATE INDEX IF NOT EXISTS idx_touches_sent_at ON touches(sent_at)",
    """
    CREATE TABLE IF NOT EXISTS outcomes (
        outcome_id TEXT PRIMARY KEY,
        lead_id TEXT NOT NULL,
        touch_id TEXT,
        kind TEXT NOT NULL,
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        ooo_until TEXT,
        evidence TEXT DEFAULT '',
        classified_by TEXT DEFAULT 'operator',
        notes TEXT DEFAULT ''
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_outcomes_lead_id ON outcomes(lead_id)",
    "CREATE INDEX IF NOT EXISTS idx_outcomes_touch_id ON outcomes(touch_id)",
)


def body_sha256(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def word_count(body: str) -> int:
    return len(re.findall(r"\S+", body or ""))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def build_touch_row(
    *,
    config: LeadGenConfig,
    lead_id: str,
    record: OutreachRecord,
    sent_at: datetime,
    touch_overall: int,
    send_index_today: int,
    message_id: str | None = None,
    in_reply_to: str | None = None,
) -> dict[str, Any]:
    """Build column values for an insert into ``touches``."""
    return {
        "touch_id": record.id,
        "lead_id": lead_id,
        "client": (config.client_name or "").strip() or None,
        "campaign": record.campaign,
        "batch_tag": record.batch_tag,
        "round": record.round,
        "touch_in_round": record.touch_in_round,
        "touch_overall": touch_overall,
        "structure": record.structure,
        "angle": record.angle,
        "cta": record.cta,
        "subject": record.subject,
        "body": record.body,
        "body_sha256": body_sha256(record.body),
        "word_count": word_count(record.body),
        "prompt_version": record.prompt_version,
        "model": record.model,
        "drafted_at": _iso(record.drafted_at),
        "approved_at": _iso(record.approved_at),
        "scheduled_for": _iso(record.scheduled_for),
        "sent_at": sent_at.isoformat(),
        "send_index_today": send_index_today,
        "calendar_ref": record.calendar_ref,
        "days_to_calendar_ref": record.days_to_calendar_ref,
        "message_id": message_id,
        "in_reply_to": in_reply_to,
    }


def today_start_utc(as_of: datetime | None = None) -> datetime:
    ref = as_of or now_utc()
    return ref.replace(hour=0, minute=0, second=0, microsecond=0)


def today_start_for_config(
    config: LeadGenConfig,
    as_of: datetime | None = None,
) -> datetime:
    from leadgen._time import day_start_for_tz

    return day_start_for_tz(config.outreach.timezone, as_of)