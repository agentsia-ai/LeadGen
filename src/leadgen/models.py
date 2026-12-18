"""
LeadGen Core Data Models
Central Lead model used across sources, enrichment, CRM, and outreach.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Optional
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from leadgen._time import now_utc
from leadgen.text import normalize_company_display_name


class LeadStatus(str, Enum):
    NEW = "new"
    ENRICHED = "enriched"
    SCORED = "scored"
    QUEUED = "queued"           # approved for outreach
    CONTACTED = "contacted"     # initial message sent
    FOLLOWING_UP = "following_up"
    RESPONDED = "responded"
    MEETING_BOOKED = "meeting_booked"
    CLOSED_WON = "closed_won"
    CLOSED_LOST = "closed_lost"
    UNSUBSCRIBED = "unsubscribed"
    BOUNCED = "bounced"
    DEFERRED = "deferred"       # parked for later revisit — inert, not suppressed
    NO_RESPONSE = "no_response"  # round exhausted; eligible for re-engagement later
    CONVERTED = "converted"     # signed up — terminal, suppressed, inert


# Statuses excluded from score/draft/send automation.
INERT_STATUSES = frozenset({
    LeadStatus.DEFERRED,
    LeadStatus.NO_RESPONSE,
    LeadStatus.CONVERTED,
})

_ROUND_COMPLETE_STATUSES = frozenset({
    LeadStatus.CONTACTED,
    LeadStatus.FOLLOWING_UP,
})


class LeadSource(str, Enum):
    APOLLO = "apollo"
    HUNTER = "hunter"
    PDL = "pdl"
    WEB_CRAWL = "web_crawl"
    CSV_IMPORT = "csv_import"
    MANUAL = "manual"
    REFERRAL = "referral"


class ContactInfo(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    full_name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    email_verified: bool = False
    email_verification_source: Optional[str] = None
    linkedin_url: Optional[str] = None
    phone: Optional[str] = None


def split_company_names(
    raw: str | None,
    *,
    display: str | None = None,
) -> tuple[str, str | None]:
    """Return ``(match_key, display_name)`` from a source company string.

    ``match_key`` is always lowercased for dedup/identity matching.
    ``display_name`` is set when the source carries meaningful casing or an
    explicit display string is provided (e.g. PDL Company Enrichment).
    """
    raw = (raw or "Unknown").strip()
    match_key = raw.lower()
    disp = (display or raw).strip()
    if display:
        return match_key, normalize_company_display_name(disp)
    if disp != match_key:
        return match_key, normalize_company_display_name(disp)
    return match_key, None


class CompanyInfo(BaseModel):
    # Lowercase match key for dedup — see split_company_names().
    name: str
    # Source-cased company name for display (CORFAC International, LuckyTruck).
    display_name: Optional[str] = None
    domain: Optional[str] = None
    website: Optional[str] = None
    industry: Optional[str] = None
    employee_count: Optional[int] = None
    # True when the source did not provide a usable headcount (PDL often nulls
    # this for solopreneurs). Distinct from a confirmed in-band employee_count.
    employee_count_unknown: bool = False
    annual_revenue: Optional[int] = None
    founded_year: Optional[int] = None
    description: Optional[str] = None
    city: Optional[str] = None
    state: Optional[str] = None
    country: str = "US"
    linkedin_url: Optional[str] = None
    technologies: list[str] = []


class ScoringBreakdown(BaseModel):
    industry_match: float = 0.0
    company_size_match: float = 0.0
    geography_match: float = 0.0
    pain_point_signals: float = 0.0
    contact_quality: float = 0.0
    total: float = 0.0
    reasoning: str = ""
    scored_at: Optional[datetime] = None


class OutreachRecord(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    type: str = "email"          # email | linkedin | phone
    subject: Optional[str] = None
    body: str = ""
    drafted_at: datetime = Field(default_factory=now_utc)
    approved_at: Optional[datetime] = None
    sent_at: Optional[datetime] = None
    opened_at: Optional[datetime] = None
    replied_at: Optional[datetime] = None
    round: int = 1
    touch_in_round: int = 1
    sequence_step: int = 0       # 0 = initial, 1+ = follow-ups (= touch_in_round - 1)
    # Optional touch metadata — set by drafter or downstream subclasses (A3).
    structure: Optional[str] = None
    angle: Optional[str] = None
    cta: Optional[str] = None
    campaign: Optional[str] = None
    batch_tag: Optional[str] = None
    calendar_ref: Optional[str] = None
    days_to_calendar_ref: Optional[int] = None
    scheduled_for: Optional[datetime] = None
    prompt_version: Optional[str] = None
    model: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_outreach_fields(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        if "round" not in data:
            data = {**data, "round": 1}
        if "touch_in_round" not in data:
            step = int(data.get("sequence_step", 0))
            data = {**data, "touch_in_round": step + 1}
        return data

    # Belt-and-suspenders for the outreach_history JSON roundtrip: records
    # written pre-migration store naive ISO strings in the outreach_json
    # column, and Pydantic's default parser would faithfully reconstruct them
    # as naive. That would then explode at runtime on any aware-vs-naive
    # comparison (e.g. EmailSender.sync_sent_today vs today_start). This
    # validator coerces every datetime field to aware UTC on construction,
    # so legacy rows read through `OutreachRecord(**dict)` come out aware.
    @field_validator(
        "drafted_at",
        "approved_at",
        "sent_at",
        "opened_at",
        "replied_at",
        "scheduled_for",
        mode="after",
    )
    @classmethod
    def _coerce_aware_utc(cls, v: datetime | None) -> datetime | None:
        if v is None:
            return None
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)


class Lead(BaseModel):
    id: str = Field(default_factory=lambda: str(uuid4()))
    source: LeadSource
    status: LeadStatus = LeadStatus.NEW
    contact: ContactInfo
    company: CompanyInfo
    score: Optional[ScoringBreakdown] = None
    outreach_history: list[OutreachRecord] = []
    notes: str = ""
    tags: list[str] = []
    # True when a lead was returned by a source whose vertical filter was
    # explicitly relaxed (e.g. PDL industry filter dropped via opt-in). Such
    # leads are NOT verified on-vertical and must not be treated as exact-ICP.
    industry_relaxed: bool = False
    raw_data: dict = {}          # original API response, preserved for debugging
    segment: Optional[str] = None
    sub_segment: Optional[str] = None
    source_ref: Optional[str] = None
    created_at: datetime = Field(default_factory=now_utc)
    updated_at: datetime = Field(default_factory=now_utc)
    next_eligible_at: datetime | None = None
    active_round: int = 1

    @property
    def display_name(self) -> str:
        if self.contact.full_name:
            return self.contact.full_name
        parts = [self.contact.first_name, self.contact.last_name]
        return " ".join(p for p in parts if p) or "Unknown"

    @property
    def is_contactable(self) -> bool:
        return bool(self.contact.email and self.contact.email_verified)

    @property
    def current_round(self) -> int:
        if not self.outreach_history:
            return 1
        return max(r.round for r in self.outreach_history)

    @property
    def next_follow_up_step(self) -> int:
        """Count of sent touches in the active outreach round."""
        return len([
            r for r in self.outreach_history
            if r.sent_at is not None and r.round == self.active_round
        ])

    def touches_sent_in_round(self, round_num: int | None = None) -> int:
        rnd = self.active_round if round_num is None else round_num
        return len([
            r for r in self.outreach_history
            if r.sent_at is not None and r.round == rnd
        ])

    def has_reply_in_round(self, round_num: int | None = None) -> bool:
        rnd = self.active_round if round_num is None else round_num
        return any(
            r.replied_at is not None and r.round == rnd
            for r in self.outreach_history
        )

    def last_sent_at_in_round(self, round_num: int | None = None) -> datetime | None:
        rnd = self.active_round if round_num is None else round_num
        sent_ats = [
            r.sent_at for r in self.outreach_history
            if r.sent_at is not None and r.round == rnd
        ]
        return max(sent_ats) if sent_ats else None

    def outreach_automation_blockers(
        self,
        *,
        as_of: datetime | None = None,
    ) -> list[str]:
        """Reasons draft or send automation must not run (reply-in-round, OOO pause)."""
        ref = as_of if as_of is not None else now_utc()
        reasons: list[str] = []
        if self.has_reply_in_round():
            reasons.append(
                f"reply recorded in round {self.active_round} — no further outreach"
            )
        if self.next_eligible_at is not None and self.next_eligible_at > ref:
            reasons.append(
                f"paused until {self.next_eligible_at.isoformat()} "
                "(next_eligible_at not reached)"
            )
        return reasons

    def round_complete_blockers(
        self,
        *,
        touches_per_round: int,
        as_of: datetime,
        quiet_days: int = 0,
        check_quiet: bool = True,
    ) -> list[str]:
        """Human-readable reasons the lead is not round-complete (empty if it is)."""
        reasons: list[str] = []
        if self.status not in _ROUND_COMPLETE_STATUSES:
            reasons.append(f"status is {self.status.value} (need contacted or following_up)")
        sent = self.touches_sent_in_round()
        if sent < touches_per_round:
            reasons.append(
                f"only {sent}/{touches_per_round} touches sent in round {self.active_round}"
            )
        if self.has_reply_in_round():
            reasons.append(f"reply recorded in round {self.active_round}")
        if check_quiet:
            last = self.last_sent_at_in_round()
            if last is None:
                reasons.append("no sent touches in active round")
            else:
                elapsed = as_of - last
                if elapsed < timedelta(days=quiet_days):
                    reasons.append(
                        f"last touch {elapsed.days}d ago (need {quiet_days}d quiet)"
                    )
        return reasons

    def is_round_complete(
        self,
        *,
        touches_per_round: int,
        as_of: datetime,
        quiet_days: int = 0,
        check_quiet: bool = True,
    ) -> bool:
        return not self.round_complete_blockers(
            touches_per_round=touches_per_round,
            as_of=as_of,
            quiet_days=quiet_days,
            check_quiet=check_quiet,
        )

    def touch(self) -> None:
        self.updated_at = now_utc()

    def supersede_unapproved_drafts_at_step(
        self, sequence_step: int, *, round_num: int | None = None,
    ) -> int:
        """Remove unapproved, unsent drafts at a sequence step before re-drafting.

        Approved and sent records are never touched. Scoped to *round_num*
        (defaults to ``active_round``). Returns how many drafts were removed.
        """
        rnd = self.active_round if round_num is None else round_num
        kept: list[OutreachRecord] = []
        removed = 0
        for record in self.outreach_history:
            if (
                record.round == rnd
                and record.sequence_step == sequence_step
                and record.approved_at is None
                and record.sent_at is None
            ):
                removed += 1
                continue
            kept.append(record)
        self.outreach_history = kept
        return removed