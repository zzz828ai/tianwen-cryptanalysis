"""Crash-safe SQLite store for Tianwen-Agent campaigns, persistent specialists, board, and ledgers."""

from __future__ import annotations

import json
import re
import sqlite3
import statistics
import threading
import time
import uuid
from pathlib import Path
from typing import Any


# Anti-starvation scheduling constants (lower effective_priority = scheduled sooner)
META_ROLES = frozenset({"lead"})
AGING_STEP_SECONDS = 180.0       # -1.0 priority per 3 min of genuine ready-to-run wait
MAX_AGING_BOOST = 7.0            # cap wait-aging so normal(10) can climb up to breakthrough(3)
FAIRNESS_PER_WAKE_DEFICIT = 0.5  # -0.5 priority per wake below primary-peer median
MAX_FAIRNESS_BOOST = 2.0         # cap wake-deficit boost so urgency stays respected on fresh wakes
COOLDOWN_SECONDS = 120.0         # brief cooldown right after a wake ends to prevent slot re-hogging
MAX_COOLDOWN_PENALTY = 1.5       # +1.5 immediately after parking, decaying linearly to 0 over 120s


def score_pending_wake(
    *,
    base_priority: int,
    wake_created_at: float,
    agent_name: str,
    agent_role: str,
    agent_wake_count: int,
    agent_updated_at: float,
    median_primary_wakes: float,
    now: float,
) -> dict[str, Any]:
    """Compute bounded anti-starvation scheduling score for a ready pending wake.

    Invariants:
      1. Protected urgency bands: Oracle victory / initial launch (pri<=1, band 0) and
         Operator / wave-completion @lead wakes (pri==2, band 1) are never preempted by
         autonomous subagent wakes (pri>=3, band 2).
      2. True ready-to-run wait aging: a wake coalesced while its agent was still working only
         starts aging once the agent becomes 'waiting' (max(wake_created_at, agent_updated_at)).
      3. Capped peer-fairness boost: under-served subagents below median wake_count
         receive a bounded boost (<=2.0); @lead is excluded from wake-deficit boosting.
      4. Short post-wake cooldown: agents that just parked receive a small decaying penalty
         (+1.5 -> 0 over 120s) so chatty peers cannot re-hog slots ahead of idle peers
         at comparable priority, while genuine fresh breakthroughs still beat normal chatter.
    """
    base = int(base_priority)
    urgency_band = 0 if base <= 1 else (1 if base <= 2 else 2)

    ready_since = max(float(wake_created_at), float(agent_updated_at)) if agent_wake_count > 0 else float(wake_created_at)
    ready_wait_s = max(0.0, float(now) - ready_since)
    aging_boost = min(MAX_AGING_BOOST, ready_wait_s / AGING_STEP_SECONDS)

    is_meta = (agent_role in META_ROLES) or (agent_name in META_ROLES)
    wake_deficit = 0.0 if is_meta else max(0.0, float(median_primary_wakes) - float(agent_wake_count))
    fairness_boost = min(MAX_FAIRNESS_BOOST, FAIRNESS_PER_WAKE_DEFICIT * wake_deficit)

    if agent_wake_count <= 0:
        cooldown_penalty = 0.0
    else:
        idle_s = max(0.0, float(now) - float(agent_updated_at))
        cooldown_penalty = (
            MAX_COOLDOWN_PENALTY * (1.0 - idle_s / COOLDOWN_SECONDS)
            if idle_s < COOLDOWN_SECONDS
            else 0.0
        )

    effective_priority = round(float(base) - aging_boost - fairness_boost + cooldown_penalty, 4)
    return {
        "urgency_band": urgency_band,
        "base_priority": base,
        "effective_priority": effective_priority,
        "ready_wait_sec": round(ready_wait_s, 1),
        "aging_boost": round(aging_boost, 3),
        "fairness_boost": round(fairness_boost, 3),
        "cooldown_penalty": round(cooldown_penalty, 3),
    }


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    challenge_json TEXT NOT NULL,
    config_json TEXT NOT NULL,
    workspace_dir TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    stop_reason TEXT,
    paused INTEGER NOT NULL DEFAULT 0,
    max_model_calls INTEGER NOT NULL DEFAULT 400,
    used_model_calls INTEGER NOT NULL DEFAULT 0,
    max_tool_calls INTEGER NOT NULL DEFAULT 1600,
    used_tool_calls INTEGER NOT NULL DEFAULT 0,
    total_prompt_tokens INTEGER NOT NULL DEFAULT 0,
    total_cached_tokens INTEGER NOT NULL DEFAULT 0,
    total_completion_tokens INTEGER NOT NULL DEFAULT 0,
    total_reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    oracle_passed INTEGER NOT NULL DEFAULT 0,
    curriculum_stage_idx INTEGER NOT NULL DEFAULT 0,
    curriculum_stage_start_calls INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS agents (
    campaign_id TEXT NOT NULL,
    name TEXT NOT NULL,
    role TEXT NOT NULL,
    role_title TEXT NOT NULL DEFAULT '',
    isolation_mode TEXT NOT NULL DEFAULT 'standard',
    model_alias TEXT NOT NULL DEFAULT '',
    owned_dir TEXT NOT NULL,
    max_turns_per_wake INTEGER NOT NULL DEFAULT 30,
    state TEXT NOT NULL DEFAULT 'waiting',
    wake_count INTEGER NOT NULL DEFAULT 0,
    total_turns INTEGER NOT NULL DEFAULT 0,
    total_llm_calls INTEGER NOT NULL DEFAULT 0,
    total_tool_calls INTEGER NOT NULL DEFAULT 0,
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    last_board_seq_read INTEGER NOT NULL DEFAULT 0,
    last_knowledge_hash TEXT NOT NULL DEFAULT '',
    last_wake_reason TEXT NOT NULL DEFAULT '',
    current_activity TEXT NOT NULL DEFAULT 'idle',
    messages_json TEXT NOT NULL DEFAULT '[]',
    last_error TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY (campaign_id, name)
);

CREATE TABLE IF NOT EXISTS board_messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    local_seq INTEGER NOT NULL,
    author TEXT NOT NULL,
    mentions_json TEXT NOT NULL DEFAULT '[]',
    kind TEXT NOT NULL DEFAULT 'update',
    body TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_board_campaign_seq ON board_messages (campaign_id, local_seq);

CREATE TABLE IF NOT EXISTS wake_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    reason TEXT NOT NULL,
    triggered_by_seq INTEGER NOT NULL DEFAULT 0,
    priority INTEGER NOT NULL DEFAULT 10,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at REAL NOT NULL,
    claimed_at REAL,
    done_at REAL
);
CREATE INDEX IF NOT EXISTS idx_wake_campaign_status ON wake_queue (campaign_id, status, priority, id);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    wake_num INTEGER NOT NULL,
    turn_num INTEGER NOT NULL,
    model TEXT NOT NULL,
    reasoning_effort TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,
    http_version TEXT NOT NULL DEFAULT '',
    prompt_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    completion_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    finish_reason TEXT NOT NULL DEFAULT '',
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_campaign ON llm_calls (campaign_id, id);

CREATE TABLE IF NOT EXISTS oracle_receipts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    passed INTEGER NOT NULL,
    witness_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    receipt_path TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    agent_name TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_campaign ON events (campaign_id, id);

CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    campaign_id TEXT NOT NULL,
    agent_name TEXT NOT NULL,
    wake_num INTEGER NOT NULL DEFAULT 0,
    turn_num INTEGER NOT NULL DEFAULT 0,
    tool_name TEXT NOT NULL,
    ok INTEGER NOT NULL DEFAULT 1,
    elapsed_sec REAL NOT NULL DEFAULT 0.0,
    args_preview TEXT NOT NULL DEFAULT '',
    result_bytes INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tool_calls_campaign ON tool_calls (campaign_id, id);
CREATE INDEX IF NOT EXISTS idx_tool_calls_name ON tool_calls (campaign_id, tool_name);
"""


def _sanitize_config_for_db(obj: Any) -> Any:
    if isinstance(obj, dict):
        return {
            k: _sanitize_config_for_db(v)
            for k, v in obj.items()
            if k.lower() not in ("api_key", "api_key_file", "authorization")
        }
    if isinstance(obj, list):
        return [_sanitize_config_for_db(x) for x in obj]
    return obj


class TianwenStore:
    """Thread-safe WAL SQLite persistence layer for Tianwen-Agent."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA busy_timeout=30000")
            self._conn.executescript(SCHEMA_SQL)
            self._migrate_schema_locked()
            self._conn.commit()

    def _migrate_schema_locked(self) -> None:
        """Idempotently add newer columns to existing SQLite databases without touching historical rows."""
        cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(campaigns)").fetchall()
        }
        campaign_cols = [
            ("curriculum_stage_idx", "INTEGER NOT NULL DEFAULT 0"),
            ("curriculum_stage_start_calls", "INTEGER NOT NULL DEFAULT 0"),
        ]
        for col_name, col_def in campaign_cols:
            if col_name not in cols:
                self._conn.execute(f"ALTER TABLE campaigns ADD COLUMN {col_name} {col_def}")

        agent_cols = {
            str(r["name"])
            for r in self._conn.execute("PRAGMA table_info(agents)").fetchall()
        }
        extra_agent_cols = [
            ("role_title", "TEXT NOT NULL DEFAULT ''"),
            ("isolation_mode", "TEXT NOT NULL DEFAULT 'standard'"),
            ("model_alias", "TEXT NOT NULL DEFAULT ''"),
        ]
        for col_name, col_def in extra_agent_cols:
            if col_name not in agent_cols:
                self._conn.execute(f"ALTER TABLE agents ADD COLUMN {col_name} {col_def}")

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Campaign Lifecycle ----------

    def create_campaign(
        self,
        *,
        title: str,
        challenge: dict[str, Any],
        config: dict[str, Any],
        workspace_dir: str | Path,
        max_model_calls: int,
        max_tool_calls: int,
        campaign_id: str | None = None,
    ) -> str:
        cid = campaign_id or f"tianwen_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO campaigns (
                    id, title, challenge_json, config_json, workspace_dir,
                    status, max_model_calls, max_tool_calls, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?, ?)
                """,
                (
                    cid,
                    title,
                    json.dumps(challenge, ensure_ascii=False),
                    json.dumps(_sanitize_config_for_db(config), ensure_ascii=False),
                    str(workspace_dir),
                    int(max_model_calls),
                    int(max_tool_calls),
                    now,
                    now,
                ),
            )
            self._conn.commit()
        self.log_event(cid, "campaign_created", detail={"title": title, "max_model_calls": max_model_calls})
        return cid

    def get_campaign(self, campaign_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["challenge"] = json.loads(out["challenge_json"])
            out["config"] = json.loads(out["config_json"])
            return out

    def list_campaigns(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, title, status, stop_reason, paused,
                       used_model_calls, max_model_calls, used_tool_calls, max_tool_calls,
                       total_prompt_tokens, total_cached_tokens, total_completion_tokens,
                       oracle_passed, workspace_dir, created_at, updated_at
                FROM campaigns ORDER BY created_at DESC
                """
            ).fetchall()
            return [dict(r) for r in rows]

    def update_campaign(self, campaign_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [campaign_id]
        with self._lock:
            self._conn.execute(f"UPDATE campaigns SET {cols} WHERE id = ?", vals)
            self._conn.commit()

    def add_budget(self, campaign_id: str, *, add_model_calls: int = 0, add_tool_calls: int = 0) -> dict[str, int]:
        with self._lock:
            self._conn.execute(
                """
                UPDATE campaigns
                SET max_model_calls = max_model_calls + ?,
                    max_tool_calls = max_tool_calls + ?,
                    status = CASE WHEN status IN ('budget_exhausted', 'paused', 'stopped', 'idle_converged') THEN 'running' ELSE status END,
                    stop_reason = NULL,
                    paused = 0,
                    updated_at = ?
                WHERE id = ?
                """,
                (int(add_model_calls), int(add_tool_calls), time.time(), campaign_id),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT used_model_calls, max_model_calls, used_tool_calls, max_tool_calls FROM campaigns WHERE id = ?",
                (campaign_id,),
            ).fetchone()
            return dict(row) if row else {}

    def recover_after_crash(self, campaign_id: str) -> None:
        """Reset any agents/wakes stuck in 'working'/'claimed' after an abrupt stop."""
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                UPDATE agents
                SET state = 'waiting', current_activity = 'recovered_idle', updated_at = ?
                WHERE campaign_id = ? AND state = 'working'
                """,
                (now, campaign_id),
            )
            self._conn.execute(
                """
                UPDATE wake_queue
                SET status = 'pending', claimed_at = NULL
                WHERE campaign_id = ? AND status = 'claimed'
                """,
                (campaign_id,),
            )
            # Deduplicate multiple pending wakes for the same agent after crash recovery
            self._conn.execute(
                """
                DELETE FROM wake_queue
                WHERE campaign_id = ? AND status = 'pending'
                  AND id NOT IN (
                    SELECT MIN(id) FROM wake_queue
                    WHERE campaign_id = ? AND status = 'pending'
                    GROUP BY agent_name
                  )
                """,
                (campaign_id, campaign_id),
            )
            self._conn.commit()

    def try_reserve_llm_call(self, campaign_id: str, agent_name: str) -> tuple[bool, int, int]:
        """Atomically charge 1 model call if budget remains. Returns (allowed, used, max)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT used_model_calls, max_model_calls, paused, status FROM campaigns WHERE id = ?",
                (campaign_id,),
            ).fetchone()
            if row is None:
                return False, 0, 0
            used, limit = int(row["used_model_calls"]), int(row["max_model_calls"])
            if row["paused"] or row["status"] in ("stopped", "solved"):
                return False, used, limit
            if used >= limit:
                return False, used, limit
            now = time.time()
            self._conn.execute(
                "UPDATE campaigns SET used_model_calls = used_model_calls + 1, updated_at = ? WHERE id = ?",
                (now, campaign_id),
            )
            self._conn.execute(
                "UPDATE agents SET total_llm_calls = total_llm_calls + 1, updated_at = ? WHERE campaign_id = ? AND name = ?",
                (now, campaign_id, agent_name),
            )
            self._conn.commit()
            return True, used + 1, limit

    def refund_rejected_llm_call(self, campaign_id: str, agent_name: str) -> None:
        """Refund a call ONLY when upstream explicitly rejected pre-execution (e.g. HTTP 429/503 or pre-send TLS)."""
        with self._lock:
            now = time.time()
            self._conn.execute(
                "UPDATE campaigns SET used_model_calls = MAX(0, used_model_calls - 1), updated_at = ? WHERE id = ?",
                (now, campaign_id),
            )
            self._conn.execute(
                "UPDATE agents SET total_llm_calls = MAX(0, total_llm_calls - 1), updated_at = ? WHERE campaign_id = ? AND name = ?",
                (now, campaign_id, agent_name),
            )
            self._conn.commit()

    def try_charge_tool_call(self, campaign_id: str, agent_name: str) -> tuple[bool, int, int]:
        with self._lock:
            row = self._conn.execute(
                "SELECT used_tool_calls, max_tool_calls FROM campaigns WHERE id = ?",
                (campaign_id,),
            ).fetchone()
            if row is None:
                return False, 0, 0
            used, limit = int(row["used_tool_calls"]), int(row["max_tool_calls"])
            if used >= limit:
                return False, used, limit
            now = time.time()
            self._conn.execute(
                "UPDATE campaigns SET used_tool_calls = used_tool_calls + 1, updated_at = ? WHERE id = ?",
                (now, campaign_id),
            )
            self._conn.execute(
                "UPDATE agents SET total_tool_calls = total_tool_calls + 1, updated_at = ? WHERE campaign_id = ? AND name = ?",
                (now, campaign_id, agent_name),
            )
            self._conn.commit()
            return True, used + 1, limit

    # ---------- Agents ----------

    def register_agent(
        self,
        campaign_id: str,
        *,
        name: str,
        role: str,
        owned_dir: str,
        max_turns_per_wake: int,
        system_prompt: str,
        role_title: str = "",
        isolation_mode: str = "standard",
        model_alias: str = "",
        initial_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        now = time.time()
        msgs = list(initial_messages) if initial_messages else [{"role": "system", "content": system_prompt}]
        if msgs:
            msgs[0] = {"role": "system", "content": system_prompt}
        init_msgs = json.dumps(msgs, ensure_ascii=False)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO agents (
                    campaign_id, name, role, role_title, isolation_mode, model_alias,
                    owned_dir, max_turns_per_wake, state, messages_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'waiting', ?, ?)
                """,
                (
                    campaign_id,
                    name,
                    role,
                    str(role_title or ""),
                    str(isolation_mode or "standard"),
                    str(model_alias or ""),
                    owned_dir,
                    int(max_turns_per_wake),
                    init_msgs,
                    now,
                ),
            )
            self._conn.commit()

    def kill_agent(self, campaign_id: str, name: str, *, reason: str = "") -> bool:
        """Permanently retire a subagent (`state='killed'`) and cancel its pending wakes while preserving disk artifacts."""
        clean_name = str(name or "").strip().lower()
        if not clean_name or clean_name == "lead":
            return False
        now = time.time()
        act = f"killed: {reason.strip()}"[:200] if reason.strip() else "killed"
        with self._lock:
            row = self._conn.execute(
                "SELECT state FROM agents WHERE campaign_id = ? AND name = ?",
                (campaign_id, clean_name),
            ).fetchone()
            if row is None:
                return False
            self._conn.execute(
                """
                UPDATE agents
                SET state = 'killed', current_activity = ?, updated_at = ?
                WHERE campaign_id = ? AND name = ?
                """,
                (act, now, campaign_id, clean_name),
            )
            self._conn.execute(
                """
                UPDATE wake_queue
                SET status = 'cancelled', done_at = ?
                WHERE campaign_id = ? AND agent_name = ? AND status = 'pending'
                """,
                (now, campaign_id, clean_name),
            )
            self._conn.commit()
        self.log_event(
            campaign_id,
            "agent_killed",
            agent_name=clean_name,
            detail={"reason": reason[:240]},
        )
        return True

    def get_agent(self, campaign_id: str, name: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM agents WHERE campaign_id = ? AND name = ?",
                (campaign_id, name),
            ).fetchone()
            if row is None:
                return None
            out = dict(row)
            out["messages"] = json.loads(out["messages_json"])
            return out

    def list_agents(self, campaign_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT campaign_id, name, role, role_title, isolation_mode, model_alias,
                       owned_dir, max_turns_per_wake,
                       state, wake_count, total_turns, total_llm_calls, total_tool_calls,
                       prompt_tokens, cached_tokens, completion_tokens,
                       last_board_seq_read, last_wake_reason, current_activity, last_error, updated_at
                FROM agents WHERE campaign_id = ? ORDER BY CASE WHEN role = 'lead' THEN 0 ELSE 1 END, name
                """,
                (campaign_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def update_agent(self, campaign_id: str, name: str, **fields: Any) -> None:
        if not fields:
            return
        if "messages" in fields:
            fields["messages_json"] = json.dumps(fields.pop("messages"), ensure_ascii=False)
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [campaign_id, name]
        with self._lock:
            self._conn.execute(f"UPDATE agents SET {cols} WHERE campaign_id = ? AND name = ?", vals)
            self._conn.commit()

    # ---------- Shared Message Board ----------

    def post_board_message(
        self,
        campaign_id: str,
        *,
        author: str,
        body: str,
        mentions: list[str] | None = None,
        kind: str = "update",
    ) -> dict[str, Any]:
        now = time.time()
        clean_mentions = sorted({m.strip().lower() for m in (mentions or []) if m and m.strip()})
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(local_seq), 0) AS mx FROM board_messages WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            local_seq = int(row["mx"]) + 1
            self._conn.execute(
                """
                INSERT INTO board_messages (campaign_id, local_seq, author, mentions_json, kind, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (campaign_id, local_seq, author, json.dumps(clean_mentions), kind, body, now),
            )
            self._conn.commit()
        msg = {
            "seq": local_seq,
            "author": author,
            "mentions": clean_mentions,
            "kind": kind,
            "body": body,
            "created_at": now,
        }
        self.log_event(
            campaign_id,
            "board_post",
            agent_name=author,
            detail={"seq": local_seq, "mentions": clean_mentions, "kind": kind, "preview": body[:160]},
        )
        return msg

    def get_board_messages(
        self,
        campaign_id: str,
        *,
        since_seq: int = 0,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT local_seq, author, mentions_json, kind, body, created_at
                FROM board_messages
                WHERE campaign_id = ? AND local_seq > ?
                ORDER BY local_seq ASC
                LIMIT ?
                """,
                (campaign_id, int(since_seq), int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                out.append(
                    {
                        "seq": int(r["local_seq"]),
                        "author": r["author"],
                        "mentions": json.loads(r["mentions_json"]),
                        "kind": r["kind"],
                        "body": r["body"],
                        "created_at": r["created_at"],
                    }
                )
            return out

    def latest_board_seq(self, campaign_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COALESCE(MAX(local_seq), 0) AS mx FROM board_messages WHERE campaign_id = ?",
                (campaign_id,),
            ).fetchone()
            return int(row["mx"]) if row else 0

    # ---------- Wake Queue ----------

    def enqueue_wake(
        self,
        campaign_id: str,
        agent_name: str,
        *,
        reason: str,
        triggered_by_seq: int = 0,
        priority: int = 10,
    ) -> bool:
        """Enqueue a wake for agent_name, coalescing duplicate pending wakes cleanly."""
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                """
                SELECT id, reason, priority FROM wake_queue
                WHERE campaign_id = ? AND agent_name = ? AND status = 'pending'
                ORDER BY id ASC LIMIT 1
                """,
                (campaign_id, agent_name),
            ).fetchone()
            if existing is not None:
                new_pri = min(int(existing["priority"]), int(priority))
                merged_reason = existing["reason"]
                if reason not in merged_reason:
                    merged_reason = f"{merged_reason}; {reason}"[:500]
                self._conn.execute(
                    "UPDATE wake_queue SET reason = ?, priority = ?, triggered_by_seq = MAX(triggered_by_seq, ?) WHERE id = ?",
                    (merged_reason, new_pri, int(triggered_by_seq), int(existing["id"])),
                )
                self._conn.commit()
                return False
            self._conn.execute(
                """
                INSERT INTO wake_queue (campaign_id, agent_name, reason, triggered_by_seq, priority, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (campaign_id, agent_name, reason[:500], int(triggered_by_seq), int(priority), now),
            )
            self._conn.commit()
            return True

    def _score_ready_wakes_locked(self, campaign_id: str, now: float) -> list[dict[str, Any]]:
        """Score all pending wakes for currently 'waiting' agents under self._lock."""
        rows = self._conn.execute(
            """
            SELECT
                w.id, w.agent_name, w.reason, w.triggered_by_seq, w.priority, w.created_at,
                a.role AS agent_role, a.wake_count AS agent_wake_count, a.updated_at AS agent_updated_at
            FROM wake_queue w
            JOIN agents a ON a.campaign_id = w.campaign_id AND a.name = w.agent_name
            WHERE w.campaign_id = ? AND w.status = 'pending' AND a.state = 'waiting'
            ORDER BY w.id ASC
            """,
            (campaign_id,),
        ).fetchall()
        if not rows:
            return []

        all_agents = self._conn.execute(
            "SELECT name, role, wake_count FROM agents WHERE campaign_id = ?",
            (campaign_id,),
        ).fetchall()
        primary_wakes = [
            int(a["wake_count"])
            for a in all_agents
            if a["role"] not in META_ROLES and a["name"] not in META_ROLES
        ]
        median_primary = float(statistics.median(primary_wakes)) if primary_wakes else 0.0

        scored: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            sc = score_pending_wake(
                base_priority=int(item["priority"]),
                wake_created_at=float(item["created_at"]),
                agent_name=str(item["agent_name"]),
                agent_role=str(item["agent_role"]),
                agent_wake_count=int(item["agent_wake_count"]),
                agent_updated_at=float(item["agent_updated_at"]),
                median_primary_wakes=median_primary,
                now=now,
            )
            item.update(sc)
            scored.append(item)

        scored.sort(key=lambda x: (int(x["urgency_band"]), float(x["effective_priority"]), int(x["id"])))
        return scored

    def list_pending_wakes_scored(self, campaign_id: str, *, now: float | None = None) -> list[dict[str, Any]]:
        """Inspect ready pending wakes ordered by anti-starvation effective priority."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            return self._score_ready_wakes_locked(campaign_id, ts)

    def claim_next_wake(self, campaign_id: str, *, now: float | None = None) -> dict[str, Any] | None:
        """Atomically claim the highest-effective-priority pending wake whose target agent is 'waiting'."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            scored = self._score_ready_wakes_locked(campaign_id, ts)
            if not scored:
                return None
            chosen = scored[0]
            wid = int(chosen["id"])
            aname = str(chosen["agent_name"])
            self._conn.execute(
                "UPDATE wake_queue SET status = 'claimed', claimed_at = ? WHERE id = ?",
                (ts, wid),
            )
            self._conn.execute(
                """
                UPDATE agents
                SET state = 'working',
                    wake_count = wake_count + 1,
                    last_wake_reason = ?,
                    current_activity = 'waking',
                    last_error = '',
                    updated_at = ?
                WHERE campaign_id = ? AND name = ?
                """,
                (chosen["reason"], ts, campaign_id, aname),
            )
            self._conn.commit()
            return chosen

    def complete_wake(self, wake_id: int, campaign_id: str, agent_name: str, *, error: str = "") -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE wake_queue SET status = 'done', done_at = ? WHERE id = ?",
                (now, int(wake_id)),
            )
            self._conn.execute(
                """
                UPDATE agents
                SET state = 'waiting',
                    current_activity = ?,
                    last_error = ?,
                    updated_at = ?
                WHERE campaign_id = ? AND name = ? AND state != 'killed'
                """,
                ("error" if error else "waiting", error[:1000], now, campaign_id, agent_name),
            )
            self._conn.commit()

    def requeue_claimed_wake(
        self,
        wake_id: int,
        campaign_id: str,
        agent_name: str,
        *,
        decrement_wake_count: bool = False,
        activity: str = "paused_quota",
        error: str = "",
    ) -> None:
        """Return a claimed wake back to 'pending' (e.g., on upstream quota exhaustion) without losing work."""
        now = time.time()
        with self._lock:
            ag_row = self._conn.execute(
                "SELECT state FROM agents WHERE campaign_id = ? AND name = ?",
                (campaign_id, agent_name),
            ).fetchone()
            if ag_row and ag_row["state"] == "killed":
                self._conn.execute(
                    "UPDATE wake_queue SET status = 'cancelled', done_at = ? WHERE id = ?",
                    (now, int(wake_id)),
                )
                self._conn.commit()
                return
            self._conn.execute(
                "UPDATE wake_queue SET status = 'pending', claimed_at = NULL WHERE id = ? AND status = 'claimed'",
                (int(wake_id),),
            )
            if decrement_wake_count:
                self._conn.execute(
                    """
                    UPDATE agents
                    SET state = 'waiting',
                        wake_count = MAX(0, wake_count - 1),
                        current_activity = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE campaign_id = ? AND name = ?
                    """,
                    (activity, error[:1000], now, campaign_id, agent_name),
                )
            else:
                self._conn.execute(
                    """
                    UPDATE agents
                    SET state = 'waiting',
                        current_activity = ?,
                        last_error = ?,
                        updated_at = ?
                    WHERE campaign_id = ? AND name = ?
                    """,
                    (activity, error[:1000], now, campaign_id, agent_name),
                )
            self._conn.commit()

    def pending_wake_count(self, campaign_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM wake_queue WHERE campaign_id = ? AND status = 'pending'",
                (campaign_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def working_agent_count(self, campaign_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS cnt FROM agents WHERE campaign_id = ? AND state = 'working'",
                (campaign_id,),
            ).fetchone()
            return int(row["cnt"]) if row else 0

    def is_agent_busy_or_pending(self, campaign_id: str, agent_name: str) -> bool:
        """Return True if agent_name is currently 'working' or already has a pending/claimed wake."""
        with self._lock:
            a = self._conn.execute(
                "SELECT state FROM agents WHERE campaign_id = ? AND name = ?",
                (campaign_id, agent_name),
            ).fetchone()
            if a and a["state"] == "working":
                return True
            w = self._conn.execute(
                "SELECT 1 FROM wake_queue WHERE campaign_id = ? AND agent_name = ? AND status IN ('pending', 'claimed') LIMIT 1",
                (campaign_id, agent_name),
            ).fetchone()
            return w is not None

    # ---------- LLM Audit Ledger & Oracle Receipts ----------

    def record_llm_call(
        self,
        campaign_id: str,
        *,
        agent_name: str,
        wake_num: int,
        turn_num: int,
        model: str,
        reasoning_effort: str,
        status: str,
        http_version: str = "",
        prompt_tokens: int = 0,
        cached_tokens: int = 0,
        completion_tokens: int = 0,
        reasoning_tokens: int = 0,
        finish_reason: str = "",
        elapsed_sec: float = 0.0,
        error: str = "",
    ) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO llm_calls (
                    campaign_id, agent_name, wake_num, turn_num, model, reasoning_effort,
                    status, http_version, prompt_tokens, cached_tokens, completion_tokens,
                    reasoning_tokens, finish_reason, elapsed_sec, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    agent_name,
                    int(wake_num),
                    int(turn_num),
                    model,
                    reasoning_effort,
                    status,
                    http_version,
                    int(prompt_tokens),
                    int(cached_tokens),
                    int(completion_tokens),
                    int(reasoning_tokens),
                    finish_reason or "",
                    float(elapsed_sec),
                    error[:1000],
                    now,
                ),
            )
            if status == "ok":
                self._conn.execute(
                    """
                    UPDATE campaigns
                    SET total_prompt_tokens = total_prompt_tokens + ?,
                        total_cached_tokens = total_cached_tokens + ?,
                        total_completion_tokens = total_completion_tokens + ?,
                        total_reasoning_tokens = total_reasoning_tokens + ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        int(prompt_tokens),
                        int(cached_tokens),
                        int(completion_tokens),
                        int(reasoning_tokens),
                        now,
                        campaign_id,
                    ),
                )
                self._conn.execute(
                    """
                    UPDATE agents
                    SET prompt_tokens = prompt_tokens + ?,
                        cached_tokens = cached_tokens + ?,
                        completion_tokens = completion_tokens + ?,
                        updated_at = ?
                    WHERE campaign_id = ? AND name = ?
                    """,
                    (
                        int(prompt_tokens),
                        int(cached_tokens),
                        int(completion_tokens),
                        now,
                        campaign_id,
                        agent_name,
                    ),
                )
            self._conn.commit()

    def list_llm_calls(self, campaign_id: str, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM llm_calls WHERE campaign_id = ? ORDER BY id DESC LIMIT ?",
                (campaign_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def latest_agent_prompt_tokens(self, campaign_id: str, agent_name: str) -> int:
        """Return the most recent successful API prompt_tokens usage anchor for an agent."""
        with self._lock:
            row = self._conn.execute(
                """
                SELECT prompt_tokens FROM llm_calls
                WHERE campaign_id = ? AND agent_name = ? AND status = 'ok' AND prompt_tokens > 0
                ORDER BY id DESC LIMIT 1
                """,
                (campaign_id, agent_name),
            ).fetchone()
            return int(row["prompt_tokens"]) if row else 0

    def record_tool_call(
        self,
        campaign_id: str,
        *,
        agent_name: str,
        tool_name: str,
        ok: bool,
        elapsed_sec: float = 0.0,
        wake_num: int = 0,
        turn_num: int = 0,
        args_preview: str = "",
        result_bytes: int = 0,
        error: str = "",
    ) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO tool_calls (
                    campaign_id, agent_name, wake_num, turn_num, tool_name, ok,
                    elapsed_sec, args_preview, result_bytes, error, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    agent_name,
                    int(wake_num),
                    int(turn_num),
                    str(tool_name),
                    1 if ok else 0,
                    float(elapsed_sec),
                    str(args_preview)[:300],
                    int(result_bytes),
                    str(error)[:500],
                    time.time(),
                ),
            )
            self._conn.commit()

    def get_tool_call_stats(self, campaign_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT tool_name,
                       COUNT(*) AS total,
                       SUM(CASE WHEN ok = 1 THEN 1 ELSE 0 END) AS ok_count,
                       SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS err_count,
                       ROUND(AVG(elapsed_sec), 3) AS avg_elapsed_sec
                FROM tool_calls
                WHERE campaign_id = ?
                GROUP BY tool_name
                ORDER BY total DESC, tool_name ASC
                """,
                (campaign_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def list_tool_calls(self, campaign_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tool_calls WHERE campaign_id = ? ORDER BY id DESC LIMIT ?",
                (campaign_id, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def record_oracle_receipt(
        self,
        campaign_id: str,
        *,
        agent_name: str,
        passed: bool,
        witness: dict[str, Any],
        result: dict[str, Any],
        receipt_path: str = "",
        count_as_final: bool = True,
    ) -> int:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO oracle_receipts (campaign_id, agent_name, passed, witness_json, result_json, receipt_path, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    campaign_id,
                    agent_name,
                    1 if passed else 0,
                    json.dumps(witness, ensure_ascii=False),
                    json.dumps(result, ensure_ascii=False),
                    receipt_path,
                    now,
                ),
            )
            if passed and count_as_final:
                self._conn.execute(
                    "UPDATE campaigns SET oracle_passed = oracle_passed + 1, updated_at = ? WHERE id = ?",
                    (now, campaign_id),
                )
            self._conn.commit()
            rid = int(cur.lastrowid)
        event_kind = (
            ("oracle_passed" if count_as_final else "oracle_stage_passed")
            if passed
            else "oracle_failed"
        )
        self.log_event(
            campaign_id,
            event_kind,
            agent_name=agent_name,
            detail={
                "receipt_id": rid,
                "passed": passed,
                "count_as_final": bool(count_as_final),
                "stage_id": result.get("stage_id", ""),
                "mismatches": result.get("mismatches", []),
            },
        )
        return rid

    def list_oracle_receipts(self, campaign_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM oracle_receipts WHERE campaign_id = ? ORDER BY id DESC",
                (campaign_id,),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["passed"] = bool(d["passed"])
                d["witness"] = json.loads(d["witness_json"])
                d["result"] = json.loads(d["result_json"])
                out.append(d)
            return out

    def log_event(
        self,
        campaign_id: str,
        kind: str,
        *,
        agent_name: str = "",
        detail: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (campaign_id, kind, agent_name, detail_json, created_at) VALUES (?, ?, ?, ?, ?)",
                (campaign_id, kind, agent_name, json.dumps(detail or {}, ensure_ascii=False), time.time()),
            )
            self._conn.commit()

    def list_events(self, campaign_id: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM events WHERE campaign_id = ? ORDER BY id DESC LIMIT ?",
                (campaign_id, int(limit)),
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["detail"] = json.loads(d["detail_json"])
                out.append(d)
            return out
