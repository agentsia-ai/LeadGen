"""Outbound subject line helpers — threading and follow-up Re: prefix."""

from __future__ import annotations

import re


def strip_re_prefixes(subject: str) -> str:
    """Remove leading ``Re:`` tokens (case-insensitive), never leaving a double Re:."""
    s = (subject or "").strip()
    while s:
        matched = re.match(r"^re:\s*(.*)$", s, flags=re.IGNORECASE)
        if not matched:
            break
        s = matched.group(1).strip()
    return s


def followup_subject_for_round(first_subject: str) -> str:
    """Subject for touches 2+ in a round: single ``Re:`` plus the round's first subject."""
    base = strip_re_prefixes(first_subject)
    if not base:
        return "Re: (no subject)"
    return f"Re: {base}"


def enforce_followup_subject(subject: str, first_subject: str) -> str:
    """Backstop at send time — same rules as draft-time follow-up subjects."""
    return followup_subject_for_round(first_subject)