"""Speakable HTTP error bodies — the non-auth half of the spoken_message contract.

Contract (docs/CLIENT_CONTRACT.md § Speakable errors): user-facing HTTP
failures carry, additively alongside the frozen developer-facing `detail`,
a stable `code` the client branches on, a one-sentence `spoken_message`
written to be read aloud, and a `field` (null for everything in this
module — none of these failures belong to a single input).

Auth credential errors have their own messages in shared/local_auth/service.py
(same wire shape, same rules). Only `code` is stable; spoken wording may be
tuned without notice.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import HTTPException

from shared.google.errors import GoogleFailureState

# code → spoken_message. One plain sentence each, no identifiers, no jargon.
SPOKEN_MESSAGES: dict[str, str] = {
    "service_unavailable": (
        "LifeSight is having trouble right now. Please try again in a moment."
    ),
    "upstream_unavailable": (
        "A service LifeSight depends on isn't responding right now. Please "
        "try again shortly."
    ),
    "integration_not_connected": (
        "Google isn't connected yet. Connect your Google account in Settings "
        "first."
    ),
    "insufficient_scope": (
        "This Google connection is missing a permission. Reconnect Google "
        "and grant the requested access."
    ),
    "rate_limited": "Too many attempts. Please wait a little while and try again.",
}


def spoken_error_body(
    detail: str, code: str, *, field: Optional[str] = None
) -> dict[str, Any]:
    """Enriched error body. `detail` passes through untouched — it is the
    frozen developer-facing string deployed clients already read."""
    return {
        "detail": detail,
        "code": code,
        "spoken_message": SPOKEN_MESSAGES[code],
        "field": field,
    }


class SpokenHTTPException(HTTPException):
    """HTTPException whose response body is the enriched speakable shape.

    Rendered by the app-level handler in main.py; status code and `detail`
    behave exactly like a plain HTTPException.
    """

    def __init__(self, status_code: int, detail: str, *, code: str) -> None:
        super().__init__(status_code=status_code, detail=detail)
        self.code = code


# GoogleFailureState → stable client code. Expired and revoked collapse to
# integration_not_connected on the wire: the user-facing remedy is identical
# (reconnect Google), and distinguishing them buys the client nothing.
_GOOGLE_STATE_CODES: dict[GoogleFailureState, str] = {
    GoogleFailureState.not_connected: "integration_not_connected",
    GoogleFailureState.insufficient_scope: "insufficient_scope",
    GoogleFailureState.authorization_expired: "integration_not_connected",
    GoogleFailureState.authorization_revoked: "integration_not_connected",
    GoogleFailureState.provider_unavailable: "upstream_unavailable",
}


def code_for_google_state(state: GoogleFailureState) -> str:
    return _GOOGLE_STATE_CODES[state]
