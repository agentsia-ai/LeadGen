"""Touch log, outcome log, and outreach automation guards (A3)."""

from __future__ import annotations

import sqlite3
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import respx

from leadgen._time import now_utc
from leadgen.ai.drafter import OutreachDrafter
from leadgen.ai.prompt_util import prompt_version_hash
from leadgen.crm.d1 import DEFAULT_D1_URL, D1Database
from leadgen.crm.database import LeadDatabase
from leadgen.crm.outcomes import record_lead_outcome
from leadgen.crm.touch_log import body_sha256
from leadgen.mcp_server import server as mcp_server
from leadgen.models import (
    CompanyInfo,
    ContactInfo,
    Lead,
    LeadSource,
    LeadStatus,
    OutreachRecord,
)
from leadgen.outreach.email import EmailSender
from test_d1_adapter import FakeD1Backend


def _approve(record: OutreachRecord) -> OutreachRecord:
    record.approved_at = now_utc()
    return record


def _lead(**kwargs) -> Lead:
    return Lead(
        source=LeadSource.MANUAL,
        contact=ContactInfo(
            full_name="Pat Example",
            email="pat@example.com",
            email_verified=True,
        ),
        company=CompanyInfo(name="example inc", domain="example.com"),
        **kwargs,
    )


@pytest.fixture
def mcp_env(initialized_db, test_config, test_keys, monkeypatch):
    monkeypatch.setattr(mcp_server, "config", test_config)
    monkeypatch.setattr(mcp_server, "keys", test_keys)
    monkeypatch.setattr(mcp_server, "db", initialized_db)
    return initialized_db


@pytest.mark.asyncio
async def test_touch_tables_created_on_init_idempotent(tmp_db_path) -> None:
    db = LeadDatabase(tmp_db_path)
    await db.init()
    await db.init()

    conn = sqlite3.connect(tmp_db_path)
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    conn.close()
    assert "touches" in tables
    assert "outcomes" in tables


@pytest.mark.asyncio
@respx.mock
async def test_d1_touch_schema_idempotent_on_second_instance() -> None:
    backend = FakeD1Backend()
    respx.post(DEFAULT_D1_URL).mock(side_effect=backend.handle)

    db1 = D1Database()
    await db1.init()
    await db1.aclose()

    db2 = D1Database()
    await db2.init()
    tables = {
        row["name"]
        for row in backend.conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    await db2.aclose()
    backend.close()
    assert "touches" in tables
    assert "outcomes" in tables


@pytest.mark.asyncio
async def test_send_inserts_touch_not_dry_run(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    record = _approve(
        OutreachRecord(
            subject="Hi",
            body="Hello there",
            sequence_step=0,
            model="test-model",
            prompt_version="abc123",
        )
    )
    lead = _lead(outreach_history=[record])
    await initialized_db.upsert(lead)

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=False)
    sender.use_smtp = True

    with patch.object(sender, "_send", new_callable=AsyncMock, return_value=True):
        result = await sender.send_approved_record(lead, record)

    assert result.ok is True
    touch = await initialized_db.get_latest_touch(lead.id)
    assert touch is not None
    assert touch["touch_id"] == record.id
    assert touch["client"] == test_config.client_name
    assert touch["model"] == "test-model"
    assert touch["prompt_version"] == "abc123"
    assert touch["body_sha256"] == body_sha256(record.body)
    assert touch["touch_overall"] == 1
    assert touch["send_index_today"] == 1
    assert touch["message_id"] is not None
    assert touch["message_id"].startswith("<")


@pytest.mark.asyncio
async def test_dry_run_send_skips_touch_row(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    record = _approve(OutreachRecord(subject="Hi", body="b", sequence_step=0))
    lead = _lead(outreach_history=[record])
    await initialized_db.upsert(lead)

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    result = await sender.send_approved_record(lead, record)
    assert result.outcome == "would_send"
    assert await initialized_db.get_latest_touch(lead.id) is None
    stored = await initialized_db.get(lead.id)
    assert stored.outreach_history[0].sent_at is None


@pytest.mark.asyncio
async def test_send_refuses_when_reply_in_round(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    now = now_utc()
    record = _approve(
        OutreachRecord(subject="Hi", body="b", sequence_step=0, sent_at=now, replied_at=now)
    )
    pending = _approve(OutreachRecord(subject="Fu", body="b2", sequence_step=1))
    lead = _lead(
        status=LeadStatus.CONTACTED,
        outreach_history=[record, pending],
    )

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    result = await sender.send_approved_record(lead, pending)
    assert result.outcome == "blocked"


@pytest.mark.asyncio
async def test_send_refuses_before_next_eligible_at(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    future = now_utc() + timedelta(days=3)
    record = _approve(OutreachRecord(subject="Hi", body="b", sequence_step=0))
    lead = _lead(next_eligible_at=future, outreach_history=[record])

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    result = await sender.send_approved_record(lead, record)
    assert result.outcome == "blocked"


@pytest.mark.asyncio
async def test_record_outcome_reply_sets_responded_and_replied_at(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    sent = now_utc() - timedelta(days=1)
    record = OutreachRecord(
        id="touch-1",
        subject="Hi",
        body="b",
        sequence_step=0,
        sent_at=sent,
        approved_at=sent,
    )
    lead = _lead(status=LeadStatus.CONTACTED, outreach_history=[record])
    await initialized_db.upsert(lead)
    await initialized_db.insert_touch({
        "touch_id": record.id,
        "lead_id": lead.id,
        "client": "TestCo",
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
        "body_sha256": body_sha256("b"),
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
        "message_id": None,
        "in_reply_to": None,
    })

    occurred = now_utc()
    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    result = await record_lead_outcome(
        initialized_db,
        lead,
        kind="reply_positive",
        occurred_at=occurred,
        sender=sender,
    )
    assert "error" not in result
    assert result["status"] == "responded"
    refreshed = await initialized_db.get(lead.id)
    assert refreshed.status == LeadStatus.RESPONDED
    assert refreshed.outreach_history[0].replied_at == occurred


@pytest.mark.asyncio
async def test_bounce_soft_does_not_suppress(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    lead = _lead(status=LeadStatus.CONTACTED)
    await initialized_db.upsert(lead)
    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    await record_lead_outcome(
        initialized_db,
        lead,
        kind="bounce_soft",
        occurred_at=now_utc(),
        evidence="4.2.1",
        sender=sender,
    )
    refreshed = await initialized_db.get(lead.id)
    assert refreshed.status == LeadStatus.CONTACTED
    suppressed, _ = await initialized_db.check_lead_suppressed(refreshed)
    assert suppressed is False


@pytest.mark.asyncio
async def test_bounce_hard_uses_handle_bounce(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    lead = _lead(status=LeadStatus.CONTACTED)
    await initialized_db.upsert(lead)
    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    await record_lead_outcome(
        initialized_db,
        lead,
        kind="bounce_hard",
        occurred_at=now_utc(),
        evidence="5.1.1",
        sender=sender,
    )
    refreshed = await initialized_db.get(lead.id)
    assert refreshed.status == LeadStatus.BOUNCED
    suppressed, reason = await initialized_db.check_lead_suppressed(refreshed)
    assert suppressed is True
    assert reason == "bounce_hard"


@pytest.mark.asyncio
async def test_complaint_and_reply_declined_suppress_explicitly(
    test_config, test_keys, initialized_db: LeadDatabase
) -> None:
    lead = _lead(status=LeadStatus.CONTACTED)
    await initialized_db.upsert(lead)
    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)

    await record_lead_outcome(
        initialized_db,
        lead,
        kind="complaint",
        occurred_at=now_utc(),
        sender=sender,
    )
    blocked, reason = await initialized_db.check_lead_suppressed(lead)
    assert blocked is True
    assert reason == "complaint"

    lead2 = Lead(
        id="lead-2",
        source=LeadSource.MANUAL,
        status=LeadStatus.CONTACTED,
        contact=ContactInfo(
            full_name="Other Person",
            email="other@example.com",
            email_verified=True,
        ),
        company=CompanyInfo(name="other inc", domain="other.com"),
    )
    await initialized_db.upsert(lead2)
    await record_lead_outcome(
        initialized_db,
        lead2,
        kind="reply_declined",
        occurred_at=now_utc(),
        sender=sender,
    )
    refreshed = await initialized_db.get("lead-2")
    assert refreshed.status == LeadStatus.RESPONDED
    blocked2, reason2 = await initialized_db.check_lead_suppressed(refreshed)
    assert blocked2 is True
    assert reason2 == "declined"


@pytest.mark.asyncio
async def test_drafter_sets_model_and_prompt_version(test_config, test_keys) -> None:
    drafter = OutreachDrafter(test_config, test_keys)
    assert drafter._initial_prompt
    expected_hash = prompt_version_hash(drafter._initial_prompt)

    lead = Lead(
        source=LeadSource.MANUAL,
        contact=ContactInfo(
            full_name="Pat Example",
            title="CEO",
            email="pat@example.com",
            email_verified=True,
        ),
        company=CompanyInfo(
            name="example inc",
            display_name="Example Inc",
            domain="example.com",
            industry="SaaS",
            employee_count=50,
            city="Austin",
            state="TX",
        ),
    )

    block = MagicMock()
    block.text = '{"subject": "Quick idea", "body": "Short note."}'
    mock_response = MagicMock()
    mock_response.content = [block]
    drafter.client.messages.create = AsyncMock(return_value=mock_response)

    record = await drafter.draft_initial(lead)

    assert record.model == test_config.ai.model
    assert record.prompt_version == expected_hash


@pytest.mark.asyncio
async def test_mcp_draft_followup_blocked_after_reply(mcp_env, test_config, test_keys):
    sent = now_utc()
    lead = _lead(
        status=LeadStatus.CONTACTED,
        outreach_history=[
            OutreachRecord(
                subject="Hi",
                body="b",
                sent_at=sent,
                approved_at=sent,
                replied_at=sent,
                sequence_step=0,
            )
        ],
    )
    await mcp_env.upsert(lead)

    out = await mcp_server.call_tool(
        "draft_followup",
        {"lead_id": lead.id},
    )
    import json
    payload = json.loads(out[0].text)
    assert payload.get("error")
    assert payload["reasons"]


def test_outreach_automation_blockers_includes_reply_and_ooo(sample_lead) -> None:
    future = now_utc() + timedelta(days=1)
    sample_lead.next_eligible_at = future
    sample_lead.outreach_history = [
        OutreachRecord(
            subject="x",
            body="b",
            sent_at=now_utc(),
            replied_at=now_utc(),
            round=1,
        )
    ]
    blockers = sample_lead.outreach_automation_blockers()
    assert len(blockers) == 2