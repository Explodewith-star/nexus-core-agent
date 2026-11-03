"""Exercise the original cache methods using plain SQLite, never a live WeChat database."""

from __future__ import annotations

import glob
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any
from unittest.mock import Mock

from test_uia_send_safety import load_methods


def database(source: Path, workdir: Path) -> Any:
    connection = load_methods("db.py", "_SnapshotConnection", {"close", "__del__"}, sqlite3=sqlite3)
    cls = load_methods(
        "db.py",
        "WeChatDB",
        {
            "_build_lock_for",
            "_open",
            "_open_unlocked",
            "_check_merged",
            "_release_snapshot",
            "_remove_snapshot",
            "_invalidate_cache",
        },
        os=os,
        glob=glob,
        shutil=shutil,
        sqlite3=sqlite3,
        sys=sys,
        tempfile=tempfile,
        threading=threading,
        time=time,
        STAMP_VERSION=3,
        _SnapshotConnection=connection,
        _sqlite_text_factory=lambda raw: raw.decode("utf-8"),
        wxlog=Mock(),
    )
    db = cls()
    db._keys = {"contact.db": bytes(32)}
    db.workdir = str(workdir)
    db._build_locks = {}
    db._build_locks_guard = threading.Lock()
    db._db_path = lambda _: str(source)
    db._wal_path = lambda _: None
    db._decrypt_file = Mock(side_effect=lambda src, dst, _: shutil.copyfile(src, dst))
    return db


def update(source: Path, value: str) -> None:
    old_mtime = source.stat().st_mtime if source.exists() else time.time()
    with closing(sqlite3.connect(source)) as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS contacts (name TEXT)")
        conn.execute("DELETE FROM contacts")
        conn.execute("INSERT INTO contacts VALUES (?)", (value,))
        conn.commit()
    os.utime(source, (old_mtime + 1, old_mtime + 1))


def value(conn: sqlite3.Connection) -> str:
    return str(conn.execute("SELECT name FROM contacts").fetchone()[0])


def test_rebuild_does_not_replace_open_readers_and_reclaims_retired_files(tmp_path: Path) -> None:
    source = tmp_path / "contact.db"
    update(source, "old")
    db = database(source, tmp_path / "cache")
    first = db._open("contact.db")
    second = db._open("contact.db")
    old_path = Path(db._snapshot_paths[str(source)])
    assert db._decrypt_file.call_count == 1
    update(source, "new")
    with closing(db._open("contact.db")) as latest:
        assert value(latest) == "new"
        assert value(first) == value(second) == "old"
        assert Path(db._snapshot_paths[str(source)]) != old_path
    first.close()
    assert old_path.exists()
    second.close()
    second.close()
    assert not old_path.exists()
    assert not Path(str(old_path) + ".stamp").exists()
    assert len(list(Path(db._snapshot_dir.name).glob("*.db"))) == 1
    assert not db._snapshot_readers


def test_independent_readers_with_same_workdir_do_not_share_publish_paths(tmp_path: Path) -> None:
    source = tmp_path / "contact.db"
    update(source, "old")
    first_db = database(source, tmp_path / "cache")
    second_db = database(source, tmp_path / "cache")
    with closing(first_db._open("contact.db")) as held:
        update(source, "new")
        with closing(second_db._open("contact.db")) as latest:
            assert value(held) == "old" and value(latest) == "new"
            assert first_db._snapshot_paths[str(source)] != second_db._snapshot_paths[str(source)]


def test_parallel_queries_build_once_and_read_same_complete_snapshot(tmp_path: Path) -> None:
    source = tmp_path / "contact.db"
    update(source, "complete")
    db = database(source, tmp_path / "cache")

    def query(_: int) -> str:
        with closing(db._open("contact.db")) as conn:
            return value(conn)

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(query, range(24))) == ["complete"] * 24
    assert db._decrypt_file.call_count == 1
    assert not db._snapshot_readers


def test_invalidation_keeps_active_readers_and_forces_rebuild(tmp_path: Path) -> None:
    source = tmp_path / "contact.db"
    update(source, "old")
    db = database(source, tmp_path / "cache")
    with closing(db._open("contact.db")) as held:
        old_path = Path(db._snapshot_paths[str(source)])
        db._invalidate_cache()
        assert old_path.exists() and value(held) == "old"
        with closing(db._open("contact.db")) as latest:
            assert value(latest) == "old"
            assert db._decrypt_file.call_count == 2
    assert not old_path.exists()
