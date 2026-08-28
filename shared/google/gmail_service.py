"""GmailService — only operations matching granted capabilities.

V1 TestFlight does not request gmail_read/gmail_send by default. Send is
gated behind gmail_send, read behind gmail_read; nothing is faked when a
scope is absent.
"""

from __future__ import annotations

import asyncio
import base64
from email.mime.text import MIMEText
from typing import Any

from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from shared.google.capabilities import require_capability
from shared.google.connection_service import GoogleConnectionService
from shared.google.errors import GoogleFailureState, GoogleIntegrationError


class GmailService:
    def __init__(self, credentials: Credentials, *, granted_scopes: list[str]) -> None:
        self._creds = credentials
        self._scopes = granted_scopes

    @classmethod
    async def for_user(cls, user_id: str) -> "GmailService":
        row, creds = await GoogleConnectionService.load_credentials_for_user(user_id)
        return cls(creds, granted_scopes=list(row.get("granted_scopes") or []))

    def _service(self):
        return build("gmail", "v1", credentials=self._creds, cache_discovery=False)

    async def send_email(
        self,
        *,
        to: list[str],
        subject: str,
        body_text: str,
    ) -> dict[str, Any]:
        require_capability(self._scopes, "gmail_send")
        if not to:
            raise ValueError("to is required")
        try:
            return await asyncio.to_thread(
                self._send_sync, to, subject, body_text
            )
        except GoogleIntegrationError:
            raise
        except HttpError as exc:
            status = getattr(exc.resp, "status", None)
            if status in (401, 403):
                raise GoogleIntegrationError(
                    GoogleFailureState.authorization_revoked,
                    f"Gmail HTTP {status}",
                ) from exc
            raise GoogleIntegrationError(
                GoogleFailureState.provider_unavailable,
                f"Gmail HTTP {status}",
            ) from exc
        except Exception as exc:
            raise GoogleIntegrationError(
                GoogleFailureState.provider_unavailable,
                f"Gmail send failed: {type(exc).__name__}",
            ) from exc

    def _send_sync(self, to: list[str], subject: str, body_text: str) -> dict[str, Any]:
        msg = MIMEText(body_text or "", "plain", "utf-8")
        msg["to"] = ", ".join(to)
        msg["subject"] = subject or ""
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")
        svc = self._service()
        result = svc.users().messages().send(userId="me", body={"raw": raw}).execute()
        return {"id": result.get("id"), "thread_id": result.get("threadId")}

    # ---- read (requires gmail_read) --------------------------------------
    #
    # Bounds are deliberate: everything returned here reaches the model, so
    # message counts and text sizes are capped and truncated server-side.

    MAX_LIST_RESULTS = 10
    _HEADER_MAX = 256
    _SNIPPET_MAX = 200
    BODY_MAX_CHARS = 4000

    async def list_messages(
        self, *, query: str | None = None, max_results: int = 10
    ) -> list[dict[str, Any]]:
        """List/search recent messages (headers + snippet, never bodies)."""
        require_capability(self._scopes, "gmail_read")
        max_results = max(1, min(int(max_results or 10), self.MAX_LIST_RESULTS))
        try:
            return await asyncio.to_thread(self._list_sync, query, max_results)
        except GoogleIntegrationError:
            raise
        except HttpError as exc:
            raise _read_error(exc) from exc
        except Exception as exc:
            raise GoogleIntegrationError(
                GoogleFailureState.provider_unavailable,
                f"Gmail list failed: {type(exc).__name__}",
            ) from exc

    def _list_sync(self, query: str | None, max_results: int) -> list[dict[str, Any]]:
        svc = self._service()
        listing = (
            svc.users()
            .messages()
            .list(userId="me", q=query or None, maxResults=max_results)
            .execute()
        )
        out: list[dict[str, Any]] = []
        for ref in (listing.get("messages") or [])[:max_results]:
            msg = (
                svc.users()
                .messages()
                .get(
                    userId="me",
                    id=ref["id"],
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Date"],
                )
                .execute()
            )
            headers = _header_map(msg)
            out.append(
                {
                    "id": msg.get("id"),
                    "thread_id": msg.get("threadId"),
                    "from": _clip(headers.get("from"), self._HEADER_MAX),
                    "subject": _clip(headers.get("subject"), self._HEADER_MAX),
                    "date": _clip(headers.get("date"), self._HEADER_MAX),
                    "snippet": _clip(msg.get("snippet"), self._SNIPPET_MAX),
                }
            )
        return out

    async def get_message(self, message_id: str) -> dict[str, Any]:
        """One message with a plain-text body, truncated to BODY_MAX_CHARS."""
        require_capability(self._scopes, "gmail_read")
        if not (message_id or "").strip():
            raise ValueError("message_id is required")
        try:
            return await asyncio.to_thread(self._get_sync, message_id.strip())
        except GoogleIntegrationError:
            raise
        except HttpError as exc:
            raise _read_error(exc) from exc
        except Exception as exc:
            raise GoogleIntegrationError(
                GoogleFailureState.provider_unavailable,
                f"Gmail read failed: {type(exc).__name__}",
            ) from exc

    def _get_sync(self, message_id: str) -> dict[str, Any]:
        svc = self._service()
        msg = (
            svc.users()
            .messages()
            .get(userId="me", id=message_id, format="full")
            .execute()
        )
        headers = _header_map(msg)
        body, truncated = _extract_plain_body(
            msg.get("payload") or {}, max_chars=self.BODY_MAX_CHARS
        )
        return {
            "id": msg.get("id"),
            "thread_id": msg.get("threadId"),
            "from": _clip(headers.get("from"), self._HEADER_MAX),
            "to": _clip(headers.get("to"), self._HEADER_MAX),
            "subject": _clip(headers.get("subject"), self._HEADER_MAX),
            "date": _clip(headers.get("date"), self._HEADER_MAX),
            "body": body,
            "body_truncated": truncated,
        }


def _read_error(exc: HttpError) -> GoogleIntegrationError:
    status = getattr(exc.resp, "status", None)
    if status in (401, 403):
        return GoogleIntegrationError(
            GoogleFailureState.authorization_revoked, f"Gmail HTTP {status}"
        )
    return GoogleIntegrationError(
        GoogleFailureState.provider_unavailable, f"Gmail HTTP {status}"
    )


def _clip(value: Any, max_len: int) -> str:
    text = str(value or "").strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _header_map(msg: dict) -> dict[str, str]:
    headers = ((msg.get("payload") or {}).get("headers")) or []
    return {
        str(h.get("name", "")).lower(): str(h.get("value", ""))
        for h in headers
        if h.get("name")
    }


def _decode_part_data(data: str) -> str:
    padded = data + "=" * (-len(data) % 4)
    try:
        return base64.urlsafe_b64decode(padded).decode("utf-8", errors="replace")
    except Exception:
        return ""


def _strip_html(text: str) -> str:
    import re

    no_tags = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", text)
    no_tags = re.sub(r"(?s)<[^>]+>", " ", no_tags)
    import html as _html

    return re.sub(r"\s+", " ", _html.unescape(no_tags)).strip()


def _extract_plain_body(payload: dict, *, max_chars: int) -> tuple[str, bool]:
    """Best plain-text body from a Gmail payload tree, truncated.

    Prefers a text/plain leaf; falls back to tag-stripped text/html.
    Attachments and other mime types are never returned.
    """

    plain: list[str] = []
    html: list[str] = []

    def walk(node: dict) -> None:
        mime = str(node.get("mimeType") or "")
        data = ((node.get("body") or {}).get("data")) or ""
        if data and mime.startswith("text/plain"):
            plain.append(_decode_part_data(data))
        elif data and mime.startswith("text/html"):
            html.append(_decode_part_data(data))
        for part in node.get("parts") or []:
            if isinstance(part, dict):
                walk(part)

    walk(payload or {})
    text = "\n".join(p for p in plain if p).strip()
    if not text:
        text = _strip_html("\n".join(h for h in html if h))
    if len(text) > max_chars:
        return text[:max_chars].rstrip() + "…", True
    return text, False
