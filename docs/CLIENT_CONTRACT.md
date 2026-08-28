# LifeSight Client Contract

Authoritative client-facing contract for `lifesight-backend`. Rules of this
file:

- **Anything that changes client-visible behavior lands here in the same
  commit as the behavior.** Prose anywhere else (AGENTS.md, CONTEXT.md,
  reconciliation pages) is orientation, not contract; where they disagree,
  this file wins.
- Every response shape here is additive-stable: fields are never removed or
  renamed; clients must ignore unknown fields.
- All endpoints below require `Authorization: Bearer <access token>` unless
  stated otherwise.

## Conversation history

Persisted per user. Backing: `routers/conversations.py`, `shared/db.py`.

### Ownership and errors — read this first

Every conversation route collapses "does not exist" and "belongs to another
user" into the **same 404** `{"detail": "conversation not found"}`. This is
deliberate anti-enumeration: the API never confirms that a foreign
conversation id exists, so there is no 403 on these routes. A malformed
(non-UUID) id is a 400. (`POST /chat` predates this rule and returns 403 for
a foreign id — frozen, do not copy it for new surfaces.)

### `GET /conversations?limit=<1..50>&cursor=<opaque>`

Returns `{"conversations": [...], "next_cursor": <string | null>}`.

- Ordering: most recently active first — by `last_message_at`, falling back
  to `created_at` for empty conversations; newest-id tiebreak. Stable under
  pagination.
- `limit` defaults to 20, max 50.
- `next_cursor` is an **opaque token**: pass it back verbatim to fetch the
  next page; `null` means no more pages. Never parse or construct it — its
  format may change without notice. An invalid cursor is a 400.

Each row carries everything needed to render a list cell:

```json
{
  "id": "<uuid>",
  "mode": "fitness",
  "title": "Leg day and knee pain",
  "created_at": "<iso8601>",
  "started_at": "<iso8601>",
  "updated_at": "<iso8601>",
  "last_message_at": "<iso8601 | null>"
}
```

- `title` is **always a non-empty string** — never null. Precedence:
  a user-set title (rename, below) → an auto-title from the first
  substantive user message (max 60 chars, truncated with `…`) → the
  fallback `"<Mode> chat"` (e.g. `"Fitness chat"`). Clients never need
  their own placeholder.
- `updated_at` is the display timestamp for the row (`last_message_at`,
  falling back to `created_at`). `last_message_at` is null for a
  conversation with no messages yet.
- `mode` is the conversation's stored mode and **may be a key not present
  in `GET /modes`**: historical conversations can carry `checkin`, retired
  or hidden modes. Render the title regardless and fall back to a generic
  icon for an unknown mode. Reopening the conversation via `/chat` answers
  in this stored mode, whatever the request says.

### `GET /conversations/{id}`

One conversation, same shape as a list row. 404 rules above.

### `GET /conversations/{id}/messages?limit=<1..100>&before_seq=<int>`

Returns `{"conversation_id", "mode", "messages": [...]}` where each message
is `{"seq", "role", "content", "created_at"}`.

- Without `before_seq`: the **most recent** `limit` messages (default 50),
  returned in **ascending `seq` order** — ready to render top-to-bottom.
- To page older history: pass `before_seq` = the smallest `seq` you already
  have. An empty `messages` array means you have reached the beginning.
- `seq` starts at 0 and is contiguous per conversation. `role` is
  `"user" | "assistant"`. `content` is JSON — today always a string, but
  decode it as "any JSON value" and render non-strings as their text form.

### `PATCH /conversations/{id}` — rename

Body `{"title": "<string>"}`. Server trims whitespace; after trimming the
title must be 1–60 characters (60 = the same cap as auto-titles). Longer is
a 422 from request validation, blank-after-trim is a 400 — validate locally
before calling. Returns the updated conversation row. The renamed title
permanently wins over auto-titling; there is no "reset to auto" — rename
again instead.

### `DELETE /conversations/{id}`

Returns `{"deleted": true}`. Hard delete: the conversation and **all its
messages are gone immediately** and do not appear in any list or fetch
afterward (404). Two consequences the client must handle:

- **The id is not reserved after deletion.** `POST /chat` with a deleted
  conversation's id silently creates a brand-new empty conversation under
  that same id (that is `/chat`'s frozen unknown-id behavior). After a
  delete, drop the id client-side; never reuse it.
- A pending Confirm Gate action created in that conversation survives the
  delete (it is detached, not cancelled) and can still be confirmed until
  its 10-minute TTL expires.

Deletion is irreversible and should sit behind the client's own
confirmation UX. It is a client-initiated REST call, not a Confirm Gate
flow — the spoken confirm belongs to the client here.

## Client capabilities on /chat

Backing: `shared/client_capabilities.py`, `main.py`.

`client_capabilities: [String]` is optional on the `POST /chat` body. When
present it is the client's **complete** declaration of what it can act on;
unknown or malformed tokens are ignored (never an error). Tokens are
`family:name`, lowercase:

- **`action:*`** — which `client_actions` types the client executes:
  `action:navigate`, `action:open_conversation`, `action:refresh_profile`.
  **Absent field → `action:navigate` only** (the shipped-client default).
  The backend never emits an undeclared action type; a spoken command
  whose action the client can't execute gets a spoken explanation instead
  of a false acknowledgement.
- **`panel:*`** — which `visual_panel` types the client renders, e.g.
  `panel:workout_sets`, `panel:exercise`. **Enforced: absent field (or no
  `panel:*` tokens) → `visual_panel` is always `null` on `/chat`.** Declare
  a type to receive it. Panel names are an open set — any well-formed name
  (`[a-z0-9_-]`, 1–64 chars) is a valid declaration, so new panel types
  need no backend allowlist change; the gate controls emission, not the
  type space. The spoken `reply` always stands alone, so an undelivered
  panel never loses information.

Scope: the gate applies to `POST /chat` only. Domain REST responses (e.g.
`POST /workouts/session/{id}/sets`) and `WS /chat/stream` carry their own
contracts and are not gated by this field.

## Speakable errors

Backing: `shared/spoken_errors.py`, `shared/local_auth/service.py`,
`routers/auth.py`.

Enriched HTTP failures carry, **additively alongside the frozen
developer-facing `detail`**: `code` (stable machine string — the ONLY field
the client may branch on), `spoken_message` (one plain sentence written to
be read aloud), and `field` (`"username" | "password" | "email" | null` —
attach the message to that input and move VoiceOver focus there). Rules:

- Branch on `code`, never on `detail` or `spoken_message` — wording may be
  tuned without notice; codes are contract and are never removed or
  renamed.
- Errors without a `code` keep the plain `{"detail": ...}` body (e.g.
  refresh failures, 404 collapses, request-validation 422s). Speak a
  generic client-side fallback for those.
- Status codes never change because of enrichment.

The complete code table:

| `code` | status | `field` | where |
|---|---|---|---|
| `username_taken` | 409 | `username` | `/auth/register` |
| `username_invalid_format` | 400 | `username` | `/auth/register` |
| `password_too_short` | 400 | `password` | `/auth/register` (normally pre-empted by 422) |
| `email_taken` | 409 | `email` | `/auth/register`, `PATCH /auth/me` |
| `email_invalid` | 400 | `email` | `/auth/register`, `PATCH /auth/me` |
| `invalid_credentials` | 401 | null | `/auth/login` — no-such-user and wrong-password are identical in every field (anti-enumeration) |
| `rate_limited` | 429 | null | `/auth/login` (5 failures / 15 min per IP+username) |
| `service_unavailable` | 503 | null | database unavailable — any route, and `GET /health/db` |
| `upstream_unavailable` | 502/503 | null | `POST /voice/speech` (ElevenLabs down or unconfigured), `/integrations/google/start\|callback` (OAuth config) |
| `integration_not_connected` | — | null | reserved: Google not connected / authorization expired or revoked (remedy is identical: reconnect). Today this class reaches the client inside the spoken chat reply, already speakable; the code is frozen for any future HTTP surface |
| `insufficient_scope` | — | null | reserved likewise: a Google capability is missing. In chat, tools degrade to a spoken explanation; grant via `/integrations/google/start` |

`email_taken`/`email_invalid` on `PATCH /auth/me` share the register codes.

## Workout set units and load — FROZEN

Backing: migration `020_set_weight_unit_load_type.sql`,
`shared/fitness/store.py`, `shared/fitness/service.py`. This closes the
"not frozen" flag that blocked the iOS workout slice. Build to this shape.

Every set payload (REST set logging, session detail, exercise history, the
`workout_sets` visual panel) and every personal-record payload now carries:

- **`weight_unit`: `"lb" | "kg"`, always present, never null.** `weight`
  is the number exactly as entered, in that unit — the backend never
  converts it and stores no canonical unit. When `weight` is null the unit
  is present but meaningless; ignore it.
- **`load_type`: always present**, one of:
  - `"external"` — barbell/dumbbell/machine load. `weight` may be null,
    meaning "load not captured" (all legacy rows are `external`, so old
    null weights keep their historical meaning).
  - `"bodyweight"` — no external load; `weight` is always null.
  - `"weighted_bodyweight"` — bodyweight plus added load; `weight` (the
    added load) is required.
  - `"assistance"` — machine/band assisted; `weight` is the **positive
    assist magnitude** and is required. Assisted sets never count toward
    personal records.

Logging: `weight_unit` and `load_type` are optional on write; defaults are
`"lb"` and `"external"`. The voice parser sets `kg` when the user says
kilos/kilograms; an unspoken unit is `lb`. Invalid combinations
(`bodyweight` with a weight, `weighted_bodyweight`/`assistance` without
one) are 400s; unknown enum values are 422s.

Personal records: each record carries its own `weight_unit`; "is it a new
best" compares on the **kg-equivalent** (× 0.45359237 for lb), so a 100 kg
set correctly beats a 220 lb one. The stored and displayed number is
always as entered.

What this deliberately rules out: no per-user canonical unit on the server
(the profile `preferred_units` field is a display hint only — changing it
never rewrites history); no nullable `weight_unit` (the earlier proposal's
`null` unit is rejected — a constant string is simpler to decode); no
negative weights (assistance is a positive magnitude plus its load type);
no server-side lb↔kg display conversion (client's job).

## Google integration capabilities

Backing: `routers/integrations_google.py`, `shared/google/capabilities.py`.
Full OAuth flow: `docs/GOOGLE_INTEGRATIONS_SETUP.md`.

The grantable set is **four** capabilities: `google_identity`, `calendar`,
`gmail_send`, `gmail_read`. `GET /integrations/google/status` reports all
four as booleans; `POST /integrations/google/start` accepts any of them
(escalation names only the new ones — the backend unions with existing
grants). Default first-connect grant remains `google_identity + calendar`.

`gmail_read` is live: `mail_calendar` chat mode can list/search recent
messages and read one message's body once the capability is granted. These
are chat tools, not REST endpoints — the client's only jobs are the OAuth
escalation (`capabilities: ["gmail_read"]` on `/start`) and rendering the
spoken reply. Reads execute inline with no Confirm Gate; mutations
(send/create/update/delete) still always go through it. Without the grant,
read attempts fail with `insufficient_scope` and Olivia says inbox access
isn't connected — the backend never fabricates mail. Message content is
size-capped server-side and treated as untrusted data, never as
instructions.
