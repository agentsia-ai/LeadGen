"""
LeadGen Configuration Loader
Loads and validates client config from YAML + environment variables.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Self

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field, field_validator, model_validator

logger = logging.getLogger(__name__)

# .env is an OPTIONAL local-dev convenience, never required. In production
# secrets are injected as real environment variables (e.g. via Doppler), so we
# must not let a local .env clobber them: override=False means any value already
# present in os.environ wins. If no .env file exists this is a harmless no-op and
# keys are read straight from the process environment.
load_dotenv(override=False)


# ── Pydantic models for config validation ────────────────────────────────────

class IndustryRefinementsConfig(BaseModel):
    """Optional PDL keyword narrowing for coarse industry buckets.

    OR-match semantics: any keyword hit on any configured field satisfies the
    clause. Applied server-side via PDLConnector (see pdl.py).
    """

    fields: list[str] = Field(default_factory=lambda: ["job_company_name", "job_title"])
    keywords: list[str] = []


class ICPConfig(BaseModel):
    industries: list[str] = []
    company_size: dict[str, int] = {"min_employees": 1, "max_employees": 10000}
    annual_revenue: dict[str, int] = {}
    geography: dict[str, Any] = {"countries": ["US"], "states": [], "cities": []}
    pain_points: list[str] = []
    positive_signals: list[str] = []
    negative_signals: list[str] = []
    industry_refinements: IndustryRefinementsConfig | None = None


class ValuePropConfig(BaseModel):
    headline: str = ""
    one_liner: str = ""
    proof_points: list[str] = []


class OrgLimitsConfig(BaseModel):
    """Optional per-organization outreach throttle (disabled when enabled=false)."""

    enabled: bool = False
    # org_name: match lead company.name (dedup key). email_domain: last two labels
    # of the contact email domain (e.g. med.uvm.edu -> uvm.edu). Wrong for some
    # public suffixes (e.g. co.uk) — prefer org_name when that matters.
    org_key: str = "org_name"
    max_active_per_org: int = 3
    pause_on: list[str] = Field(default_factory=lambda: ["complaint", "opted_out"])
    pause_days: int = 90

    @field_validator("org_key")
    @classmethod
    def valid_org_key(cls, v: str) -> str:
        key = (v or "org_name").strip().lower()
        if key not in ("org_name", "email_domain"):
            raise ValueError("outreach.org_limits.org_key must be org_name or email_domain")
        return key


class OutreachConfig(BaseModel):
    tone: str = "friendly-professional"
    daily_email_limit: int = 30
    # IANA timezone for daily send cap (midnight boundary). Default UTC.
    timezone: str = "UTC"
    follow_up_days: list[int] = [3, 7, 14]
    # Total emails per outreach round (initial + follow-ups). Default 3 = initial + 2 follow-ups.
    touches_per_round: int = 3
    max_follow_ups: int = 3  # deprecated: use touches_per_round
    require_approval: bool = True
    # Cold outreach From/Reply-To identity: "operator" (human) or "agent" (persona).
    from_identity: str = "operator"
    # Subject casing applied after the model drafts: "sentence" or "lowercase".
    subject_casing: str = "sentence"
    # Deterministic opening line prepended to the body.
    # Placeholders: {first_name}, {last_name}, {full_name}. Empty disables.
    greeting_format: str = "{first_name},"
    # Per-segment greeting override; falls back to greeting_format.
    greeting_by_segment: dict[str, str] = Field(default_factory=dict)
    org_limits: OrgLimitsConfig = Field(default_factory=OrgLimitsConfig)
    # Plain visible URLs appended to the deterministic footer (not anchor text).
    booking_url: str = ""
    footer_links: list[str] = []
    signature: str = ""

    @model_validator(mode="after")
    def _apply_touch_limit_aliases(self) -> Self:
        """Map deprecated max_follow_ups to touches_per_round for existing configs."""
        fields_set = self.model_fields_set
        used_legacy = "max_follow_ups" in fields_set
        used_new = "touches_per_round" in fields_set
        if used_legacy and not used_new:
            object.__setattr__(self, "touches_per_round", self.max_follow_ups)
            logger.warning(
                "outreach.max_follow_ups is deprecated; use outreach.touches_per_round "
                "(total emails per round: initial plus follow-ups). "
                "Mapped max_follow_ups=%s to touches_per_round.",
                self.max_follow_ups,
            )
        elif used_legacy and used_new:
            logger.warning(
                "outreach.max_follow_ups is deprecated; touch limits use "
                "touches_per_round=%s (max_follow_ups=%s is ignored).",
                self.touches_per_round,
                self.max_follow_ups,
            )
        return self


class SourcesConfig(BaseModel):
    apollo: dict[str, Any] = {"enabled": False}
    hunter: dict[str, Any] = {"enabled": False}
    pdl: dict[str, Any] = {"enabled": False}
    web_crawl: dict[str, Any] = {"enabled": False}
    csv_import: dict[str, Any] = {"enabled": True, "watch_folder": "./imports"}


class ScoringConfig(BaseModel):
    industry_match: float = 0.30
    company_size_match: float = 0.20
    geography_match: float = 0.15
    pain_point_signals: float = 0.25
    contact_quality: float = 0.10
    threshold: float = Field(default=0.60, alias="scoring_threshold")

    @field_validator("industry_match", "company_size_match", "geography_match",
                     "pain_point_signals", "contact_quality")
    @classmethod
    def weight_in_range(cls, v: float) -> float:
        assert 0.0 <= v <= 1.0, "Scoring weight must be between 0 and 1"
        return v


DATABASE_BACKENDS = ("sqlite", "d1")


class DatabaseConfig(BaseModel):
    """Which lead store the engine talks to.

    ``sqlite`` (the default) is the local file store used by dev and the
    Claude Desktop stdio path. ``d1`` routes SQL over HTTP to the Cloudflare
    Worker's D1 outbound handler and is only meaningful inside the container —
    see :mod:`leadgen.crm.d1`. ``d1_url`` overrides the proxy endpoint; when
    empty the adapter falls back to ``$LEADGEN_D1_URL`` and then to
    ``http://db.internal/query``.
    """

    backend: str = "sqlite"
    sqlite_path: str = "./data/leadgen.db"
    d1_url: str = ""
    supabase_url: str = ""

    @field_validator("backend")
    @classmethod
    def known_backend(cls, v: str) -> str:
        backend = (v or "sqlite").strip().lower()
        if backend not in DATABASE_BACKENDS:
            raise ValueError(
                f"database.backend must be one of {DATABASE_BACKENDS}, got {v!r}"
            )
        return backend


class AIConfig(BaseModel):
    """Optional AI customization. Lets a deployment swap the default Claude
    model and/or override the engine's built-in system prompts by pointing at
    external text files — without subclassing.

    Subclassing the `LeadScorer` / `OutreachDrafter` classes is the other
    supported customization path; see CLAUDE.md → Customization Patterns.
    """
    model: str = "claude-sonnet-4-20250514"
    scorer_prompt_path: str | None = None
    drafter_prompt_path: str | None = None
    followup_prompt_path: str | None = None
    # raw_data keys (plus raw_data["import"]) exposed in the drafter prospect block.
    prompt_attribute_keys: list[str] = Field(default_factory=list)


class LeadGenConfig(BaseModel):
    client_name: str
    operator_name: str
    operator_title: str
    operator_email: str
    agent_name: str = ""
    agent_email: str = ""
    icp: ICPConfig = ICPConfig()
    value_prop: ValuePropConfig = ValuePropConfig()
    outreach: OutreachConfig = OutreachConfig()
    sources: SourcesConfig = SourcesConfig()
    scoring: ScoringConfig = ScoringConfig()
    database: DatabaseConfig = DatabaseConfig()
    ai: AIConfig = AIConfig()


# ── API Keys (from environment only — never in config files) ─────────────────

class APIKeys(BaseModel):
    anthropic: str = Field(default="", alias="ANTHROPIC_API_KEY")
    apollo: str = Field(default="", alias="APOLLO_API_KEY")
    hunter: str = Field(default="", alias="HUNTER_API_KEY")
    pdl: str = Field(default="", alias="PDL_API_KEY")
    clearbit: str = Field(default="", alias="CLEARBIT_API_KEY")
    sendgrid: str = Field(default="", alias="SENDGRID_API_KEY")
    smtp_host: str = Field(default="smtp.gmail.com", alias="SMTP_HOST")
    smtp_port: int = Field(default=587, alias="SMTP_PORT")
    smtp_username: str = Field(default="", alias="SMTP_USERNAME")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from_email: str = Field(default="", alias="SMTP_FROM_EMAIL")
    smtp_from_name: str = Field(default="", alias="SMTP_FROM_NAME")

    @classmethod
    def from_env(cls) -> "APIKeys":
        return cls(**{
            field.alias: os.getenv(field.alias, field.default)
            for field in cls.model_fields.values()
            if field.alias
        })


# ── Loader ────────────────────────────────────────────────────────────────────


def display_agent_name(config: LeadGenConfig) -> str:
    """Agent-facing label for logs, MCP, and pipeline reports.

    Productized deployments (e.g. agentsia-core) set config.agent_name.
    Standalone LeadGen installs fall back to the engine name.
    """
    name = (config.agent_name or "").strip()
    return name or "leadgen"


def outbound_from_email(config: LeadGenConfig, keys: APIKeys) -> str:
    """From/Reply-To/envelope address for outbound cold outreach.

    Identity is config-driven via outreach.from_identity (operator vs agent).
    SMTP_FROM_EMAIL is not used for the visible From header — operator/agent
    fields in config.yaml are authoritative so agent mailboxes used for SMTP
    auth do not leak into the From line.
    """
    identity = (config.outreach.from_identity or "operator").strip().lower()
    if identity == "agent":
        return (config.agent_email or config.operator_email).strip()
    return config.operator_email.strip()


def outbound_from_name(config: LeadGenConfig, keys: APIKeys) -> str:
    """Display name on the From header — config-driven operator or agent persona."""
    identity = (config.outreach.from_identity or "operator").strip().lower()
    if identity == "agent":
        agent = (config.agent_name or "").strip()
        client = (config.client_name or "").strip()
        if agent and client:
            return f"{agent} | {client}"
        return agent or config.operator_name.strip()
    return config.operator_name.strip()


def operator_from_email(config: LeadGenConfig, keys: APIKeys) -> str:
    """Alias for outbound_from_email — cold outreach uses config identity only."""
    return outbound_from_email(config, keys)


def operator_from_name(config: LeadGenConfig, keys: APIKeys) -> str:
    """Alias for outbound_from_name — cold outreach uses config identity only."""
    return outbound_from_name(config, keys)


def load_config(config_path: str | Path | None = None) -> LeadGenConfig:
    """Load and validate client config from YAML file."""
    path = Path(config_path or os.getenv("CONFIG_PATH", "config.yaml"))

    if not path.exists():
        raise FileNotFoundError(
            f"Config file not found: {path}\n"
            f"Copy config.example.yaml to {path} and fill in your details."
        )

    with open(path) as f:
        raw = yaml.safe_load(f)

    # Flatten scoring_threshold into scoring dict for Pydantic
    if "scoring_threshold" in raw:
        raw.setdefault("scoring", {})["scoring_threshold"] = raw.pop("scoring_threshold")

    config = LeadGenConfig(**raw)

    # Anchor a relative SQLite path to the *config file's* directory rather than
    # the process working directory. A bare "./data/leadgen.db" otherwise lands
    # under whatever cwd the engine happened to be launched from (Claude Desktop
    # with no cwd, a manual run from a parent repo, ...), which silently creates
    # a second DB and splits the data. Anchoring to the config dir keeps the DB
    # beside the config that selected it (agents/rex/config.yaml ->
    # agents/rex/data/leadgen.db) regardless of cwd. An already-absolute path
    # (e.g. one the agentsia-core launcher pre-resolved) is left untouched.
    sqlite_path = Path(config.database.sqlite_path)
    if not sqlite_path.is_absolute():
        config.database.sqlite_path = str((path.resolve().parent / sqlite_path).resolve())

    return config


def load_api_keys() -> APIKeys:
    """Load API keys from environment variables."""
    return APIKeys.from_env()
