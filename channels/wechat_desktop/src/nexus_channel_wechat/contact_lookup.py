"""Loopback-only exact contact lookup for access-management commands."""

from __future__ import annotations

import hmac
import json
import logging
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

LOGGER = logging.getLogger("nexus.channel.wechat.contact_lookup")
CONTACT_LOOKUP_PATH = "/internal/access/resolve-target"
CONTACT_LOOKUP_HOST = "127.0.0.1"
MAX_QUERY_LENGTH = 128
MAX_REQUEST_BYTES = 2048
MAX_MATCHES = 6

_EXACT_CONTACT_QUERY = """
SELECT DISTINCT username, nick_name, remark, alias
FROM contact
WHERE trim(username) = ? COLLATE NOCASE
   OR trim(nick_name) = ? COLLATE NOCASE
   OR trim(remark) = ? COLLATE NOCASE
   OR trim(alias) = ? COLLATE NOCASE
LIMIT ?
"""


class ContactLookupUnavailableError(RuntimeError):
    """The local WeChat contact database could not be read."""


@dataclass(frozen=True, slots=True)
class ContactMatch:
    chat_id: str
    display_name: str
    wechat_id: str | None
    kind: str


def exact_contact_matches(db: Any, query: str) -> tuple[ContactMatch, ...]:
    """Use the vendor's decrypted DB connection for bounded exact matches only.

    The vendor nickname helper returns only its first match, while its search API
    uses substring matching. This query preserves ambiguity without enumerating
    or fuzzy-searching the contact list.
    """
    value = query.strip()
    if not value or len(value) > MAX_QUERY_LENGTH or any(ord(char) < 32 for char in value):
        raise ValueError("contact lookup query must be 1–128 printable characters")

    open_contact = getattr(db, "_contact_conn", None)
    if not callable(open_contact):
        raise ContactLookupUnavailableError("vendor does not expose a contact database connection")
    connection = open_contact()
    if connection is None:
        raise ContactLookupUnavailableError("local contact database is unavailable")

    try:
        rows = connection.execute(_EXACT_CONTACT_QUERY, (value, value, value, value, MAX_MATCHES))
        matches: dict[str, ContactMatch] = {}
        for row in rows.fetchall():
            chat_id = str(row["username"] or "").strip()
            if not chat_id:
                continue
            display_name = str(row["remark"] or row["nick_name"] or row["alias"] or chat_id).strip()
            wechat_id = str(row["alias"] or "").strip() or None
            kind = "group" if chat_id.endswith("@chatroom") else "direct"
            matches.setdefault(
                chat_id,
                ContactMatch(
                    chat_id=chat_id,
                    display_name=display_name,
                    wechat_id=wechat_id,
                    kind=kind,
                ),
            )
    except sqlite3.Error as exc:
        raise ContactLookupUnavailableError("local contact database query failed") from exc
    finally:
        connection.close()

    return tuple(
        sorted(matches.values(), key=lambda item: (item.display_name.casefold(), item.chat_id))
    )


class _LoopbackServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class ContactLookupServer:
    """Serve exact, user-supplied contact lookups to the local platform only."""

    def __init__(
        self,
        lookup: Callable[[str], Sequence[ContactMatch]],
        *,
        token: str,
        tenant_id: str,
        channel_instance_id: str,
        port: int = 8001,
    ) -> None:
        if len(token) < 32:
            raise ValueError("internal API token must contain at least 32 characters")
        self._lookup = lookup
        self._token = token
        self._tenant_id = tenant_id
        self._channel_instance_id = channel_instance_id
        self._port = port
        self._server: _LoopbackServer | None = None
        self._thread: Thread | None = None

    @property
    def port(self) -> int:
        if self._server is None:
            return self._port
        return int(self._server.server_address[1])

    def start(self) -> None:
        if self._server is not None:
            return
        self._server = _LoopbackServer((CONTACT_LOOKUP_HOST, self._port), self._handler_type())
        self._thread = Thread(
            target=self._server.serve_forever,
            name="contact-lookup",
            daemon=True,
        )
        self._thread.start()
        LOGGER.info("contact_lookup.started host=%s port=%s", CONTACT_LOOKUP_HOST, self.port)

    def close(self) -> None:
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=5)
        self._server = None
        self._thread = None
        LOGGER.info("contact_lookup.stopped")

    def _handler_type(self) -> type[BaseHTTPRequestHandler]:
        lookup = self._lookup
        expected_authorization = f"Bearer {self._token}"
        tenant_id = self._tenant_id
        channel_instance_id = self._channel_instance_id

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                if self.path != CONTACT_LOOKUP_PATH:
                    self._write_json(404, {"error": "not_found"})
                    return
                if not hmac.compare_digest(
                    self.headers.get("Authorization", ""), expected_authorization
                ):
                    self._write_json(401, {"error": "unauthorized"})
                    return

                try:
                    request_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    self._write_json(400, {"error": "invalid_content_length"})
                    return
                if request_length <= 0 or request_length > MAX_REQUEST_BYTES:
                    self._write_json(413, {"error": "request_too_large"})
                    return
                try:
                    payload = json.loads(self.rfile.read(request_length).decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._write_json(400, {"error": "invalid_json"})
                    return
                if not isinstance(payload, dict):
                    self._write_json(400, {"error": "invalid_payload"})
                    return
                if (
                    payload.get("tenant_id") != tenant_id
                    or payload.get("channel_instance_id") != channel_instance_id
                ):
                    self._write_json(403, {"error": "scope_mismatch"})
                    return
                query = payload.get("query")
                if (
                    not isinstance(query, str)
                    or not query.strip()
                    or len(query.strip()) > MAX_QUERY_LENGTH
                    or any(ord(char) < 32 for char in query)
                ):
                    self._write_json(400, {"error": "invalid_query"})
                    return
                try:
                    matches = lookup(query)
                except ContactLookupUnavailableError as exc:
                    LOGGER.warning("contact_lookup.query_failed error=%s", type(exc).__name__)
                    self._write_json(503, {"error": "contact_lookup_unavailable"})
                    return

                self._write_json(
                    200,
                    {
                        "targets": [
                            {
                                "chat_id": match.chat_id,
                                "display_name": match.display_name,
                                "wechat_id": match.wechat_id,
                                "kind": match.kind,
                            }
                            for match in matches[:MAX_MATCHES]
                        ]
                    },
                )

            def _write_json(self, status: int, payload: dict[str, object]) -> None:
                body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, _format: str, *_args: object) -> None:
                return

        return Handler


__all__ = [
    "CONTACT_LOOKUP_PATH",
    "ContactLookupServer",
    "ContactLookupUnavailableError",
    "ContactMatch",
    "exact_contact_matches",
]
