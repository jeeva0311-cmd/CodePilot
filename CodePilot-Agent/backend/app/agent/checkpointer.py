"""
Persistent SQLite-backed LangGraph Checkpointer (`SqliteCheckpointSaver`).

Implements `langgraph.checkpoint.base.BaseCheckpointSaver` using Python's built-in
`sqlite3` in WAL mode so both CodePilot and Factory LangGraph workflows persist
real checkpoints across turns and server restarts without external dependencies.
"""
from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterator, Optional, Sequence

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    WRITES_IDX_MAP,
    get_checkpoint_id,
    get_checkpoint_metadata,
    writes_sort_key,
)


class SqliteCheckpointSaver(BaseCheckpointSaver[str]):
    """Thread-safe SQLite checkpoint saver compatible with LangGraph 1.x."""

    def __init__(self, db_path: str | Path = ":memory:", *, serde=None):
        super().__init__(serde=serde)
        self._db_path = str(db_path)
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(self._db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._init_schema()

    def _init_schema(self):
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS checkpoints (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    parent_checkpoint_id TEXT,
                    type TEXT NOT NULL,
                    checkpoint BLOB NOT NULL,
                    metadata_type TEXT NOT NULL,
                    metadata BLOB NOT NULL,
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id)
                );
                CREATE TABLE IF NOT EXISTS checkpoint_blobs (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    channel TEXT NOT NULL,
                    version TEXT NOT NULL,
                    type TEXT NOT NULL,
                    blob BLOB,
                    PRIMARY KEY (thread_id, checkpoint_ns, channel, version)
                );
                CREATE TABLE IF NOT EXISTS checkpoint_writes (
                    thread_id TEXT NOT NULL,
                    checkpoint_ns TEXT NOT NULL DEFAULT '',
                    checkpoint_id TEXT NOT NULL,
                    task_id TEXT NOT NULL,
                    idx INTEGER NOT NULL,
                    channel TEXT NOT NULL,
                    type TEXT NOT NULL,
                    blob BLOB NOT NULL,
                    task_path TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY (thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
                );
                """
            )
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    def _load_blobs(
        self, thread_id: str, checkpoint_ns: str, versions: ChannelVersions
    ) -> dict[str, Any]:
        result: dict[str, Any] = {}
        if not versions:
            return result
        for k, ver in versions.items():
            row = self._conn.execute(
                "SELECT type, blob FROM checkpoint_blobs WHERE thread_id=? AND checkpoint_ns=? AND channel=? AND version=?",
                (thread_id, checkpoint_ns, k, str(ver)),
            ).fetchone()
            if not row or row[0] == "empty":
                continue
            result[k] = self.serde.loads_typed((row[0], row[1]))
        return result

    def _ordered_writes(
        self, thread_id: str, checkpoint_ns: str, checkpoint_id: str
    ) -> list[tuple[str, str, Any]]:
        rows = self._conn.execute(
            "SELECT task_id, idx, channel, type, blob, task_path "
            "FROM checkpoint_writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?",
            (thread_id, checkpoint_ns, checkpoint_id),
        ).fetchall()
        rows_sorted = sorted(rows, key=lambda r: writes_sort_key(r[5], r[0], r[1]))
        return [(r[0], r[2], self.serde.loads_typed((r[3], r[4]))) for r in rows_sorted]

    def get_tuple(self, config: RunnableConfig) -> Optional[CheckpointTuple]:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = get_checkpoint_id(config)

        with self._lock:
            if checkpoint_id:
                row = self._conn.execute(
                    "SELECT checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata_type, metadata "
                    "FROM checkpoints WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=?",
                    (thread_id, checkpoint_ns, checkpoint_id),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata_type, metadata "
                    "FROM checkpoints WHERE thread_id=? AND checkpoint_ns=? "
                    "ORDER BY checkpoint_id DESC LIMIT 1",
                    (thread_id, checkpoint_ns),
                ).fetchone()

            if not row:
                return None

            cid, parent_cid, cp_type, cp_bytes, meta_type, meta_bytes = row
            cp: Checkpoint = self.serde.loads_typed((cp_type, cp_bytes))
            channel_values = self._load_blobs(
                thread_id, checkpoint_ns, cp.get("channel_versions", {})
            )
            pending_writes = self._ordered_writes(thread_id, checkpoint_ns, cid)
            metadata = self.serde.loads_typed((meta_type, meta_bytes))

            return CheckpointTuple(
                config={
                    "configurable": {
                        "thread_id": thread_id,
                        "checkpoint_ns": checkpoint_ns,
                        "checkpoint_id": cid,
                    }
                },
                checkpoint={**cp, "channel_values": channel_values},
                metadata=metadata,
                pending_writes=pending_writes,
                parent_config=(
                    {
                        "configurable": {
                            "thread_id": thread_id,
                            "checkpoint_ns": checkpoint_ns,
                            "checkpoint_id": parent_cid,
                        }
                    }
                    if parent_cid
                    else None
                ),
            )

    def list(
        self,
        config: Optional[RunnableConfig],
        *,
        filter: Optional[dict[str, Any]] = None,
        before: Optional[RunnableConfig] = None,
        limit: Optional[int] = None,
    ) -> Iterator[CheckpointTuple]:
        params: list[Any] = []
        clauses: list[str] = []
        if config and "configurable" in config:
            if "thread_id" in config["configurable"]:
                clauses.append("thread_id=?")
                params.append(str(config["configurable"]["thread_id"]))
            if "checkpoint_ns" in config["configurable"]:
                clauses.append("checkpoint_ns=?")
                params.append(str(config["configurable"]["checkpoint_ns"]))
        if before and get_checkpoint_id(before):
            clauses.append("checkpoint_id < ?")
            params.append(get_checkpoint_id(before))

        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        sql = (
            "SELECT thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, "
            "type, checkpoint, metadata_type, metadata "
            f"FROM checkpoints {where} ORDER BY checkpoint_id DESC"
        )

        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
            out: list[CheckpointTuple] = []
            for thread_id, checkpoint_ns, cid, parent_cid, cp_type, cp_bytes, meta_type, meta_bytes in rows:
                metadata = self.serde.loads_typed((meta_type, meta_bytes))
                if filter and not all(metadata.get(k) == v for k, v in filter.items()):
                    continue
                cp: Checkpoint = self.serde.loads_typed((cp_type, cp_bytes))
                channel_values = self._load_blobs(
                    thread_id, checkpoint_ns, cp.get("channel_versions", {})
                )
                pending_writes = self._ordered_writes(thread_id, checkpoint_ns, cid)
                out.append(
                    CheckpointTuple(
                        config={
                            "configurable": {
                                "thread_id": thread_id,
                                "checkpoint_ns": checkpoint_ns,
                                "checkpoint_id": cid,
                            }
                        },
                        checkpoint={**cp, "channel_values": channel_values},
                        metadata=metadata,
                        pending_writes=pending_writes,
                        parent_config=(
                            {
                                "configurable": {
                                    "thread_id": thread_id,
                                    "checkpoint_ns": checkpoint_ns,
                                    "checkpoint_id": parent_cid,
                                }
                            }
                            if parent_cid
                            else None
                        ),
                    )
                )
                if limit is not None and len(out) >= limit:
                    break
        return iter(out)

    def put(
        self,
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        c = checkpoint.copy()
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        parent_cid = config["configurable"].get("checkpoint_id")
        values: dict[str, Any] = c.pop("channel_values", {})  # type: ignore[misc]

        cp_type, cp_bytes = self.serde.dumps_typed(c)
        meta_type, meta_bytes = self.serde.dumps_typed(
            get_checkpoint_metadata(config, metadata)
        )

        with self._lock:
            for k, ver in new_versions.items():
                if k in values:
                    b_type, b_bytes = self.serde.dumps_typed(values[k])
                else:
                    b_type, b_bytes = ("empty", b"")
                self._conn.execute(
                    "INSERT OR REPLACE INTO checkpoint_blobs "
                    "(thread_id, checkpoint_ns, channel, version, type, blob) VALUES (?, ?, ?, ?, ?, ?)",
                    (thread_id, checkpoint_ns, k, str(ver), b_type, b_bytes),
                )

            self._conn.execute(
                "INSERT OR REPLACE INTO checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata_type, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (thread_id, checkpoint_ns, checkpoint["id"], parent_cid, cp_type, cp_bytes, meta_type, meta_bytes),
            )
            self._conn.commit()

        return {
            "configurable": {
                "thread_id": thread_id,
                "checkpoint_ns": checkpoint_ns,
                "checkpoint_id": checkpoint["id"],
            }
        }

    def put_writes(
        self,
        config: RunnableConfig,
        writes: Sequence[tuple[str, Any]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = str(config["configurable"]["thread_id"])
        checkpoint_ns = str(config["configurable"].get("checkpoint_ns", ""))
        checkpoint_id = str(config["configurable"]["checkpoint_id"])

        with self._lock:
            for idx, (channel, val) in enumerate(writes):
                w_idx = WRITES_IDX_MAP.get(channel, idx)
                if w_idx >= 0:
                    existing = self._conn.execute(
                        "SELECT 1 FROM checkpoint_writes WHERE thread_id=? AND checkpoint_ns=? AND checkpoint_id=? AND task_id=? AND idx=?",
                        (thread_id, checkpoint_ns, checkpoint_id, task_id, w_idx),
                    ).fetchone()
                    if existing:
                        continue
                w_type, w_bytes = self.serde.dumps_typed(val)
                self._conn.execute(
                    "INSERT OR REPLACE INTO checkpoint_writes "
                    "(thread_id, checkpoint_ns, checkpoint_id, task_id, idx, channel, type, blob, task_path) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (thread_id, checkpoint_ns, checkpoint_id, task_id, w_idx, channel, w_type, w_bytes, task_path),
                )
            self._conn.commit()

    def delete_thread(self, thread_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM checkpoints WHERE thread_id=?", (thread_id,))
            self._conn.execute("DELETE FROM checkpoint_blobs WHERE thread_id=?", (thread_id,))
            self._conn.execute("DELETE FROM checkpoint_writes WHERE thread_id=?", (thread_id,))
            self._conn.commit()
