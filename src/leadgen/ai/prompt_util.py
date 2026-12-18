"""Shared helpers for AI prompt versioning."""

from __future__ import annotations

import hashlib


def prompt_version_hash(prompt_text: str) -> str:
    """Short stable hash of the system prompt text in use at draft time."""
    digest = hashlib.sha256(prompt_text.encode("utf-8")).hexdigest()
    return digest[:12]