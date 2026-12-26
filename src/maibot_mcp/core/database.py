"""SQLite WAL database manager with clean session lifecycle."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Generator

from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel, Session, create_engine

import sqlite3

from . import models as _models  # noqa: F401 - register SQLModel tables

_SCHEMA_MIGRATIONS = (
    ("expressions", "modified_by", "TEXT DEFAULT ''"),
    ("expressions", "is_global", "BOOLEAN DEFAULT 0"),
    ("expressions", "embedding_json", "TEXT DEFAULT ''"),
    ("expressions", "embedding_model", "TEXT DEFAULT ''"),
    ("expressions", "domain", "TEXT DEFAULT 'real_chat'"),
    ("expressions", "created_at", "REAL DEFAULT 0"),
    ("jargons", "created_by", "TEXT DEFAULT 'AI'"),
    ("jargons", "auto_update_paused", "BOOLEAN DEFAULT 0"),
    ("jargons", "domain", "TEXT DEFAULT 'real_chat'"),
    ("jargons", "created_at", "REAL DEFAULT 0"),
    ("emojis", "is_banned", "BOOLEAN DEFAULT 0"),
    ("emojis", "is_locked", "BOOLEAN DEFAULT 0"),
    ("emojis", "registered_at", "REAL"),
    ("messages", "is_notify", "BOOLEAN DEFAULT 0"),
    ("messages", "account_id", "TEXT NOT NULL DEFAULT ''"),
    ("messages", "is_command", "BOOLEAN DEFAULT 0"),
    ("messages", "clear_context_marker", "BOOLEAN DEFAULT 0"),
    ("messages", "domain", "TEXT DEFAULT 'real_chat'"),
    ("mcp_grants", "allowed_chat_type", "TEXT DEFAULT ''"),
    ("mcp_grants", "allowed_session_ids", "TEXT DEFAULT ''"),
    ("mcp_grants", "allow_background_tasks", "BOOLEAN DEFAULT 1"),
    ("schedules", "creator_user_id", "TEXT DEFAULT ''"),
    ("schedules", "creator_name", "TEXT DEFAULT ''"),
)


class DatabaseManager:
    """Manages an isolated SQLite WAL database under the project's data directory."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path.resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(
            f"sqlite:///{self.db_path}",
            echo=False,
            connect_args={"check_same_thread": False},
            pool_pre_ping=True,
        )
        event.listen(self.engine, "connect", self._set_sqlite_pragmas)
        self._session_factory = sessionmaker(
            autocommit=False,
            autoflush=False,
            bind=self.engine,
            class_=Session,
            expire_on_commit=False,
        )
        SQLModel.metadata.create_all(self.engine)
        self._ensure_schema_columns()

    def _ensure_schema_columns(self) -> None:
        with self.engine.begin() as conn:
            existing_cache: dict[str, set[str]] = {}
            for table_name, col_name, col_ddl in _SCHEMA_MIGRATIONS:
                if table_name not in existing_cache:
                    rows = conn.execute(text(f"PRAGMA table_info({table_name})")).fetchall()
                    existing_cache[table_name] = {str(r[1]) for r in rows}
                if col_name not in existing_cache[table_name]:
                    # Keep the one-time legacy account snapshot and its column atomic
                    # even in SQLite's legacy transaction mode for DDL.
                    with conn.begin_nested():
                        conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_ddl}"))
                        if (table_name, col_name) == ("messages", "account_id"):
                            conn.execute(text(
                                "UPDATE messages SET account_id = COALESCE(("
                                "SELECT account_id FROM chat_sessions WHERE session_id = messages.session_id"
                                "), '') WHERE is_self = 0 AND event_kind = 'message' AND platform_msg_id <> ''"
                            ))
                    existing_cache[table_name].add(col_name)

    @staticmethod
    def _set_sqlite_pragmas(dbapi_connection: sqlite3.Connection, _connection_record: object) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.close()

    @contextmanager
    def session(self, *, auto_commit: bool = True) -> Generator[Session, None, None]:
        db_session: Session = self._session_factory()
        try:
            yield db_session
            if auto_commit:
                db_session.commit()
        except Exception:
            db_session.rollback()
            raise
        finally:
            db_session.close()

    def close(self) -> None:
        self.engine.dispose()
