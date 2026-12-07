"""SQLite 持久化层。

每个业务请求开一个短连接；写事务统一以 ``BEGIN IMMEDIATE`` 开始，
让 SQLite 的写锁把“登记 / 换队”的并发提交线性化——
后入账的事务一定能看到先入账事务提交后的状态，即“按各自入账时的状态判断”。
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .config import DB_PATH

SCHEMA = """
CREATE TABLE IF NOT EXISTS teams (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    aliases     TEXT NOT NULL,          -- JSON 数组，1..3 个简称，按报名顺序
    alternate   INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS matches (
    id               TEXT PRIMARY KEY,
    home_team_id     TEXT NOT NULL REFERENCES teams(id),
    away_team_id     TEXT NOT NULL REFERENCES teams(id),
    registered_at    TEXT,              -- 上屏登记时间（NULL = 未上屏）
    reg_home_short   TEXT,              -- 导播提交并核验通过的画面简称
    reg_away_short   TEXT,
    reg_payload      TEXT               -- 登记时完整提交 JSON（审计）
);

CREATE TABLE IF NOT EXISTS team_names (
    team_id     TEXT PRIMARY KEY REFERENCES teams(id),
    short       TEXT NOT NULL,          -- 现用队名表中该队的唯一简称
    locked      INTEGER NOT NULL DEFAULT 0,  -- 上屏登记后锁定为 1
    locked_at   TEXT
);

CREATE TABLE IF NOT EXISTS events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,  -- 入账序号，单调递增
    type        TEXT NOT NULL,          -- setup / register / swap / swap_rejected / seed / reset
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    payload     TEXT NOT NULL,          -- 提交内容 JSON
    result      TEXT                    -- 入账结果 JSON
);

CREATE TABLE IF NOT EXISTS meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);

-- 场次 -> 入账事件 的派生倒排索引（首次追查时从 events.payload 一次性整理回填）。
-- 登记事件按 payload.match_id 入索引；换队/退回批次按 payload.changes[*].match_id
-- 整批入索引。一条事件命中多场时在本表有多行，追查时 GROUP/DISTINCT 去重，
-- 故同一条事件在结果中只列一次。
CREATE TABLE IF NOT EXISTS event_match_index (
    event_seq   INTEGER NOT NULL REFERENCES events(seq) ON DELETE CASCADE,
    match_id    TEXT NOT NULL,
    match_role  TEXT NOT NULL,          -- register = 登记场次；swap_batch = 换队整批场次
    PRIMARY KEY (event_seq, match_id)
) WITHOUT ROWID;

-- 追查主路径：按所选场次直接走索引取事件序号（倒序分页），不扫描其它场次的日志
CREATE INDEX IF NOT EXISTS idx_ematch_match_seq
    ON event_match_index(match_id, event_seq DESC);
"""


def connect(db_path: str | None = None) -> sqlite3.Connection:
    path = db_path or DB_PATH
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(
        path,
        timeout=30.0,
        isolation_level=None,  # 自动提交；事务由我们显式 BEGIN IMMEDIATE / COMMIT
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 30000")
    return conn


def init_db(conn: sqlite3.Connection | None = None, db_path: str | None = None) -> None:
    own = conn is None
    conn = conn or connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
    finally:
        if own:
            conn.close()


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """立即获取写锁的事务上下文；异常回滚，正常提交（入账）。"""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
