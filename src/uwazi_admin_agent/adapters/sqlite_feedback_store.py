"""Per-instance SQLite store for prompt feedback and prompt threads.

Keeping feedback, conversations and prompt versions in their own database means
deleting a run never cascades into them: the run folder and suggestion rows are
deleted, while the feedback ledger and prompt library survive. ``rename_run``
re-keys the soft ``run_id`` references explicitly.

No NiceGUI imports; only domain models and sqlite3.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from uwazi_admin_agent.domain.clarifying_question import ClarifyingQuestion
from uwazi_admin_agent.domain.prompt_chat import (
    ChatMessage,
    ChatPromptStatus,
    ChatRole,
    PromptThread,
    PromptVersion,
)
from uwazi_admin_agent.domain.prompt_feedback import FeedbackEntry, FeedbackStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS feedback_entry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    suggestion_id INTEGER,
    shared_id TEXT NOT NULL,
    entity_title TEXT NOT NULL DEFAULT '',
    template_name TEXT,
    language TEXT,
    property_name TEXT,
    property_label TEXT,
    op TEXT,
    detail_key TEXT,
    current_value TEXT NOT NULL DEFAULT '',
    proposed_value TEXT NOT NULL DEFAULT '',
    evidence TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL,
    task_prompt TEXT NOT NULL DEFAULT '',
    task_validated_prompt TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    status TEXT NOT NULL,
    prompt_thread_id TEXT,
    prompt_turn_id INTEGER,
    prompt_version_id INTEGER,
    applied_at TEXT,
    dismissed_at TEXT
);
CREATE INDEX IF NOT EXISTS feedback_entry_run_status ON feedback_entry(run_id, status);
CREATE INDEX IF NOT EXISTS feedback_entry_run_suggestion ON feedback_entry(run_id, suggestion_id);
CREATE INDEX IF NOT EXISTS feedback_entry_prompt_turn ON feedback_entry(prompt_turn_id);

CREATE TABLE IF NOT EXISTS prompt_thread (
    id TEXT PRIMARY KEY,
    run_id TEXT,
    original_prompt TEXT NOT NULL,
    baseline_prompt TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS prompt_message (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    role TEXT NOT NULL,
    text TEXT NOT NULL,
    stamp TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    questions TEXT NOT NULL DEFAULT '[]',
    revised_prompt TEXT,
    author TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS prompt_message_thread_position ON prompt_message(thread_id, position);
CREATE UNIQUE INDEX IF NOT EXISTS prompt_message_thread_position_unique ON prompt_message(thread_id, position);

CREATE TABLE IF NOT EXISTS prompt_version (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id TEXT NOT NULL,
    version_no INTEGER NOT NULL,
    run_id TEXT,
    validated_prompt TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS prompt_version_thread_version ON prompt_version(thread_id, version_no);
"""

_ACTIVE_STATUSES: tuple[str, ...] = (FeedbackStatus.PENDING.value, FeedbackStatus.IN_PROMPT.value)

_FEEDBACK_COLUMNS: tuple[str, ...] = (
    "id",
    "run_id",
    "suggestion_id",
    "shared_id",
    "entity_title",
    "template_name",
    "language",
    "property_name",
    "property_label",
    "op",
    "detail_key",
    "current_value",
    "proposed_value",
    "evidence",
    "reason",
    "created_by",
    "task_prompt",
    "task_validated_prompt",
    "created_at",
    "updated_at",
    "status",
    "prompt_thread_id",
    "prompt_turn_id",
    "prompt_version_id",
    "applied_at",
    "dismissed_at",
)


def _dt_text(value: datetime | None) -> str | None:
    """Serialize a datetime for a TEXT column (None stays SQL NULL)."""
    return value.isoformat() if value is not None else None


def _dt_from_text(text: str | None) -> datetime | None:
    """Deserialize a TEXT-column datetime (SQL NULL -> None)."""
    if not text:
        return None
    return datetime.fromisoformat(text)


def _questions_text(message: ChatMessage) -> str:
    return json.dumps([question.model_dump(mode="json") for question in message.questions], ensure_ascii=False)


def _questions_from_text(text: str | None) -> list[ClarifyingQuestion]:
    raw = json.loads(text or "[]")
    if not isinstance(raw, list):
        return []
    return [ClarifyingQuestion.model_validate(item) for item in raw]


class SqliteFeedbackStore:
    """SQLite persistence for feedback entries, prompt threads, messages and versions."""

    def __init__(self, path: Path) -> None:
        self._path: Path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self._path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self.ensure_schema()

    def ensure_schema(self) -> None:
        """Create the tables and indexes when missing (idempotent)."""
        with self._lock:
            self._conn.executescript(_SCHEMA)
            self._conn.commit()

    def close(self) -> None:
        """Close the connection (tests; the web app keeps it open for its lifetime)."""
        with self._lock:
            self._conn.close()

    # --- row conversion ------------------------------------------------------

    def _thread_from_row(self, row: sqlite3.Row) -> PromptThread:
        return PromptThread(
            id=str(row["id"]),
            run_id=row["run_id"],
            original_prompt=str(row["original_prompt"] or ""),
            baseline_prompt=str(row["baseline_prompt"] or ""),
            created_by=str(row["created_by"] or ""),
            created_at=_dt_from_text(row["created_at"]) or datetime.min,
            updated_at=_dt_from_text(row["updated_at"]) or datetime.min,
        )

    def _message_from_row(self, row: sqlite3.Row) -> ChatMessage:
        return ChatMessage(
            id=int(row["id"]),
            role=ChatRole(row["role"]),
            text=str(row["text"] or ""),
            stamp=str(row["stamp"] or ""),
            status=ChatPromptStatus(row["status"]),
            questions=_questions_from_text(row["questions"]),
            revised_prompt=row["revised_prompt"],
            author=str(row["author"] or ""),
        )

    def _version_from_row(self, row: sqlite3.Row) -> PromptVersion:
        return PromptVersion(
            id=int(row["id"]),
            thread_id=str(row["thread_id"]),
            version_no=int(row["version_no"]),
            run_id=row["run_id"],
            validated_prompt=str(row["validated_prompt"] or ""),
            message_count=int(row["message_count"] or 0),
            created_by=str(row["created_by"] or ""),
            created_at=_dt_from_text(row["created_at"]) or datetime.min,
        )

    def _feedback_from_row(self, row: sqlite3.Row) -> FeedbackEntry:
        return FeedbackEntry(
            id=int(row["id"]),
            run_id=str(row["run_id"]),
            suggestion_id=row["suggestion_id"],
            shared_id=str(row["shared_id"]),
            entity_title=str(row["entity_title"] or ""),
            template_name=row["template_name"],
            language=row["language"],
            property_name=row["property_name"],
            property_label=row["property_label"],
            op=row["op"],
            detail_key=row["detail_key"],
            current_value=str(row["current_value"] or ""),
            proposed_value=str(row["proposed_value"] or ""),
            evidence=str(row["evidence"] or ""),
            reason=str(row["reason"] or ""),
            created_by=str(row["created_by"] or ""),
            task_prompt=str(row["task_prompt"] or ""),
            task_validated_prompt=row["task_validated_prompt"],
            created_at=_dt_from_text(row["created_at"]) or datetime.min,
            updated_at=_dt_from_text(row["updated_at"]) or datetime.min,
            status=FeedbackStatus(row["status"]),
            prompt_thread_id=row["prompt_thread_id"],
            prompt_turn_id=row["prompt_turn_id"],
            prompt_version_id=row["prompt_version_id"],
            applied_at=_dt_from_text(row["applied_at"]),
            dismissed_at=_dt_from_text(row["dismissed_at"]),
        )

    # --- threads / messages / versions ---------------------------------------

    def _insert_thread_row(self, conn: sqlite3.Connection, thread: PromptThread) -> None:
        conn.execute(
            """
            INSERT INTO prompt_thread (id, run_id, original_prompt, baseline_prompt, created_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread.id,
                thread.run_id,
                thread.original_prompt,
                thread.baseline_prompt,
                thread.created_by,
                _dt_text(thread.created_at),
                _dt_text(thread.updated_at),
            ),
        )

    def _insert_message_rows(
        self,
        conn: sqlite3.Connection,
        thread_id: str,
        messages: Sequence[ChatMessage],
        *,
        start_position: int,
        created_at: str,
    ) -> list[ChatMessage]:
        persisted: list[ChatMessage] = []
        for offset, message in enumerate(messages):
            cursor = conn.execute(
                """
                INSERT INTO prompt_message
                    (thread_id, position, role, text, stamp, status, questions, revised_prompt, author, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    start_position + offset,
                    message.role.value,
                    message.text,
                    message.stamp,
                    message.status.value,
                    _questions_text(message),
                    message.revised_prompt,
                    message.author,
                    created_at,
                ),
            )
            persisted.append(message.model_copy(update={"id": int(cursor.lastrowid)}))
        return persisted

    def insert_thread(self, thread: PromptThread, messages: Sequence[ChatMessage]) -> list[ChatMessage]:
        """Insert one thread plus its messages in order; returns messages with ids."""
        with self._lock:
            self._insert_thread_row(self._conn, thread)
            persisted = self._insert_message_rows(
                self._conn,
                thread.id,
                messages,
                start_position=0,
                created_at=_dt_text(thread.created_at) or "",
            )
            self._conn.commit()
            return persisted

    def save_thread_history(
        self,
        thread: PromptThread,
        messages: Sequence[ChatMessage],
        versions: Sequence[PromptVersion],
    ) -> tuple[list[ChatMessage], list[PromptVersion]]:
        """Insert one thread with its messages and versions (copy/fork/import)."""
        with self._lock:
            self._insert_thread_row(self._conn, thread)
            persisted_messages = self._insert_message_rows(
                self._conn,
                thread.id,
                messages,
                start_position=0,
                created_at=_dt_text(thread.created_at) or "",
            )
            persisted_versions: list[PromptVersion] = []
            for version in versions:
                cursor = self._conn.execute(
                    """
                    INSERT INTO prompt_version
                        (thread_id, version_no, run_id, validated_prompt, message_count, created_by, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        thread.id,
                        version.version_no,
                        version.run_id,
                        version.validated_prompt,
                        version.message_count,
                        version.created_by,
                        _dt_text(version.created_at),
                    ),
                )
                persisted_versions.append(version.model_copy(update={"id": int(cursor.lastrowid), "thread_id": thread.id}))
            self._conn.commit()
            return persisted_messages, persisted_versions

    def get_thread(self, thread_id: str) -> PromptThread | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM prompt_thread WHERE id = ?", (thread_id,)).fetchone()
        return self._thread_from_row(row) if row is not None else None

    def list_threads(self) -> list[PromptThread]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM prompt_thread ORDER BY updated_at DESC, id ASC").fetchall()
        return [self._thread_from_row(row) for row in rows]

    def list_messages(self, thread_id: str) -> list[ChatMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM prompt_message WHERE thread_id = ? ORDER BY position ASC, id ASC",
                (thread_id,),
            ).fetchall()
        return [self._message_from_row(row) for row in rows]

    def append_message(self, thread_id: str, message: ChatMessage, now: datetime) -> ChatMessage:
        """Append one message at the next position and touch the thread."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS next FROM prompt_message WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            position = int(row["next"]) if row is not None else 0
            cursor = self._conn.execute(
                """
                INSERT INTO prompt_message
                    (thread_id, position, role, text, stamp, status, questions, revised_prompt, author, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    thread_id,
                    position,
                    message.role.value,
                    message.text,
                    message.stamp,
                    message.status.value,
                    _questions_text(message),
                    message.revised_prompt,
                    message.author,
                    _dt_text(now) or "",
                ),
            )
            self._conn.execute(
                "UPDATE prompt_thread SET updated_at = ? WHERE id = ?",
                (_dt_text(now), thread_id),
            )
            self._conn.commit()
            return message.model_copy(update={"id": int(cursor.lastrowid)})

    def update_message_text(self, message_id: int, text: str, now: datetime) -> ChatMessage | None:
        """Replace one message's text; returns the updated message or None."""
        with self._lock:
            row = self._conn.execute("SELECT * FROM prompt_message WHERE id = ?", (message_id,)).fetchone()
            if row is None:
                return None
            self._conn.execute("UPDATE prompt_message SET text = ? WHERE id = ?", (text, message_id))
            self._conn.execute(
                "UPDATE prompt_thread SET updated_at = ? WHERE id = ?",
                (_dt_text(now), row["thread_id"]),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM prompt_message WHERE id = ?", (message_id,)).fetchone()
        return self._message_from_row(updated) if updated is not None else None

    def delete_messages(self, thread_id: str, message_ids: Sequence[int], now: datetime) -> int:
        """Delete the named messages of one thread; returns the number removed."""
        ids = [int(value) for value in message_ids]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        with self._lock:
            cursor = self._conn.execute(
                f"DELETE FROM prompt_message WHERE thread_id = ? AND id IN ({placeholders})",
                [thread_id, *ids],
            )
            self._conn.execute(
                "UPDATE prompt_thread SET updated_at = ? WHERE id = ?",
                (_dt_text(now), thread_id),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def mark_thread_messages_applied(self, thread_id: str, now: datetime) -> int:
        """Flip the thread's pending operator messages to applied."""
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE prompt_message SET status = ? WHERE thread_id = ? AND role = ? AND status = ?",
                (
                    ChatPromptStatus.APPLIED.value,
                    thread_id,
                    ChatRole.OPERATOR.value,
                    ChatPromptStatus.PENDING.value,
                ),
            )
            self._conn.execute(
                "UPDATE prompt_thread SET updated_at = ? WHERE id = ?",
                (_dt_text(now), thread_id),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def list_versions(self, thread_id: str) -> list[PromptVersion]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM prompt_version WHERE thread_id = ? ORDER BY version_no ASC, id ASC",
                (thread_id,),
            ).fetchall()
        return [self._version_from_row(row) for row in rows]

    def create_version(
        self,
        thread_id: str,
        run_id: str | None,
        validated_prompt: str,
        created_by: str,
        now: datetime,
    ) -> PromptVersion:
        """Append the next prompt version for a thread."""
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(version_no), 0) + 1 AS next FROM prompt_version WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            version_no = int(row["next"]) if row is not None else 1
            count_row = self._conn.execute(
                "SELECT COUNT(*) AS count FROM prompt_message WHERE thread_id = ?",
                (thread_id,),
            ).fetchone()
            message_count = int(count_row["count"]) if count_row is not None else 0
            cursor = self._conn.execute(
                """
                INSERT INTO prompt_version
                    (thread_id, version_no, run_id, validated_prompt, message_count, created_by, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (thread_id, version_no, run_id, validated_prompt, message_count, created_by, _dt_text(now)),
            )
            self._conn.execute(
                "UPDATE prompt_thread SET updated_at = ? WHERE id = ?",
                (_dt_text(now), thread_id),
            )
            self._conn.commit()
            return PromptVersion(
                id=int(cursor.lastrowid),
                thread_id=thread_id,
                version_no=version_no,
                run_id=run_id,
                validated_prompt=validated_prompt,
                message_count=message_count,
                created_by=created_by,
                created_at=now,
            )

    # --- feedback ------------------------------------------------------------

    def _insert_feedback_row(self, conn: sqlite3.Connection, entry: FeedbackEntry) -> int:
        columns = ", ".join(_FEEDBACK_COLUMNS[1:])
        placeholders = ", ".join("?" for _ in _FEEDBACK_COLUMNS[1:])
        values: list[Any] = [
            entry.run_id,
            entry.suggestion_id,
            entry.shared_id,
            entry.entity_title,
            entry.template_name,
            entry.language,
            entry.property_name,
            entry.property_label,
            entry.op,
            entry.detail_key,
            entry.current_value,
            entry.proposed_value,
            entry.evidence,
            entry.reason,
            entry.created_by,
            entry.task_prompt,
            entry.task_validated_prompt,
            _dt_text(entry.created_at),
            _dt_text(entry.updated_at),
            entry.status.value,
            entry.prompt_thread_id,
            entry.prompt_turn_id,
            entry.prompt_version_id,
            _dt_text(entry.applied_at),
            _dt_text(entry.dismissed_at),
        ]
        cursor = conn.execute(f"INSERT INTO feedback_entry ({columns}) VALUES ({placeholders})", values)
        return int(cursor.lastrowid)

    def get_feedback(self, entry_id: int) -> FeedbackEntry | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM feedback_entry WHERE id = ?", (entry_id,)).fetchone()
        return self._feedback_from_row(row) if row is not None else None

    def _find_active_feedback(self, conn: sqlite3.Connection, entry: FeedbackEntry) -> sqlite3.Row | None:
        if entry.suggestion_id is not None:
            return conn.execute(
                f"""
                SELECT * FROM feedback_entry
                WHERE run_id = ? AND suggestion_id = ? AND status IN ({", ".join("?" for _ in _ACTIVE_STATUSES)})
                ORDER BY id DESC LIMIT 1
                """,
                [entry.run_id, entry.suggestion_id, *_ACTIVE_STATUSES],
            ).fetchone()
        return conn.execute(
            f"""
            SELECT * FROM feedback_entry
            WHERE run_id = ? AND suggestion_id IS NULL
              AND shared_id = ?
              AND IFNULL(language, '') = ?
              AND IFNULL(property_name, '') = ?
              AND IFNULL(detail_key, '') = ?
              AND status IN ({", ".join("?" for _ in _ACTIVE_STATUSES)})
            ORDER BY id DESC LIMIT 1
            """,
            [
                entry.run_id,
                entry.shared_id,
                entry.language or "",
                entry.property_name or "",
                entry.detail_key or "",
                *_ACTIVE_STATUSES,
            ],
        ).fetchone()

    def upsert_pending_feedback(self, entry: FeedbackEntry) -> FeedbackEntry:
        """Update the matching active entry's snapshot, or insert a new PENDING row."""
        with self._lock:
            existing = self._find_active_feedback(self._conn, entry)
            if existing is not None:
                existing_id = int(existing["id"])
                preserved_reason = str(existing["reason"] or "")
                reason = entry.reason if entry.reason.strip() else preserved_reason
                self._conn.execute(
                    """
                    UPDATE feedback_entry
                    SET suggestion_id = COALESCE(?, suggestion_id),
                        entity_title = ?,
                        template_name = ?,
                        language = ?,
                        property_name = ?,
                        property_label = ?,
                        op = ?,
                        detail_key = ?,
                        current_value = ?,
                        proposed_value = ?,
                        evidence = ?,
                        reason = ?,
                        created_by = ?,
                        task_prompt = ?,
                        task_validated_prompt = ?,
                        updated_at = ?,
                        prompt_thread_id = COALESCE(?, prompt_thread_id)
                    WHERE id = ?
                    """,
                    (
                        entry.suggestion_id,
                        entry.entity_title,
                        entry.template_name,
                        entry.language,
                        entry.property_name,
                        entry.property_label,
                        entry.op,
                        entry.detail_key,
                        entry.current_value,
                        entry.proposed_value,
                        entry.evidence,
                        reason,
                        entry.created_by,
                        entry.task_prompt,
                        entry.task_validated_prompt,
                        _dt_text(entry.updated_at),
                        entry.prompt_thread_id,
                        existing_id,
                    ),
                )
                self._conn.commit()
                row = self._conn.execute("SELECT * FROM feedback_entry WHERE id = ?", (existing_id,)).fetchone()
                return self._feedback_from_row(row) if row is not None else entry
            new_entry = entry.model_copy(
                update={
                    "id": None,
                    "status": FeedbackStatus.PENDING,
                    "applied_at": None,
                    "dismissed_at": None,
                }
            )
            new_id = self._insert_feedback_row(self._conn, new_entry)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM feedback_entry WHERE id = ?", (new_id,)).fetchone()
            return self._feedback_from_row(row) if row is not None else new_entry

    def list_feedback(
        self,
        run_id: str,
        statuses: Sequence[FeedbackStatus] | None = None,
    ) -> list[FeedbackEntry]:
        with self._lock:
            if statuses:
                values = [status.value for status in statuses]
                placeholders = ", ".join("?" for _ in values)
                rows = self._conn.execute(
                    f"SELECT * FROM feedback_entry WHERE run_id = ? AND status IN ({placeholders}) ORDER BY id ASC",
                    [run_id, *values],
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM feedback_entry WHERE run_id = ? ORDER BY id ASC",
                    (run_id,),
                ).fetchall()
        return [self._feedback_from_row(row) for row in rows]

    def list_all_feedback(self) -> list[FeedbackEntry]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM feedback_entry ORDER BY run_id ASC, id ASC").fetchall()
        return [self._feedback_from_row(row) for row in rows]

    def set_feedback_reason(self, entry_ids: Sequence[int], reason: str, now: datetime) -> int:
        """Set the explanation on the provided active entries; blank reason is skipped."""
        text = (reason or "").strip()
        ids = [int(value) for value in entry_ids]
        if not ids or not text:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        with self._lock:
            cursor = self._conn.execute(
                f"""
                UPDATE feedback_entry
                SET reason = ?, updated_at = ?
                WHERE id IN ({placeholders})
                  AND status IN ({", ".join("?" for _ in _ACTIVE_STATUSES)})
                """,
                [text, _dt_text(now), *ids, *_ACTIVE_STATUSES],
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def attach_feedback_to_turn(
        self,
        entry_ids: Sequence[int],
        thread_id: str,
        turn_id: int,
        now: datetime,
    ) -> int:
        """Move the provided entries to IN_PROMPT and link them to one turn."""
        ids = [int(value) for value in entry_ids]
        if not ids:
            return 0
        placeholders = ", ".join("?" for _ in ids)
        with self._lock:
            cursor = self._conn.execute(
                f"""
                UPDATE feedback_entry
                SET status = ?, prompt_thread_id = ?, prompt_turn_id = ?, updated_at = ?
                WHERE id IN ({placeholders})
                  AND status IN ({", ".join("?" for _ in _ACTIVE_STATUSES)})
                """,
                [
                    FeedbackStatus.IN_PROMPT.value,
                    thread_id,
                    int(turn_id),
                    _dt_text(now),
                    *ids,
                    *_ACTIVE_STATUSES,
                ],
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def dismiss_pending_feedback(self, run_id: str, now: datetime) -> int:
        """Dismiss every PENDING entry of a run (kept in the ledger)."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE feedback_entry
                SET status = ?, dismissed_at = ?, updated_at = ?
                WHERE run_id = ? AND status = ?
                """,
                (
                    FeedbackStatus.DISMISSED.value,
                    _dt_text(now),
                    _dt_text(now),
                    run_id,
                    FeedbackStatus.PENDING.value,
                ),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def detach_feedback_for_turn(self, turn_id: int, now: datetime) -> int:
        """Return one turn's IN_PROMPT entries to PENDING when the turn is removed."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE feedback_entry
                SET status = ?, prompt_thread_id = NULL, prompt_turn_id = NULL, updated_at = ?
                WHERE prompt_turn_id = ? AND status = ?
                """,
                (
                    FeedbackStatus.PENDING.value,
                    _dt_text(now),
                    int(turn_id),
                    FeedbackStatus.IN_PROMPT.value,
                ),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def apply_feedback_for_run(self, run_id: str, version_id: int, now: datetime) -> int:
        """Mark the run's IN_PROMPT entries APPLIED for the committed version."""
        with self._lock:
            cursor = self._conn.execute(
                """
                UPDATE feedback_entry
                SET status = ?, prompt_version_id = ?, applied_at = ?, updated_at = ?
                WHERE run_id = ? AND status = ?
                """,
                (
                    FeedbackStatus.APPLIED.value,
                    int(version_id),
                    _dt_text(now),
                    _dt_text(now),
                    run_id,
                    FeedbackStatus.IN_PROMPT.value,
                ),
            )
            self._conn.commit()
            return int(cursor.rowcount or 0)

    def clone_feedback_as_pending(self, entry_ids: Sequence[int], now: datetime) -> list[FeedbackEntry]:
        """Insert fresh PENDING copies of the selected entries, preserving their snapshots."""
        ids = [int(value) for value in entry_ids]
        if not ids:
            return []
        placeholders = ", ".join("?" for _ in ids)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM feedback_entry WHERE id IN ({placeholders}) ORDER BY id ASC",
                ids,
            ).fetchall()
            clones: list[FeedbackEntry] = []
            for row in rows:
                source = self._feedback_from_row(row)
                clone = FeedbackEntry(
                    run_id=source.run_id,
                    suggestion_id=source.suggestion_id,
                    shared_id=source.shared_id,
                    entity_title=source.entity_title,
                    template_name=source.template_name,
                    language=source.language,
                    property_name=source.property_name,
                    property_label=source.property_label,
                    op=source.op,
                    detail_key=source.detail_key,
                    current_value=source.current_value,
                    proposed_value=source.proposed_value,
                    evidence=source.evidence,
                    reason=source.reason,
                    created_by=source.created_by,
                    task_prompt=source.task_prompt,
                    task_validated_prompt=source.task_validated_prompt,
                    created_at=now,
                    updated_at=now,
                    status=FeedbackStatus.PENDING,
                    prompt_thread_id=None,
                    prompt_turn_id=None,
                    prompt_version_id=None,
                    applied_at=None,
                    dismissed_at=None,
                )
                new_id = self._insert_feedback_row(self._conn, clone)
                inserted = self._conn.execute("SELECT * FROM feedback_entry WHERE id = ?", (new_id,)).fetchone()
                clones.append(self._feedback_from_row(inserted) if inserted is not None else clone)
            self._conn.commit()
            return clones

    def import_feedback(
        self,
        entries: Sequence[FeedbackEntry],
        run_id: str,
        *,
        suggestion_id_map: Mapping[int, int] | None = None,
    ) -> list[FeedbackEntry]:
        """Import portable feedback under ``run_id``.

        Prompt conversation links are cleared. ``suggestion_id_map`` remaps a
        source review row's local id to the destination row id; without it the
        suggestion link is cleared exactly as before.
        """
        imported: list[FeedbackEntry] = []
        with self._lock:
            for entry in entries:
                suggestion_id = None
                if suggestion_id_map is not None and entry.suggestion_id is not None:
                    suggestion_id = suggestion_id_map.get(entry.suggestion_id)
                copy = entry.model_copy(
                    update={
                        "id": None,
                        "run_id": run_id,
                        "suggestion_id": suggestion_id,
                        "prompt_thread_id": None,
                        "prompt_turn_id": None,
                        "prompt_version_id": None,
                    }
                )
                new_id = self._insert_feedback_row(self._conn, copy)
                inserted = self._conn.execute("SELECT * FROM feedback_entry WHERE id = ?", (new_id,)).fetchone()
                imported.append(self._feedback_from_row(inserted) if inserted is not None else copy)
            self._conn.commit()
        return imported

    def rename_run(self, old_id: str, new_id: str) -> None:
        """Re-key the soft ``run_id`` references after a run rename."""
        with self._lock:
            self._conn.execute("UPDATE feedback_entry SET run_id = ? WHERE run_id = ?", (new_id, old_id))
            self._conn.execute("UPDATE prompt_thread SET run_id = ? WHERE run_id = ?", (new_id, old_id))
            self._conn.execute("UPDATE prompt_version SET run_id = ? WHERE run_id = ?", (new_id, old_id))
            self._conn.commit()


__all__ = ["SqliteFeedbackStore"]
