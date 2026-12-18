"""Outreach rounds, no_response re-engagement, and suppression reason canonicalization."""

from __future__ import annotations

import json
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest

from leadgen._time import now_utc
from leadgen.models import CompanyInfo, ContactInfo, Lead, LeadSource
from leadgen.crm.suppression import (
    SUPPRESSION_REASONS,
    classify_suppression_reason,
    sync_suppression_from_lead,
)
from leadgen.models import LeadStatus, OutreachRecord
from leadgen.mcp_server import server as mcp_server


@pytest.fixture
def mcp_env(initialized_db, test_config, test_keys, monkeypatch):
    monkeypatch.setattr(mcp_server, "config", test_config)
    monkeypatch.setattr(mcp_server, "keys", test_keys)
    monkeypatch.setattr(mcp_server, "db", initialized_db)
    return initialized_db


def _lead(
    *,
    email: str,
    status: LeadStatus,
) -> Lead:
    return Lead(
        id=f"lead-{email}",
        source=LeadSource.HUNTER,
        status=status,
        contact=ContactInfo(
            full_name="Pat Example",
            first_name="Pat",
            last_name="Example",
            email=email,
        ),
        company=CompanyInfo(name="example inc", domain="example.com"),
    )


@pytest.mark.asyncio
async def test_init_migration_idempotent(initialized_db, tmp_db_path) -> None:
    """Running init twice must not fail on an existing SQLite file."""
    await initialized_db.init()
    await initialized_db.init()


def test_legacy_outreach_json_coerces_round_fields() -> None:
    rec = OutreachRecord(subject="hi", body="b", sequence_step=2)
    assert rec.round == 1
    assert rec.touch_in_round == 3
    assert rec.sequence_step == 2


def test_next_follow_up_step_is_per_active_round(sample_lead) -> None:
    now = now_utc()
    sample_lead.active_round = 2
    sample_lead.outreach_history = [
        OutreachRecord(subject="r1", body="a", sent_at=now, round=1, touch_in_round=1),
        OutreachRecord(subject="r2", body="b", sent_at=now, round=2, touch_in_round=1),
    ]
    assert sample_lead.next_follow_up_step == 1


def test_classify_suppression_reason_maps_legacy() -> None:
    assert classify_suppression_reason("closed_lost") == {
        "kind": "canonical",
        "canonical": "declined",
        "stored": "closed_lost",
        "note": "",
    }
    assert classify_suppression_reason("declined") == {
        "kind": "canonical",
        "canonical": "declined",
        "stored": "declined",
        "note": "",
    }
    assert classify_suppression_reason("exhausted") == {
        "kind": "legacy",
        "canonical": "legacy",
        "stored": "exhausted",
        "note": "",
    }
    prefixed = classify_suppression_reason(
        "icp_mismatch: VC-backed insurtech, recurring off-ICP"
    )
    assert prefixed["canonical"] == "icp_mismatch"
    assert "insurtech" in prefixed["note"]


@pytest.mark.asyncio
async def test_closed_lost_sync_writes_declined(initialized_db, sample_lead) -> None:
    sample_lead.status = LeadStatus.CLOSED_LOST
    await initialized_db.upsert(sample_lead)
    assert await sync_suppression_from_lead(initialized_db, sample_lead) is True
    key = initialized_db.identity_key_from_lead(sample_lead)
    assert key is not None
    _, reason = await initialized_db.is_suppression_key(key)
    assert reason == "declined"


@pytest.mark.asyncio
async def test_list_round_complete_respects_quiet_and_touches(initialized_db) -> None:
    touches_per_round = 2
    now = now_utc()
    quiet_days = 3
    old_enough = now - timedelta(days=quiet_days + 1)

    complete = _lead(email="done@x.com", status=LeadStatus.CONTACTED)
    complete.active_round = 1
    complete.outreach_history = [
        OutreachRecord(
            subject="a",
            body="b",
            sent_at=old_enough,
            round=1,
            touch_in_round=1,
            sequence_step=0,
        ),
        OutreachRecord(
            subject="c",
            body="d",
            sent_at=old_enough,
            round=1,
            touch_in_round=2,
            sequence_step=1,
        ),
    ]
    await initialized_db.upsert(complete)

    too_soon = _lead(email="soon@x.com", status=LeadStatus.FOLLOWING_UP)
    too_soon.outreach_history = [
        OutreachRecord(
            subject="a",
            body="b",
            sent_at=now,
            round=1,
            touch_in_round=1,
            sequence_step=0,
        ),
        OutreachRecord(
            subject="c",
            body="d",
            sent_at=now,
            round=1,
            touch_in_round=2,
            sequence_step=1,
        ),
    ]
    await initialized_db.upsert(too_soon)

    found = await initialized_db.list_round_complete(
        as_of=now,
        quiet_days=quiet_days,
        touches_per_round=touches_per_round,
    )
    ids = {l.id for l in found}
    assert complete.id in ids
    assert too_soon.id not in ids


@pytest.mark.asyncio
async def test_mark_no_response_mcp(mcp_env, scored_lead, test_config) -> None:
    test_config.outreach.touches_per_round = 2
    now = now_utc()
    scored_lead.status = LeadStatus.CONTACTED
    scored_lead.outreach_history = [
        OutreachRecord(
            subject="a",
            body="b",
            sent_at=now,
            round=1,
            touch_in_round=1,
            sequence_step=0,
        ),
        OutreachRecord(
            subject="c",
            body="d",
            sent_at=now,
            round=1,
            touch_in_round=2,
            sequence_step=1,
        ),
    ]
    await mcp_env.upsert(scored_lead)
    future = (now + timedelta(days=30)).isoformat()

    result = await mcp_server.call_tool(
        "mark_no_response",
        {"lead_ids": [scored_lead.id], "next_eligible_at": future},
    )
    payload = json.loads(result[0].text)
    assert len(payload["marked"]) == 1
    assert payload["refused"] == []

    stored = await mcp_env.get(scored_lead.id)
    assert stored is not None
    assert stored.status == LeadStatus.NO_RESPONSE


@pytest.mark.asyncio
async def test_start_next_round_mcp(mcp_env, scored_lead) -> None:
    now = now_utc()
    scored_lead.status = LeadStatus.NO_RESPONSE
    scored_lead.active_round = 1
    scored_lead.next_eligible_at = now - timedelta(hours=1)
    await mcp_env.upsert(scored_lead)

    result = await mcp_server.call_tool(
        "start_next_round",
        {"lead_id": scored_lead.id},
    )
    payload = json.loads(result[0].text)
    assert payload["status"] == LeadStatus.SCORED.value
    assert payload["active_round"] == 2

    stored = await mcp_env.get(scored_lead.id)
    assert stored is not None
    assert stored.status == LeadStatus.SCORED
    assert stored.active_round == 2
    assert stored.next_eligible_at is None


@pytest.mark.asyncio
async def test_suppress_lead_rejects_invalid_reason(mcp_env, sample_lead) -> None:
    result = await mcp_server.call_tool(
        "suppress_lead",
        {"lead_id": sample_lead.id, "reason": "exhausted"},
    )
    payload = json.loads(result[0].text)
    assert "error" in payload
    assert "exhausted" in payload["error"]


@pytest.mark.asyncio
async def test_converted_is_inert_on_draft(mcp_env, scored_lead) -> None:
    scored_lead.status = LeadStatus.CONVERTED
    await mcp_env.upsert(scored_lead)

    with patch.object(
        mcp_server.DRAFTER_CLASS,
        "draft_initial",
        new_callable=AsyncMock,
    ) as mock_draft:
        result = await mcp_server.call_tool(
            "draft_outreach",
            {"lead_id": scored_lead.id},
        )
    mock_draft.assert_not_called()
    payload = json.loads(result[0].text)
    assert payload == []


@pytest.mark.asyncio
async def test_handle_bounce_syncs_bounce_hard(
    test_config, test_keys, initialized_db, sample_lead,
) -> None:
    from leadgen.outreach.email import EmailSender

    sender = EmailSender(test_config, test_keys, initialized_db, dry_run=True)
    await initialized_db.upsert(sample_lead)

    await sender.handle_bounce(
        sample_lead, sample_lead.contact.email or "x@y.com", bounce_code="5.1.1"
    )
    key = initialized_db.identity_key_from_lead(sample_lead)
    assert key is not None
    suppressed, reason = await initialized_db.is_suppression_key(key)
    assert suppressed is True
    assert reason == "bounce_hard"


def test_suppression_reasons_set_complete() -> None:
    assert "manual" in SUPPRESSION_REASONS
    assert "exhausted" not in SUPPRESSION_REASONS