from __future__ import annotations

import sqlite3
from collections.abc import Sequence

import httpx

from nexus_channel_wechat.contact_lookup import (
    CONTACT_LOOKUP_PATH,
    ContactLookupServer,
    ContactMatch,
    exact_contact_matches,
)


class ContactDb:
    def __init__(self, rows: Sequence[tuple[str, str, str, str]]) -> None:
        self._rows = rows

    def _contact_conn(self) -> sqlite3.Connection:
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        connection.execute(
            "CREATE TABLE contact (username TEXT, nick_name TEXT, remark TEXT, alias TEXT)"
        )
        connection.executemany("INSERT INTO contact VALUES (?, ?, ?, ?)", self._rows)
        return connection


def test_exact_lookup_matches_wechat_account_id_without_fuzzy_hits() -> None:
    database = ContactDb(
        [
            ("wxid_mother", "妈妈", "", "mother-account"),
            ("wxid_other", "other mother", "", "unrelated"),
        ]
    )

    matches = exact_contact_matches(database, "mother-account")

    assert matches == (
        ContactMatch(
            chat_id="wxid_mother",
            display_name="妈妈",
            wechat_id="mother-account",
            kind="direct",
        ),
    )
    assert exact_contact_matches(database, "mother") == ()


def test_exact_lookup_returns_all_duplicate_nickname_candidates() -> None:
    database = ContactDb(
        [
            ("wxid_one", "妈妈", "", "mom-one"),
            ("wxid_two", "妈妈", "", "mom-two"),
        ]
    )

    matches = exact_contact_matches(database, "妈妈")

    assert {item.chat_id for item in matches} == {"wxid_one", "wxid_two"}


def test_contact_lookup_http_requires_bearer_and_returns_exact_candidates() -> None:
    database = ContactDb([("wxid_mother", "妈妈", "", "mother-account")])
    server = ContactLookupServer(
        lambda query: exact_contact_matches(database, query),
        token="t" * 32,
        tenant_id="t1",
        channel_instance_id="wx-1",
        port=0,
    )
    server.start()
    try:
        url = f"http://127.0.0.1:{server.port}{CONTACT_LOOKUP_PATH}"
        with httpx.Client(trust_env=False) as client:
            payload = {
                "tenant_id": "t1",
                "channel_instance_id": "wx-1",
                "query": "mother-account",
            }
            unauthorized = client.post(url, json=payload)
            authorized = client.post(
                url,
                json=payload,
                headers={"Authorization": f"Bearer {'t' * 32}"},
            )
            wrong_scope = client.post(
                url,
                json={**payload, "tenant_id": "another-tenant"},
                headers={"Authorization": f"Bearer {'t' * 32}"},
            )
    finally:
        server.close()

    assert unauthorized.status_code == 401
    assert authorized.status_code == 200
    assert authorized.json()["targets"][0]["chat_id"] == "wxid_mother"
    assert wrong_scope.status_code == 403
