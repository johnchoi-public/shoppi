"""Where assistant conversations are kept, and how they are forgotten.

A conversation is a chain of LangGraph checkpoints. They hold the whole exchange,
tool results included, so they contain shop data (customers, phone numbers, call
summaries) and must not outlive the reason for keeping them. They go when

- the user deletes the conversation,
- the member is disabled in that shop,
- nothing has been said in it for `chat_retention_days`.

The checkpoint tables belong to LangGraph and sit outside row-level security;
what keeps one user out of another's conversation is the key, which is always
derived on the server from the session (`shop:user:thread`, see agent/build.py).
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from shoppi.config import get_settings
from shoppi.db.session import get_engine

log = logging.getLogger("shoppi")
TABLES = ("checkpoints", "checkpoint_blobs", "checkpoint_writes")

_saver = None


def thread_key(actor, thread_id) -> str:
    """Checkpointer key. Derived on the server from the session, so one user can
    never read another user's (or another shop's) conversation by guessing an id."""
    return f"{actor.shop_id}:{actor.user_id}:{thread_id}"


def checkpointer():
    """Conversation memory in Postgres, so chats survive restarts and work with
    several web workers. Falls back to in-memory if its tables aren't set up."""
    global _saver
    if _saver is not None:
        return _saver
    try:
        from langgraph.checkpoint.postgres import PostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import ConnectionPool

        conninfo = get_settings().database_url.replace("postgresql+psycopg://", "postgresql://")
        pool = ConnectionPool(conninfo, max_size=5, kwargs={"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}, open=True)
        try:
            with pool.connection() as conn:
                conn.execute("SELECT 1 FROM checkpoints LIMIT 1")
        except Exception:
            pool.close()  # don't leave its worker threads behind when falling back
            raise
        _saver = PostgresSaver(pool)
    except Exception:
        from langgraph.checkpoint.memory import InMemorySaver

        log.warning("Chat history tables not found; conversations will be kept in memory only. Run scripts/migrate.py.")
        _saver = InMemorySaver()
    return _saver


def set_checkpointer(saver) -> None:
    """Use this saver instead of building one (tests)."""
    global _saver
    _saver = saver


def forget_threads(keys: Iterable[str], saver=None) -> None:
    """Delete these conversations' checkpoints. Never raises: the thread rows are
    already gone, and the idle sweep picks up anything left behind."""
    saver = saver or checkpointer()
    for key in keys:
        try:
            saver.delete_thread(key)
        except Exception:
            log.exception("could not delete an assistant conversation")


def sweep_idle(days: int | None = None) -> int:
    """Delete conversations with no activity for `days` (default: the configured
    retention). Returns how many were removed; 0 if retention is off or the
    conversations aren't stored in Postgres."""
    days = get_settings().chat_retention_days if days is None else days
    if days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    try:
        with get_engine().begin() as conn:
            # `ts` is an ISO-8601 UTC timestamp written by LangGraph, so it sorts as text.
            stale = [r[0] for r in conn.execute(text(
                "SELECT thread_id FROM checkpoints GROUP BY thread_id HAVING max(checkpoint ->> 'ts') < :cutoff"), {"cutoff": cutoff})]
            if stale:
                for table in TABLES:
                    conn.execute(text(f"DELETE FROM {table} WHERE thread_id = ANY(:ids)"), {"ids": stale})
        return len(stale)
    except Exception:  # no checkpoint tables (in-memory fallback)
        return 0
