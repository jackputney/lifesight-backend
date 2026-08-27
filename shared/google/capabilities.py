"""Capability names → fixed Google OAuth scope allowlist.

Clients pass capability names to POST /integrations/google/start — never
arbitrary scope URLs.
"""

from __future__ import annotations

from typing import Iterable

# Closed set of GRANTABLE capability ids. Order is stable for status JSON.
# gmail_read is deliberately absent: no Gmail read tool is exposed in
# mail_calendar mode, and walking a user through an OAuth consent screen for
# a scope nothing reads is worse than not offering it.
CAPABILITY_IDS: tuple[str, ...] = (
    "google_identity",
    "calendar",
    "gmail_send",
)

# Kept for when a Gmail read tool is actually scoped: re-add "gmail_read" to
# CAPABILITY_IDS and CAPABILITY_SCOPES using this constant. Until then,
# /start rejects it and /status does not report it; require_capability still
# recognizes it (below) so the dormant GmailService read guard keeps failing
# with insufficient_scope rather than an unknown-capability error.
GMAIL_READ_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"

# TestFlight initial grant: identity + calendar (read/write events).
DEFAULT_START_CAPABILITIES: tuple[str, ...] = ("google_identity", "calendar")

CAPABILITY_SCOPES: dict[str, tuple[str, ...]] = {
    "google_identity": (
        "openid",
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
    ),
    # Events scope covers list + create + update + delete for primary calendar.
    "calendar": ("https://www.googleapis.com/auth/calendar.events",),
    "gmail_send": ("https://www.googleapis.com/auth/gmail.send",),
}

# Scopes that imply a capability is granted (any match → true). Superset of
# the grantable set: includes dormant gmail_read so require_capability can
# still gate code paths on it.
_CAPABILITY_REQUIRED_SCOPES: dict[str, frozenset[str]] = {
    "google_identity": frozenset(
        {
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
            "https://www.googleapis.com/auth/userinfo.profile",
        }
    ),
    "calendar": frozenset(
        {
            "https://www.googleapis.com/auth/calendar.events",
            "https://www.googleapis.com/auth/calendar",
        }
    ),
    "gmail_send": frozenset({"https://www.googleapis.com/auth/gmail.send"}),
    "gmail_read": frozenset(
        {
            GMAIL_READ_SCOPE,
            "https://www.googleapis.com/auth/gmail.modify",
        }
    ),
}


class UnknownCapabilityError(ValueError):
    pass


def normalize_capabilities(raw: Iterable[str] | None) -> list[str]:
    """Validate + dedupe capability names. Empty → default TestFlight set."""
    if raw is None:
        items = list(DEFAULT_START_CAPABILITIES)
    else:
        items = [str(x).strip() for x in raw if str(x).strip()]
        if not items:
            items = list(DEFAULT_START_CAPABILITIES)
    unknown = [c for c in items if c not in CAPABILITY_SCOPES]
    if unknown:
        detail = "Unknown capabilities: " + ", ".join(sorted(set(unknown)))
        if "gmail_read" in unknown:
            detail += (
                " (gmail_read is not grantable — no Gmail read tool exists yet)"
            )
        raise UnknownCapabilityError(detail)
    requested = set(items)
    requested.add("google_identity")  # always required for connection identity
    return [cap for cap in CAPABILITY_IDS if cap in requested]


def granted_capability_ids(granted_scopes: Iterable[str] | None) -> list[str]:
    """Capability ids currently true for stored granted scopes (stable order)."""
    flags = capabilities_from_scopes(granted_scopes)
    return [cap for cap in CAPABILITY_IDS if flags.get(cap)]


def resolve_start_capabilities(
    requested: Iterable[str] | None,
    *,
    connected: bool = False,
    granted_scopes: Iterable[str] | None = None,
) -> list[str]:
    """Capabilities to request on /start.

    Disconnected: default identity+calendar (or explicit allowlisted request).
    Connected: union of already-granted capabilities with the new request.
    Backend owns the union — clients need not resend prior capabilities.
    """
    if not connected:
        return normalize_capabilities(requested)

    existing = granted_capability_ids(granted_scopes)
    if requested is None:
        # Re-consent with no new caps → preserve what they already have.
        return normalize_capabilities(existing or None)

    requested_list = [str(x).strip() for x in requested if str(x).strip()]
    if not requested_list:
        return normalize_capabilities(existing or None)

    # Union existing + newly requested (normalize validates + dedupes + orders).
    return normalize_capabilities(existing + requested_list)


def scopes_for_capabilities(capabilities: Iterable[str] | None) -> list[str]:
    caps = normalize_capabilities(capabilities)
    scopes: list[str] = []
    seen: set[str] = set()
    for cap in caps:
        for scope in CAPABILITY_SCOPES[cap]:
            if scope not in seen:
                seen.add(scope)
                scopes.append(scope)
    return scopes


def _capability_granted(granted: set[str], capability: str) -> bool:
    required = _CAPABILITY_REQUIRED_SCOPES[capability]
    if capability == "google_identity":
        # Any identity-ish scope or openid is enough to show connected identity.
        return bool(granted & required) or "email" in granted or "profile" in granted
    return bool(granted & required)


def capabilities_from_scopes(granted_scopes: Iterable[str] | None) -> dict[str, bool]:
    """Status flags for the GRANTABLE capabilities only (stable order)."""
    granted = {s.strip() for s in (granted_scopes or []) if s and str(s).strip()}
    # Google sometimes returns scope without https scheme variants — compare exact.
    return {cap: _capability_granted(granted, cap) for cap in CAPABILITY_IDS}


def require_capability(granted_scopes: Iterable[str] | None, capability: str) -> None:
    """Gate an operation on a capability.

    Checks the KNOWN superset (_CAPABILITY_REQUIRED_SCOPES), not just the
    grantable set — dormant gmail_read still resolves to insufficient_scope
    here instead of an unknown-capability error.
    """
    from shared.google.errors import GoogleFailureState, GoogleIntegrationError

    if capability not in _CAPABILITY_REQUIRED_SCOPES:
        raise UnknownCapabilityError(capability)
    granted = {s.strip() for s in (granted_scopes or []) if s and str(s).strip()}
    if not _capability_granted(granted, capability):
        raise GoogleIntegrationError(
            GoogleFailureState.insufficient_scope,
            f"Missing capability: {capability}",
        )
