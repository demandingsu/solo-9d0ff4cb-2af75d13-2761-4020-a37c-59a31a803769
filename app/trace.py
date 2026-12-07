"""按所选场次追查入账日志（/api/events/trace 的核心）。

追查语义（对应导播“哪几场被同一批换队波及”）
--------------------------------------------
* 登记日志（``register``）按其**登记场次** ``payload.match_id`` 关联；
* 换队日志（``swap`` 与被退回的 ``swap_rejected``）按提交的**整批场次**
  ``payload.changes[*].match_id`` 关联——成功批次与整批退回批次一视同仁；
* 一条事件同时命中多个所选场次时只返回一次（索引主键 + DISTINCT 去重），
  并在 ``matched_match_ids`` 回显它命中了所选集合中的哪些场次；
* 按 ``events.seq`` **倒序**键集分页；首查确定“所选场次 + 当时已入账上界
  ``as_of_seq`` + 赛程世代 ``epoch``”，后续页用不透明签名页标记沿用这三者，
  翻页期间新入账的序号大于 ``as_of_seq``，不会渗入旧页；
* 赛程清空（reset）或重载（setup/seed 整单替换）在同一事务内清空派生索引并
  轮换 ``trace_epoch``；即使 ``events.seq`` 因 ``sqlite_sequence`` 重置而从 1
  重用，旧页标记也会因 epoch 不符被拒（``TRACE_PAGE_STALE``），提示重新首查；
* 旧版本 SQLite 库（只有 events 表与 JSON payload）开箱可用：首次追查时
  ``organize_trace_index`` 全量解析一次历史事件并回填索引，之后分页只走
  ``event_match_index(match_id, event_seq DESC)``，不再扫描别场日志。

页标记为 base64url(JSON claims) + HMAC-SHA256 签名；签名密钥保存在 meta 中，
清空/重载时保留，因此旧标记能被验签并精确报出“世代已变”，而不是笼统的非法标记。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import uuid
from typing import Any, Sequence

from . import db

INDEX_VERSION = "1"
TOKEN_VERSION = 1
MAX_MATCH_IDS = 50
MAX_LIMIT = 100
DEFAULT_LIMIT = 20

META_EPOCH = "trace_epoch"
META_SECRET = "trace_token_secret"
META_VERSION = "trace_index_version"


class TraceError(Exception):
    """追查参数/页标记错误；由 service 层翻译成 ApiError。"""

    def __init__(self, status_code: int, code: str, message: str, details: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details


# --------------------------------------------------------------------------- #
# 场次关联提取（唯一的“日志 -> 场次”规则出处）
# --------------------------------------------------------------------------- #

def extract_match_refs(event_type: str, payload: Any) -> list[tuple[str, str]]:
    """从一条事件的 payload 提取 ``(match_id, role)`` 关联（去重保序）。"""
    if not isinstance(payload, dict):
        return []
    refs: list[tuple[str, str]] = []
    seen: set[str] = set()

    def add(match_id: Any, role: str) -> None:
        if not isinstance(match_id, str):
            return
        mid = match_id.strip()
        if mid and mid not in seen:
            seen.add(mid)
            refs.append((mid, role))

    if event_type == "register":
        add(payload.get("match_id"), "register")
    elif event_type in ("swap", "swap_rejected"):
        changes = payload.get("changes")
        if isinstance(changes, list):
            for ch in changes:
                if isinstance(ch, dict):
                    add(ch.get("match_id"), "swap_batch")
    # setup / seed / reset 等生命周期事件的入账 payload 不含逐场提交清单，
    # 按需求规则不参与“按场次追查”（它们仍在原样的 /api/events 最近流里可见）。
    return refs


def index_event(conn: sqlite3.Connection, seq: int, event_type: str,
                payload: Any) -> None:
    """事件入账后，在同一事务内维护派生索引（无关联则不写）。"""
    refs = extract_match_refs(event_type, payload)
    if not refs:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO event_match_index(event_seq, match_id, match_role) "
        "VALUES (?, ?, ?)",
        [(seq, mid, role) for mid, role in refs],
    )


# --------------------------------------------------------------------------- #
# 首次整理 / 世代与密钥
# --------------------------------------------------------------------------- #

def _meta_get(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def _meta_upsert(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def ensure_trace_meta(conn: sqlite3.Connection) -> dict[str, str]:
    """确保世代 epoch 与页标记签名密钥存在（缺失则在写事务内创建）。"""
    epoch = _meta_get(conn, META_EPOCH)
    secret = _meta_get(conn, META_SECRET)
    if epoch and secret:
        return {"epoch": epoch, "secret": secret}
    with db.write_tx(conn) as c:
        epoch = _meta_get(c, META_EPOCH) or uuid.uuid4().hex
        secret = _meta_get(c, META_SECRET) or secrets.token_hex(32)
        _meta_upsert(c, META_EPOCH, epoch)
        _meta_upsert(c, META_SECRET, secret)
    return {"epoch": epoch, "secret": secret}


def organize_trace_index(conn: sqlite3.Connection) -> dict[str, str]:
    """首次整理：为历史事件回填 ``event_match_index``（幂等，只扫描一次）。

    已标记 ``trace_index_version`` 的库直接返回 meta，不再解析 events.payload；
    之后所有新事件由业务事务通过 :func:`index_event` 同事务维护索引。
    """
    db.init_db(conn)
    version = _meta_get(conn, META_VERSION)
    meta = ensure_trace_meta(conn)
    if version == INDEX_VERSION:
        return meta

    with db.write_tx(conn) as c:
        # 双重检查：可能并发的另一个首查已完成整理
        if _meta_get(c, META_VERSION) == INDEX_VERSION:
            return meta
        rows = c.execute("SELECT seq, type, payload FROM events ORDER BY seq").fetchall()
        bulk: list[tuple[int, str, str]] = []
        for r in rows:
            try:
                payload = json.loads(r["payload"]) if r["payload"] else {}
            except (json.JSONDecodeError, TypeError):
                payload = {}
            for mid, role in extract_match_refs(r["type"], payload):
                bulk.append((int(r["seq"]), mid, role))
        if bulk:
            c.executemany(
                "INSERT OR IGNORE INTO event_match_index(event_seq, match_id, match_role) "
                "VALUES (?, ?, ?)",
                bulk,
            )
        # 清理可能的孤儿索引行（例如手工删过 events 的旧库）
        c.execute(
            "DELETE FROM event_match_index WHERE event_seq NOT IN "
            "(SELECT seq FROM events)"
        )
        _meta_upsert(c, META_VERSION, INDEX_VERSION)
    return meta


def rotate_generation(conn: sqlite3.Connection) -> str:
    """赛程清空/重载事务内调用：清空派生索引并轮换世代（密钥保留）。

    必须与 ``DELETE FROM events`` / ``DELETE FROM sqlite_sequence`` 在同一事务，
    这样求解失败导致 setup 回滚时，旧世代与旧索引一并恢复。
    """
    conn.execute("DELETE FROM event_match_index")
    epoch = uuid.uuid4().hex
    _meta_upsert(conn, META_EPOCH, epoch)
    if not _meta_get(conn, META_SECRET):
        _meta_upsert(conn, META_SECRET, secrets.token_hex(32))
    _meta_upsert(conn, META_VERSION, INDEX_VERSION)
    return epoch


# --------------------------------------------------------------------------- #
# 页标记（不透明签名游标）
# --------------------------------------------------------------------------- #

def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    import base64

    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def encode_page_token(*, epoch: str, match_ids: Sequence[str], as_of_seq: int,
                      cursor_seq: int, secret: str) -> str:
    claims = {
        "v": TOKEN_VERSION,
        "ep": epoch,
        "m": list(match_ids),
        "as": int(as_of_seq),
        "c": int(cursor_seq),
    }
    body = json.dumps(claims, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    payload = _b64url(body)
    sig = hmac.new(secret.encode("utf-8"), payload.encode("ascii"),
                   hashlib.sha256).digest()
    return f"{payload}.{_b64url(sig)}"


def decode_page_token(token: str, secret: str) -> dict[str, Any]:
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        expected = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"),
                           hashlib.sha256).digest()
        provided = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected, provided):
            raise ValueError("bad signature")
        claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if claims.get("v") != TOKEN_VERSION:
            raise ValueError("bad version")
        if not isinstance(claims.get("ep"), str) or not isinstance(claims.get("m"), list):
            raise ValueError("bad claims")
        int(claims["as"]); int(claims["c"])  # noqa: B018 - 校验可转 int
        return claims
    except (Exception) as e:  # noqa: BLE001 - 任何畸形都统一为非法标记
        raise TraceError(
            400, "TRACE_TOKEN_INVALID",
            "分页标记无法解析或签名校验失败；请按所选场次重新发起首查。",
        ) from e


# --------------------------------------------------------------------------- #
# 参数规范化与查询
# --------------------------------------------------------------------------- #

def normalize_match_ids(raw: Sequence[str] | None) -> list[str] | None:
    """接受重复查询参数与逗号分隔两种形式，去空、去重保序。"""
    if raw is None:
        return None
    out: list[str] = []
    for item in raw:
        if item is None:
            continue
        for part in str(item).split(","):
            mid = part.strip()
            if not mid:
                continue
            if len(mid) > 64:
                raise TraceError(400, "TRACE_BAD_MATCH_ID",
                                 f"场次标识最长 64 字符：{mid[:20]}…")
            if mid not in out:
                out.append(mid)
    return out


def _event_view(r: sqlite3.Row, matched: Sequence[str], rank: dict[str, int]) -> dict[str, Any]:
    try:
        payload = json.loads(r["payload"]) if r["payload"] else {}
    except (json.JSONDecodeError, TypeError):
        payload = {}
    try:
        result = json.loads(r["result"]) if r["result"] else None
    except (json.JSONDecodeError, TypeError):
        result = None
    matched_sorted = sorted(matched, key=lambda m: rank.get(m, 1 << 30))
    return {
        "seq": r["seq"],
        "type": r["type"],
        "created_at": r["created_at"],
        "payload": payload,
        "result": result,
        "matched_match_ids": matched_sorted,
    }


def query_trace(
    *,
    match_ids: Sequence[str] | None,
    page_token: str | None = None,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    db_path: str | None = None,
) -> dict[str, Any]:
    """执行一次追查页查询；首查与翻页共用本函数。"""
    raw_token = page_token or cursor
    selected = normalize_match_ids(match_ids)

    try:
        limit = int(limit)
    except (TypeError, ValueError):
        raise TraceError(422, "VALIDATION_ERROR", "limit 必须是整数")
    if limit < 1:
        raise TraceError(422, "VALIDATION_ERROR", "limit 至少为 1")
    limit = min(limit, MAX_LIMIT)

    conn = db.connect(db_path)
    try:
        db.init_db(conn)
        meta = organize_trace_index(conn)
        secret = meta["secret"]

        # 所有一致性读取放在一个 WAL 读事务里：首查的 epoch/as_of 与各页查询
        # 看到同一份快照，并发清空/重载不会让单次页查询跨世代。
        conn.execute("BEGIN")
        try:
            current_epoch = _meta_get(conn, META_EPOCH) or meta["epoch"]

            if raw_token:
                claims = decode_page_token(raw_token, secret)
                token_matches = normalize_match_ids(claims["m"]) or []
                if selected is not None and selected != token_matches:
                    raise TraceError(
                        400, "TRACE_QUERY_MISMATCH",
                        "翻页必须沿用首查选定的场次；如要更换场次请不带页标记重新首查。",
                        {"token_match_ids": token_matches, "request_match_ids": selected},
                    )
                selected = token_matches
                if claims["ep"] != current_epoch:
                    raise TraceError(
                        409, "TRACE_PAGE_STALE",
                        "赛程已清空或重载（入账序号可能已从 1 重用），旧分页标记已退回失效；"
                        "请沿用首查选定的场次重新查询（重查），不要再翻旧页标记。",
                        {"reason": "generation_changed",
                         "token_epoch": claims["ep"], "current_epoch": current_epoch,
                         "as_of_seq": claims["as"]},
                    )
                as_of = int(claims["as"])
                upper_cursor = int(claims["c"])  # 严格小于该序号
            else:
                if not selected:
                    raise TraceError(
                        400, "TRACE_MATCHES_REQUIRED",
                        "首查必须通过 match_ids 指定至少一个场次，例如 "
                        "/api/events/trace?match_ids=m1&match_ids=m7",
                    )
                if len(selected) > MAX_MATCH_IDS:
                    raise TraceError(
                        400, "TRACE_TOO_MANY_MATCHES",
                        f"单次追查至多 {MAX_MATCH_IDS} 个场次",
                        {"count": len(selected)},
                    )
                as_of = int(conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events")
                            .fetchone()[0])
                upper_cursor = None

            rank = {mid: i for i, mid in enumerate(selected)}
            placeholders = ",".join("?" * len(selected))

            total = int(conn.execute(
                f"SELECT COUNT(DISTINCT i.event_seq) FROM event_match_index i "
                f"WHERE i.match_id IN ({placeholders}) AND i.event_seq <= ?",
                [*selected, as_of],
            ).fetchone()[0])

            # 1) 只走派生索引取本页事件序号（倒序键集分页，多场命中 DISTINCT 去重）
            seq_sql = (
                f"SELECT DISTINCT i.event_seq AS seq FROM event_match_index i "
                f"WHERE i.match_id IN ({placeholders}) AND i.event_seq <= ?"
            )
            seq_params: list[Any] = [*selected, as_of]
            if upper_cursor is not None:
                seq_sql += " AND i.event_seq < ?"
                seq_params.append(upper_cursor)
            seq_sql += " ORDER BY i.event_seq DESC LIMIT ?"
            seq_params.append(limit + 1)
            seq_rows = conn.execute(seq_sql, seq_params).fetchall()

            has_more = len(seq_rows) > limit
            page_seqs = [int(r["seq"]) for r in seq_rows[:limit]]

            events: list[dict[str, Any]] = []
            if page_seqs:
                qmarks = ",".join("?" * len(page_seqs))
                ev_rows = conn.execute(
                    f"SELECT seq, type, created_at, payload, result FROM events "
                    f"WHERE seq IN ({qmarks})",
                    page_seqs,
                ).fetchall()
                ev_by_seq = {int(r["seq"]): r for r in ev_rows}

                hit_rows = conn.execute(
                    f"SELECT event_seq, match_id FROM event_match_index "
                    f"WHERE event_seq IN ({qmarks}) AND match_id IN ({placeholders})",
                    [*page_seqs, *selected],
                ).fetchall()
                hits: dict[int, list[str]] = {}
                for hr in hit_rows:
                    hits.setdefault(int(hr["event_seq"]), []).append(hr["match_id"])

                for seq in page_seqs:  # 按索引给出的倒序组装，避免再排序
                    er = ev_by_seq.get(seq)
                    if er is None:
                        continue  # 极端情况下事件被外部删除；索引孤儿已在整理时清理
                    events.append(_event_view(er, hits.get(seq, []), rank))

            next_token = None
            if has_more and events:
                next_token = encode_page_token(
                    epoch=current_epoch, match_ids=selected, as_of_seq=as_of,
                    cursor_seq=int(events[-1]["seq"]), secret=secret,
                )

            conn.execute("COMMIT")
        except TraceError:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise

        return {
            "mode": "match_trace",
            "query": {
                "match_ids": selected,
                "as_of_seq": as_of,
                "epoch": current_epoch,
                "page_size": limit,
            },
            "pagination": {
                "limit": limit,
                "returned": len(events),
                "total": total,
                "has_more": has_more,
                "next_page_token": next_token,
                # 兼容别名：部分调用方习惯 cursor 命名
                "next_cursor": next_token,
            },
            "events": events,
        }
    finally:
        conn.close()
