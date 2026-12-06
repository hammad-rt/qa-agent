"""Environment-outage text, shared by the Start health check and the login helper.

Core knows only generic outage phrases (auth backend unreachable, gateway errors, maintenance). Text that belongs
to one app goes in the pack: `error_markers: [...]` in pack.yaml. A marker means "the environment is down or its
auth backend is unreachable", never "the password is wrong", so callers must not ask for another password.
"""
from __future__ import annotations

DEFAULT_ERROR_MARKERS = (
    "can't contact ldap",
    "cannot contact ldap",
    "can not contact ldap",
    "unable to contact ldap",
    "ldap server is unavailable",
    "ldap server is down",
    "ldap server is unreachable",
    "authentication service is unavailable",
    "authentication server is unavailable",
    "authentication backend",
    "identity provider is unavailable",
    "bad gateway",
    "service unavailable",
    "gateway timeout",
    "database error",
    "database connection",
    "temporarily unavailable",
    "under maintenance",
    "connection refused",
)


def markers_for(pack=None) -> list[str]:
    """Core markers plus the pack's `error_markers`, lower-cased and de-duplicated."""
    out, seen = [], set()
    extra = list((getattr(pack, "config", None) or {}).get("error_markers") or [])
    for m in [*DEFAULT_ERROR_MARKERS, *extra]:
        key = str(m or "").strip().lower().replace("\u2019", "'")
        if key and key not in seen:
            seen.add(key)
            out.append(key)
    return out


def classify_env_text(text: str, pack=None) -> str | None:
    """The first environment-outage marker found in page text, or None."""
    body = (text or "").lower().replace("\u2019", "'")
    for m in markers_for(pack):
        if m in body:
            return m
    return None
