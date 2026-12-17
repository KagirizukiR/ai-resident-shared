"""shared.storage: SQLite接続・スキーマ移行・バックアップの共通基盤。

stateを持たないleaf。core/edge/integrationのいずれもimportしない。
各モジュールは自分のテーブルだけを所有し、移行定義も自分で持つ。
ここは移行の実行手順と、ファイル単位のバックアップ/復元だけを提供する。
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
from collections.abc import Sequence
from pathlib import Path

# 移行は (version, [SQL, ...]) の列。versionは1から単調増加させる。
Migration = tuple[int, Sequence[str]]


def connect(db_path: str) -> sqlite3.Connection:
    """WALと外部キー制約を有効にした接続を返す。"""
    if db_path != ":memory:":
        Path(db_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    # 削除した行の内容を空きページへ残さない（削除請求・保持期間切れ対策）。
    conn.execute("PRAGMA secure_delete=ON")
    return conn


def schema_version(conn: sqlite3.Connection, namespace: str = "default") -> int:
    """モジュール単位の適用済みversionを返す。

    Edgeの記憶・同意・outboxのように、複数モジュールが同じDBファイルへ
    自分のテーブルを持つため、versionはnamespaceごとに分ける。
    PRAGMA user_versionはDB全体で1つしかないので使わない。
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " namespace TEXT NOT NULL, version INTEGER NOT NULL,"
        " PRIMARY KEY (namespace, version))")
    row = conn.execute(
        "SELECT MAX(version) FROM schema_migrations WHERE namespace = ?",
        (namespace,)).fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def migrate(conn: sqlite3.Connection, migrations: Sequence[Migration],
            namespace: str = "default") -> int:
    """未適用の移行だけを順に適用し、最終versionを返す。

    各移行はトランザクション内で実行し、成功した時だけ記録する。
    既存テーブルがある旧DBでも、CREATE IF NOT EXISTSを使う移行なら
    そのまま取り込める。
    """
    versions = [v for v, _ in migrations]
    if versions != sorted(set(versions)) or (versions and versions[0] < 1):
        raise ValueError("migration versions must be unique, sorted, >= 1")
    current = schema_version(conn, namespace)
    for version, statements in migrations:
        if version <= current:
            continue
        with conn:  # 失敗時はこの移行だけ巻き戻る
            for sql in statements:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations(namespace, version)"
                " VALUES (?, ?)", (namespace, int(version)))
        current = version
    return current


def backup_db(db_path: str, backup_path: str) -> str:
    """SQLiteのオンラインバックアップで一貫した複製を作る。

    手順: backup_db() → 別媒体へ保管 → 復元時はrestore_db()。
    WAL使用中でも、ファイルコピーではなくこの経路を使うこと。
    """
    if db_path == ":memory:":
        raise ValueError("cannot back up an in-memory database")
    src = connect(db_path)
    try:
        Path(backup_path).expanduser().parent.mkdir(parents=True, exist_ok=True)
        dst = sqlite3.connect(backup_path)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    return backup_path


def restore_db(backup_path: str, db_path: str) -> str:
    """バックアップを検証してから本来の場所へ戻す。

    検証に失敗したバックアップでは既存DBを上書きしない。
    復元先の接続は事前に閉じておくこと。
    """
    if db_path == ":memory:":
        raise ValueError("cannot restore into an in-memory database")
    try:
        check = sqlite3.connect(f"file:{backup_path}?mode=ro", uri=True)
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()
        finally:
            check.close()
    except sqlite3.DatabaseError as exc:
        # 壊れた/DBでないバックアップも整合性不良と同じ型付き
        # エラー（ValueError）で拒否し、sqlite3例外を素伝播させない。
        raise ValueError(
            f"backup integrity check failed: {exc}") from exc
    if not result or result[0] != "ok":
        raise ValueError(f"backup integrity check failed: {result}")
    target = Path(db_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    # 同一ディレクトリの一時ファイルへ置いてから原子的に差し替える。
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), suffix=".restore")
    os.close(fd)
    try:
        shutil.copyfile(backup_path, tmp)
        os.replace(tmp, target)
        for suffix in ("-wal", "-shm"):
            stale = Path(str(target) + suffix)
            if stale.exists():
                stale.unlink()
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return db_path


__all__ = ["Migration", "backup_db", "connect", "migrate", "restore_db",
           "schema_version"]
