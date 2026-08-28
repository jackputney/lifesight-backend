# AGENTS.md — LIFESIGHT shared brain (v2)

Read by both coding agents on this project: Cursor here in `lifesight-backend`, and
Claude Code in `lifesight-ios`. This file is the source of truth for the contract
between the two repos — if something here doesn't work for how you want to build a
feature, that's a conversation to have before changing it, not a unilateral edit,
because changing it means changing both repos.

## What this project is
LIFESIGHT: life-management software for a visually impaired user. A voice-first iOS
app talks to exactly one backend, which routes by mode to Claude with a mode-specific
system prompt. **v2 chat modes (approved order):** **fitness**, **diet**, **author**,
**brainstorm**, **mail_calendar**. **health** is retired. **jarvis** source remains
isolated as legacy (not in `/modes`, not reused for Mail & Calendar). **settings**
is an iOS screen, not a chat mode.

## The API contract (v2)
Full detail lives in `.cursor/rules/10-api-contract.mdc` and
`docs/V2_BRAINSTORM_MAIL_CALENDAR_CONTRACT.md`. Summary:

- `POST /chat {transcript, mode, conversation_id, client_capabilities?}` →
  `{reply, mode, conversation_id, pending_action, visual_panel, research, client_actions}`
  - `visual_panel` and `research` are **optional / nullable** and separate.
    Older clients that ignore unknown fields keep working when either is null/absent.
  - `research` is for Brainstorm cited findings; see the brainstorm contract doc.
  - `client_actions` is always an array (default `[]`). Types today:
    `{type:"navigate", target}` with closed targets `home|fitness|diet|author|
    brainstorm|mail_calendar|settings` (never `jarvis`/`health`),
    `{type:"open_conversation", conversation_id}`, and
    `{type:"refresh_profile"}`. Not Confirm Gate. Spoken text stays in `reply`.
  - `client_capabilities` (optional) is the client's complete declaration of
    what it executes, as `family:name` tokens — e.g. `"action:navigate"`,
    `"action:open_conversation"`, `"action:refresh_profile"`. **Absent →
    server assumes `action:navigate` only** (the shipped iOS default).
    Unknown tokens are ignored. The backend never emits an action type the
    client hasn't declared, and a spoken command whose action the client
    can't execute gets a spoken explanation, not a false acknowledgement.
    `panel:*` tokens gate which `visual_panel` types /chat emits (absent →
    always null). Full rules: `docs/CLIENT_CONTRACT.md`.
- `POST /confirm {action_id, approved}` → `{result}`
- `GET /me` → `{user_id}`
- `POST /devices`, `GET /devices`, `DELETE /devices/{device_id}` — push-token registration
- `GET /modes` →
  `{modes: ["fitness", "diet", "author", "brainstorm", "mail_calendar"]}`
  — **exact order**, not alphabetically sorted. `jarvis` hidden; `health` retired.
- `GET /health` → `{status: "ok"}`
- `POST /voice/speech` `{text}` → streamed `audio/mpeg` (ElevenLabs server-side;
  requires Bearer JWT + `ELEVENLABS_API_KEY` / `ELEVENLABS_VOICE_ID`)
- Auth (self-hosted username/password — `routers/auth.py`,
  `shared/local_auth/`; Supabase Auth / Sign in with Apple / magic link were
  retired and their helpers deleted):
  - Credential is `username` (3–32 chars), NOT email; `email` is optional.
  - `POST /auth/register` `{username, password, email?, display_name?}` →
    `{access_token, refresh_token, expires_in, user}`
  - `POST /auth/login` `{username, password}` → same token shape
  - `POST /auth/refresh` `{refresh_token}` → same token shape. Refresh
    ROTATES: the old refresh token is invalidated on use
    (`store.rotate_session_refresh`).
  - `POST /auth/logout` (this session), `POST /auth/logout-all` (all sessions)
  - `GET /auth/me`, `PATCH /auth/me` (display_name / email), `GET /auth/protected`
  - Token lifetimes (`shared/local_auth/tokens.py`): access **15 min**,
    refresh **30 days**; `expires_in` is returned on every token response.
  - All other routes: `Authorization: Bearer <access token>` via
    `Depends(get_current_user_id)` (`shared/auth.py`). `AUTH_MODE=dev`
    (default) resolves to a fixed dev UUID; `AUTH_MODE=self` verifies the
    self-hosted JWT (required in staging/production).
  - Identity backing is `public.users`, not Supabase `auth.users` —
    migration `007_identity_rewire_public_users.sql`.
  - **Credential rules — validate these client-side before the network call**
    (source of truth: `shared/local_auth/service.py`; a blind user should
    not wait on a round trip to learn a username was too short):
    - Username: trimmed and lowercased by the server, then must match
      `^[a-z0-9_]{3,32}$` — 3–32 chars, lowercase letters / digits /
      underscore only. "Alice" is accepted and becomes "alice".
    - Password: **minimum 8 characters — that is the entire policy.** No
      required character classes, no maximum, no complexity rules.
      (Server-side: Argon2id hashing; transparently rehashed on login.)
    - Email (optional): trimmed/lowercased; must contain `@` and a dot in
      the domain part; unique across users (409 when taken).
    - Rate limiting: **login only** — 5 failed attempts per 15-minute
      sliding window, keyed by client IP + username, in-memory per server
      process (resets on restart, not shared across workers). Blocked →
      429; a successful login resets the counter. There is no account
      lockout, and no rate limit on `/auth/register` or `/auth/refresh`.
    - Length violations (username <3/>32, password <8) are rejected by
      request validation as **422** before these rules run; everything
      else surfaces as the enriched errors below.
  - **Speakable auth errors** (additive; `routers/auth.py`
    `_error_response`): enriched auth failures carry, alongside the frozen
    `detail` string, `code` (stable machine string to branch on),
    `spoken_message` (one plain sentence written to be read aloud), and
    `field` (`"username" | "password" | "email" | null` — attach the
    message to that input and move VoiceOver focus there). Codes today:
    `username_taken` 409 · `username_invalid_format` 400 ·
    `password_too_short` 400 · `email_taken` 409 · `email_invalid` 400 ·
    `invalid_credentials` 401 · `rate_limited` 429. Errors without a code
    (e.g. refresh failures) keep the plain `{"detail": ...}` body.
    **Security invariant: no-such-user and wrong-password return identical
    status, `detail`, `code`, and `spoken_message`** — one raise site,
    tested in `tests/test_auth_spoken_errors.py`. Never split them.
- Domain endpoints (see `routers/v2.py`):
  - Fitness: `POST /workouts/session/start`, `POST /workouts/voice-log`,
    `GET /workouts/session/{id}/state`
  - Diet: `POST /food/photo|barcode|voice` (drafts), `POST /food/entries` (Confirm Gate)
  - Author: `POST /manuscripts`, chapter/scene CRUD,
    `POST /author/brainstorm-session` (rename from `/author/brainstorm`)
  - Wearables: `POST /wearables/connect`, `POST /wearables/terra/webhook`
  - Mail & Calendar: Google-first under `mail_calendar` (later slices)

## Resolved product decisions (v2 — do not re-litigate mid-build)
1. Auth: self-hosted username/password (`/auth/register` + `/auth/login` +
   rotating `/auth/refresh`). Supersedes the earlier email/magic-link +
   Sign in with Apple decision — those were retired before launch.
2. Modes: ordered `fitness` / `diet` / `author` / `brainstorm` / `mail_calendar`;
   `health` retired; `jarvis` legacy-isolated.
3. Author: Postgres manuscripts/chapters/scenes — Google Docs abandoned on this branch.
4. Wearables aggregator: Terra API (default).
5. Contract: additive optional `visual_panel` and `research` on chat-shaped responses.
6. Confirm Gate: irreversible/destructive only (not every conversational turn).
7. Brainstorm research: Anthropic web search first via `ResearchProvider`;
   fact-check only after a real completed search.
8. Mail & Calendar: Google first; progressive OAuth (read then write); new code under
   `mail_calendar` only.

## The Confirm Gate — narrowed, still non-negotiable for its scope
The user cannot glance at a screen to catch a mistake. Irreversible/destructive
actions (save food entry, delete scene, send/delete/archive mail, mutate calendar,
invite/RSVP) must go through: draft → `pending_action` → spoken confirm →
`/confirm` with `approved: true` → only then execute.
`pending_action.description` is read aloud — write it as a spoken sentence.

Ordinary workout set logs, reversible scene edits, Brainstorm research, and
mail/calendar read-search-draft do **not** use the Confirm Gate.

## No real personal data in either repo
Both repos are public. Never commit real names, health numbers, doc IDs, emails, or
tokens — env vars and the database only.

## Mode routing
`main.py`'s `MODE_REGISTRY` maps a `mode` string to a system prompt from
`modes/<mode>/prompt.py`, layered on `shared/identity.py`. Tool sets are pre-built per
mode, never assigned dynamically from user input. Public catalog is
`PUBLIC_MODE_IDS` (ordered), not a sorted dump of the full registry.

## Where each agent's ownership starts and stops
- Cursor / this repo: everything under `lifesight-backend`; leave Jarvis modules
  untouched except to keep them out of `/modes`.
- Claude Code / `lifesight-ios`: the SwiftUI app, `LifesightAPI.swift`, Keychain-based
  session storage. The app talks to the backend only — never to Claude, Terra,
  Google, or Supabase Auth directly with embedded secrets. Voice aliases and
  icons stay native; `/modes` drives enabled order.

## Branching
v2 work is on `v2-rebuild`. `main` @ `f3d97158` preserves Author Google Docs WIP.
Do not rewrite `main` history.

## Implementation slices
Brainstorm + Mail & Calendar land in small ordered commits — see
`docs/V2_BRAINSTORM_MAIL_CALENDAR_CONTRACT.md` §6. Do not start search or OAuth
until the contract docs slice is reviewed.

## Zero placeholders
Every function is fully implemented, or the gap is explicitly documented (e.g. in a
repo's README "not yet here" list) — never a `// TODO` or `# rest of code here` that
looks finished but isn't.
