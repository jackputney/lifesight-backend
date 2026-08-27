"""Client capability negotiation for /chat.

The client declares which response features it can act on via an optional
`client_capabilities: [String]` on the /chat request body. The backend must
never drive a feature the connected client silently discards — for a blind
user, a spoken acknowledgement followed by nothing happening is worse than
the feature not existing.

Token grammar: `<family>:<name>`, lowercase.

  Family `action` — client_actions types the client will execute:
    "action:navigate", "action:open_conversation", "action:refresh_profile"
  Family `panel` — reserved for visual_panel types ("panel:workout_sets",
    "panel:exercise"). Parsed and carried today; visual_panel emission is
    not yet gated on it (panels are already contractually ignorable), but
    the same declaration will gate them when a client starts declaring.

Rules, frozen with iOS:
  - Field ABSENT → the legacy default: actions = {"navigate"} only. That is
    exactly the shipped iOS reality, so old clients get correct behavior
    with no coordination or version negotiation.
  - Field PRESENT → it is the complete declaration. An empty list means
    "I execute no client_actions at all". The default no longer applies.
  - Unknown or malformed tokens are IGNORED, never an error — a newer
    client speaking to an older backend must keep working.
  - Never a config flag: capability is per-request, so two client versions
    can coexist against one deployment.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Optional

# Closed set of action types the backend can emit today. Extend this when a
# new ClientAction type lands in shared/client_actions.py.
KNOWN_ACTION_TYPES: frozenset[str] = frozenset(
    {"navigate", "open_conversation", "refresh_profile"}
)

# What a client that predates client_capabilities actually executes.
DEFAULT_ACTION_TYPES: frozenset[str] = frozenset({"navigate"})

# Panel types currently emitted — recognized so a declaring client's panel
# tokens round-trip, even though emission is not gated on them yet.
KNOWN_PANEL_TYPES: frozenset[str] = frozenset({"workout_sets", "exercise"})

_ACTION_PREFIX = "action:"
_PANEL_PREFIX = "panel:"


@dataclass(frozen=True)
class ClientCapabilities:
    """Parsed declaration. `declared` distinguishes "absent" from "empty"."""

    declared: bool
    action_types: frozenset[str]
    panel_types: frozenset[str]

    def supports_action(self, action_type: str) -> bool:
        return action_type in self.action_types

    def filter_actions(self, actions: Iterable) -> list:
        """Drop any emitted action the client has not declared support for.

        Defensive last line — intent shortcuts should already check
        supports_action() so the *reply* matches what will happen.
        """
        return [
            action
            for action in actions
            if getattr(action, "type", None) in self.action_types
        ]


LEGACY_CLIENT = ClientCapabilities(
    declared=False,
    action_types=DEFAULT_ACTION_TYPES,
    panel_types=frozenset(),
)


def parse_client_capabilities(raw: Optional[list[str]]) -> ClientCapabilities:
    """Parse the wire field. None (absent) → LEGACY_CLIENT default."""
    if raw is None:
        return LEGACY_CLIENT
    actions: set[str] = set()
    panels: set[str] = set()
    for token in raw:
        cleaned = str(token).strip().lower()
        if cleaned.startswith(_ACTION_PREFIX):
            name = cleaned[len(_ACTION_PREFIX):]
            if name in KNOWN_ACTION_TYPES:
                actions.add(name)
        elif cleaned.startswith(_PANEL_PREFIX):
            name = cleaned[len(_PANEL_PREFIX):]
            if name in KNOWN_PANEL_TYPES:
                panels.add(name)
        # Anything else: unknown family or unknown name — ignored by design.
    return ClientCapabilities(
        declared=True,
        action_types=frozenset(actions),
        panel_types=frozenset(panels),
    )


def unsupported_open_conversation_reply() -> str:
    return (
        "Reopening a past conversation isn't available in this version of "
        "the app yet."
    )


def unsupported_navigate_reply() -> str:
    return "Switching screens isn't available in this version of the app."
