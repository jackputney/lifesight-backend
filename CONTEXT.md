# LifeSight — Architecture & Decisions (v2)

**Naming (settled):** the product is **LifeSight**; the AI agent/voice persona is
**Olivia**. Chat mode keys (v2, approved order): `fitness`, `diet`, `author`,
`brainstorm`, `mail_calendar`. `health` is retired. `jarvis` remains in the repo
as isolated legacy code (not in `/modes`, not reused for Mail & Calendar).
`settings` is an iOS screen, not a chat mode.

Voice-first assistant for a near-blind primary user. Accessibility (VoiceOver,
spoken confirmation) remains a dominating constraint — Confirm Gate still
exists, but its scope is narrowed (see below).

## Confirmed decisions (v2 — authoritative)

**Auth — self-hosted username/password (supersedes the Supabase decision).**
The backend owns identity: `public.users(id)` (UUID) is the FK for every
table (migration `007_identity_rewire_public_users.sql`, landed in
`3356968`). The credential is a **username** (3–32 chars, lowercase/digits/
underscore) with an Argon2id-hashed password; email is optional metadata.
Supabase Auth, Sign in with Apple, and magic link were retired — their
routes were never registered here and the leftover helpers are deleted.
Routes (`routers/auth.py`): `/auth/register`, `/auth/login`,
`/auth/refresh` (rotating refresh — old token invalidated on use),
`/auth/logout`, `/auth/logout-all`, `GET`+`PATCH /auth/me`,
`GET /auth/protected`. Access tokens live 15 minutes, refresh tokens
30 days; `expires_in` is on every token response
(`shared/local_auth/tokens.py`). Endpoints get identity **only** via
`Depends(get_current_user_id)`. `AUTH_MODE=dev` (default) resolves to a
fixed dev UUID; `AUTH_MODE=self` verifies the self-hosted JWT and is
mandatory in staging/production.

**Modes — fitness / diet / author / brainstorm / mail_calendar.** `health` is
superseded by `fitness` + `diet`. User-facing Jarvis is replaced by
`mail_calendar` (Google-first, new packages only). `jarvis` source stays
untouched and isolated. Brainstorm is voice-first discussion + optional cited
web research (`research` on `/chat`, Anthropic web search first via
`ResearchProvider`). Full wire rules:
`docs/V2_BRAINSTORM_MAIL_CALENDAR_CONTRACT.md`.

**Author — Postgres-native.** Manuscripts → chapters → scenes live in
Postgres. Google Docs is **not** the source of truth on `v2-rebuild`. The
Docs/OAuth implementation remains recoverable on `main` @ `f3d97158`.

**Confirm Gate — irreversible/destructive only.** Shared `pending_actions`
table remains. It guards food entry saves, destructive manuscript actions
(e.g. delete scene), Mail & Calendar send/delete/archive/event
mutate/invite/RSVP, and similar. Ordinary workout set logs, reversible scene
edits, Brainstorm research, and mail/calendar read-draft do **not** create
pending actions.

**Wearables — Terra API (default).** Aggregator for Apple Watch, Oura, etc.
via one integration. Spike may be reconsidered before building alternatives;
flag before switching.

**API contract — additive `visual_panel` and `research`.** `/chat` (and some
domain endpoints) may return `visual_panel: {type, data} | null` and
`research: {…} | null`. They are separate fields. Older consumers remain valid
when either is absent/null.

**Sync — LWW by default for log-style rows.** `food_entries`, `set_logs`,
`health_metrics` are independent rows. Author content is structured Postgres
CRUD (not Docs merge). Legacy `writing_*` tables from the Docs era remain in
schema history; new code must not write to them.

## Build status (v2-rebuild branch)
- [x] Migration `003_v2_rebuild.sql` (fitness, diet, author, wearables).
- [x] Self-hosted auth routes `/auth/register|login|refresh|logout|logout-all|me`
      (Supabase proxy routes retired).
- [x] Fitness `/workouts/*`, Diet `/food/*`, Author manuscripts + brainstorm,
      Wearables Terra connect + webhook.
- [x] `MODE_REGISTRY` → fitness / diet / author (+ legacy jarvis hidden from `/modes`).
- [x] `visual_panel` on `ChatResponse`.
- [x] Contract docs for Brainstorm + Mail & Calendar (slice 0) — runtime five-mode
      registration and research/OAuth **not** landed yet.
- [ ] Slice 1: ordered five-mode `/modes` + empty prompts + Author
      `/author/brainstorm-session` rename + `research: null` on model.
- [ ] Slice 3+: Brainstorm `ResearchProvider` / Anthropic web search.
- [ ] Slice 5+: Mail & Calendar Google OAuth + read/write tools.
- [ ] Live `AUTH_MODE=self` verification against a staging deployment.
- [ ] End-to-end Terra + real wearable device supervised test.

## Branching
All v2 work lives on `v2-rebuild`. Do not force-push or rewrite `main`.
`main` @ `f3d97158` preserves the Author Google Docs WIP.
