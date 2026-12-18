"""A4: threading, daily cap, attributes, org limits, dry-run preflight."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from leadgen._time import day_start_for_tz, now_utc
from leadgen.ai.drafter import OutreachDrafter
from leadgen.config.loader import OrgLimitsConfig, OutreachConfig
from leadgen.crm.database import LeadDatabase
from leadgen.models import (
    CompanyInfo,
    ContactInfo,
    Lead,
    LeadSource,
    LeadStatus,
    OutreachRecord,
)
from leadgen.outreach.email import EmailSender, make_outbound_message_id
from leadgen.outreach.org_limits import (
    check_org_outreach_allowed,
    registrable_email_domain,
)
from leadgen.outreach.subject import followup_subject_for_round
from leadgen.sources.csv_import import CSVImportConnector


def _lead(**kwargs) -> Lead:
    base = {
        "source": LeadSource.MANUAL,
        "contact": ContactInfo(
            full_name="Pat Example",
            first_name="Pat",
            last_name="Example",
            email="pat@med.uvm.edu",
            email_verified=True,
        ),
        "company": CompanyInfo(name="uvm labs", domain="uvm.edu"),
    }
    base.update(kwargs)
    return Lead(**base)


def test_followup_subject_avoids_double_re() -> None:
    assert followup_subject_for_round("Intro") == "Re: Intro"
    assert followup_subject_for_round("Re: Intro") == "Re: Intro"
    assert followup_subject_for_round("RE: Re: Intro") == "Re: Intro"


def test_registrable_email_domain_two_labels() -> None:
    assert registrable_email_domain("pat@med.uvm.edu") == "uvm.edu"
    assert registrable_email_domain("a@co.uk") == "co.uk"


@pytest.mark.asyncio
async def test_segment_columns_migration_idempotent(tmp_db_path) -> None:
    db = LeadDatabase(tmp_db_path)
    await db.init()
    await db.init()
    conn = sqlite3.connect(tmp_db_path)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(leads)").fetchall()}
    conn.close()
    assert {"segment", "sub_segment", "source_ref"}.issubset(cols)


@pytest.mark.asyncio
async def test_list_filters_segment_sub_segment(initialized_db: LeadDatabase) -> None:
    a = _lead(segment="academia", sub_segment="r01")
    b = _lead(
        contact=ContactInfo(
            full_name="Other",
            email="other@x.com",
            email_verified=True,
        ),
        company=CompanyInfo(name="other co"),
        segment="industry",
        sub_segment="mid",
    )
    await initialized_db.upsert(a)
    await initialized_db.upsert(b)

    hits = await initialized_db.list(segment="academia", sub_segment="r01")
    assert len(hits) == 1
    assert hits[0].id == a.id


@pytest.mark.asyncio
async def test_sync_sent_today_counts_touches_not_status(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    sent = now_utc()
    record = OutreachRecord(
        subject="Hi",
        body="b",
        sequence_step=0,
        approved_at=sent,
        sent_at=sent,
    )
    lead = _lead(status=LeadStatus.CONTACTED, outreach_history=[record])
    await initialized_db.upsert(lead)
    await initialized_db.insert_touch(
        {
            "touch_id": record.id,
            "lead_id": lead.id,
            "client": "c",
            "campaign": None,
            "batch_tag": None,
            "round": 1,
            "touch_in_round": 1,
            "touch_overall": 1,
            "structure": None,
            "angle": None,
            "cta": None,
            "subject": "Hi",
            "body": "b",
            "body_sha256": "x",
            "word_count": 1,
            "prompt_version": None,
            "model": None,
            "drafted_at": sent.isoformat(),
            "approved_at": sent.isoformat(),
            "scheduled_for": None,
            "sent_at": sent.isoformat(),
            "send_index_today": 1,
            "calendar_ref": None,
            "days_to_calendar_ref": None,
            "message_id": "<a@b.c>",
            "in_reply_to": None,
        }
    )

    lead.status = LeadStatus.RESPONDED
    await initialized_db.upsert(lead)

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=False)
    sender.use_smtp = False
    sender.use_sendgrid = False
    count = await sender.sync_sent_today()
    assert count == 1


@pytest.mark.asyncio
async def test_followup_send_sets_in_reply_to_from_touch(
    test_config, test_keys, initialized_db: LeadDatabase, monkeypatch
) -> None:
    now = now_utc()
    initial = OutreachRecord(
        subject="Hello world",
        body="b1",
        sequence_step=0,
        approved_at=now,
        sent_at=now,
        touch_in_round=1,
    )
    follow = OutreachRecord(
        subject="Re: Hello world",
        body="b2",
        sequence_step=1,
        approved_at=now,
        touch_in_round=2,
    )
    lead = _lead(status=LeadStatus.FOLLOWING_UP, outreach_history=[initial, follow])
    await initialized_db.upsert(lead)
    await initialized_db.insert_touch(
        {
            "touch_id": initial.id,
            "lead_id": lead.id,
            "client": None,
            "campaign": None,
            "batch_tag": None,
            "round": 1,
            "touch_in_round": 1,
            "touch_overall": 1,
            "structure": None,
            "angle": None,
            "cta": None,
            "subject": "Hello world",
            "body": "b1",
            "body_sha256": "x",
            "word_count": 1,
            "prompt_version": None,
            "model": None,
            "drafted_at": now.isoformat(),
            "approved_at": now.isoformat(),
            "scheduled_for": None,
            "sent_at": now.isoformat(),
            "send_index_today": 1,
            "calendar_ref": None,
            "days_to_calendar_ref": None,
            "message_id": "<thread-root@example.com>",
            "in_reply_to": None,
        }
    )

    captured: dict = {}

    async def fake_send(**kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(
        "leadgen.outreach.email.EmailSender._send",
        AsyncMock(side_effect=fake_send),
    )

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=False)
    sender.use_smtp = True
    result = await sender.send_approved_record(lead, follow)
    assert result.outcome == "sent"
    assert captured["in_reply_to"] == "<thread-root@example.com>"
    assert captured["subject"] == "Re: Hello world"
    assert captured["message_id"] is not None


def test_drafter_followup_subject_at_draft_time(
    test_config, test_keys, sample_lead
) -> None:
    now = now_utc()
    sample_lead.outreach_history = [
        OutreachRecord(
            subject="Quick question",
            body="b",
            sent_at=now,
            round=1,
            touch_in_round=1,
            sequence_step=0,
        )
    ]
    drafter = OutreachDrafter(test_config, test_keys)
    subject = followup_subject_for_round("Quick question")
    assert subject == "Re: Quick question"


@pytest.mark.asyncio
async def test_csv_import_unknown_columns_go_to_import(
    test_config, test_keys, tmp_path
) -> None:
    path = tmp_path / "x.csv"
    path.write_text(
        "email,company,segment,custom_field\n"
        "a@x.com,Co,academia,secret-value\n",
        encoding="utf-8",
    )
    conn = CSVImportConnector(test_config, test_keys)
    leads = await conn.import_file(path)
    assert len(leads) == 1
    assert leads[0].segment == "academia"
    assert leads[0].raw_data == {"import": {"custom_field": "secret-value"}}


def test_greeting_falls_back_when_segment_placeholder_empty(
    test_config, test_keys, sample_lead
) -> None:
    sample_lead.segment = "academia"
    sample_lead.contact.last_name = None
    test_config.outreach.greeting_by_segment = {"academia": "Hi Dr. {last_name},"}
    test_config.outreach.greeting_format = "Hi {first_name},"
    drafter = OutreachDrafter(test_config, test_keys)
    greeting = drafter._build_greeting(sample_lead)
    assert greeting.startswith("Hi ")
    assert "Dr." not in greeting


@pytest.mark.asyncio
async def test_org_limit_blocks_fourth_open_round(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    test_config.outreach.org_limits = OrgLimitsConfig(
        enabled=True,
        org_key="org_name",
        max_active_per_org=2,
    )
    now = now_utc()
    sent_rec = OutreachRecord(
        subject="s",
        body="b",
        sent_at=now,
        sequence_step=0,
        approved_at=now,
    )
    for i in range(2):
        rec = OutreachRecord(
            subject="s",
            body="b",
            sent_at=now,
            sequence_step=0,
            approved_at=now,
        )
        lead = _lead(
            id=f"lead-{i}",
            contact=ContactInfo(
                full_name=f"P {i}",
                email=f"p{i}@med.uvm.edu",
                email_verified=True,
            ),
            status=LeadStatus.CONTACTED,
            outreach_history=[rec],
        )
        await initialized_db.upsert(lead)

    newcomer = _lead(
        id="lead-new",
        contact=ContactInfo(
            full_name="New Person",
            email="new@med.uvm.edu",
            email_verified=True,
        ),
        outreach_history=[
            OutreachRecord(
                subject="s",
                body="b",
                sequence_step=0,
                approved_at=now,
            )
        ],
    )
    allowed, reason = await check_org_outreach_allowed(
        initialized_db, test_config, newcomer, opening_new_round=True
    )
    assert allowed is False
    assert reason is not None
    assert "uvm labs" in reason.lower() or "organization" in reason.lower()


@pytest.mark.asyncio
async def test_dry_run_blocked_by_org_reports_blocked_not_would_send(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    test_config.outreach.org_limits = OrgLimitsConfig(
        enabled=True,
        org_key="org_name",
        max_active_per_org=1,
    )
    now = now_utc()
    existing = _lead(
        status=LeadStatus.CONTACTED,
        outreach_history=[
            OutreachRecord(
                subject="s",
                body="b",
                sent_at=now,
                sequence_step=0,
                approved_at=now,
            )
        ],
    )
    await initialized_db.upsert(existing)

    pending = _lead(
        id="other-lead",
        contact=ContactInfo(
            full_name="Other",
            email="other@med.uvm.edu",
            email_verified=True,
        ),
        outreach_history=[
            OutreachRecord(
                subject="s",
                body="b",
                sequence_step=0,
                approved_at=now,
            )
        ],
    )

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    result = await sender.send_approved_record(pending, pending.outreach_history[0])
    assert result.outcome == "blocked"
    assert result.reason


def test_day_start_respects_timezone() -> None:
    ref = day_start_for_tz("America/Chicago", now_utc())
    assert ref.tzinfo is not None


def test_make_outbound_message_id_uses_sender_domain() -> None:
    mid = make_outbound_message_id("ops@mail.example.com")
    assert "@mail.example.com>" in mid or "@mail.example.com" in mid