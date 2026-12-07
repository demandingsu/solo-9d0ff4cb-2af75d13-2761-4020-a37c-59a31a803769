"""场次追查（GET /api/events/trace 与 /api/events?match_ids=）测试。

覆盖需求要点：
* 登记日志按登记场次、换队/退回日志按整批场次命中；一条事件命中多场只列一次；
* seq 倒序 + 签名页标记键集分页，后续页沿用首查场次与 as_of 入账范围；
* 翻页期间新入账不渗入旧页，新首查才看得到；
* 清空/重载（含序号重用）后旧页标记 409 TRACE_PAGE_STALE，重查可用；
* 旧版 SQLite（无 event_match_index）直接可用，首次整理回填且之后走索引；
* 原来的 /api/events 最近事件查询行为不变。
"""
from __future__ import annotations

import json
import sqlite3

import pytest

from app import seed, service, trace


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def _register_m1_payload(table: dict) -> dict:
    m = next(m for m in table["matches"] if m["match_id"] == "m1")
    return {"match_id": "m1", "home_team_id": m["home_team_id"],
            "away_team_id": m["away_team_id"],
            "home_short": m["home_short"], "away_short": m["away_short"]}


def _walk_all_pages(client, first_params: dict, page_size: int | None = None):
    """首查 + 沿 next_page_token 走完，返回每页原始信封。"""
    params = dict(first_params)
    if page_size is not None:
        params["limit"] = page_size
    pages = []
    r = client.get("/api/events/trace", params=params)
    assert r.status_code == 200, r.text
    body = r.json()
    pages.append(body)
    token = body["pagination"]["next_page_token"]
    while token:
        next_params = {"page_token": token}
        if page_size is not None:
            next_params["limit"] = page_size
        r = client.get("/api/events/trace", params=next_params)
        assert r.status_code == 200, r.text
        body = r.json()
        pages.append(body)
        token = body["pagination"]["next_page_token"]
    return pages


def _small_world_setup() -> dict:
    """4 队、1 场 m1，简称互不相同，任意配对都可行。"""
    return {
        "competition_name": "追查分页小赛",
        "teams": [
            {"id": "ta", "name": "甲队", "aliases": ["甲"]},
            {"id": "tb", "name": "乙队", "aliases": ["乙"]},
            {"id": "tc", "name": "丙队", "aliases": ["丙"]},
            {"id": "td", "name": "丁队", "aliases": ["丁"]},
        ],
        "matches": [{"id": "m1", "home_team_id": "ta", "away_team_id": "tb"}],
    }


_PAIRS = [
    ("ta", "tc"), ("ta", "td"), ("tb", "tc"), ("tb", "td"),
    ("tc", "td"), ("ta", "tb"), ("ta", "tc"), ("ta", "td"),
    ("tb", "tc"), ("tb", "td"), ("tc", "td"), ("ta", "tb"),
]


def _swap_m1(h: str, a: str) -> dict:
    return {"reason": f"m1 换队 {h} vs {a}",
            "changes": [{"match_id": "m1", "home_team_id": h, "away_team_id": a}]}


# --------------------------------------------------------------------------- #
# 命中规则 / 去重 / 退回批次
# --------------------------------------------------------------------------- #

def test_trace_register_and_swap_batch_rules_and_dedup(client):
    assert client.post("/api/demo/seed", json={}).status_code == 200
    table = client.get("/api/table").json()
    assert client.post("/api/register", json=_register_m1_payload(table)).status_code == 200

    # 跨场批次：整批 5 场（m2/m3/m4/m7/m8）
    r = client.post("/api/demo/cross-swap")
    assert r.status_code == 200, r.text
    cross_seq = r.json()["event_seq"]

    # m1 已登记 -> race-swap 整批退回（swap_rejected 仍按 m1 整批入索引）
    r = client.post("/api/demo/race-swap")
    assert r.status_code == 409 and r.json()["error"]["code"] == "SWAP_TARGET_SCREENED"
    rej_seq = client.get("/api/events", params={"limit": 50}).json()["events"][0]["seq"]

    # 选 m1,m7：倒序应为 退回批次(rej) > 跨场批次(cross) > 登记(m1)
    r = client.get("/api/events/trace", params={"match_ids": ["m1", "m7"], "limit": 20})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "match_trace"
    seqs = [e["seq"] for e in body["events"]]
    assert seqs == sorted(seqs, reverse=True)
    assert set(seqs) == {rej_seq, cross_seq} | {
        e["seq"] for e in client.get("/api/events", params={"limit": 50}).json()["events"]
        if e["type"] == "register" and e["payload"]["match_id"] == "m1"
    }
    by_seq = {e["seq"]: e for e in body["events"]}
    assert by_seq[rej_seq]["type"] == "swap_rejected"
    assert by_seq[rej_seq]["matched_match_ids"] == ["m1"]
    # 退回事件保留提交的整批 payload（race 批次只有 m1，但字段完整）
    assert by_seq[rej_seq]["payload"]["changes"][0]["match_id"] == "m1"
    assert by_seq[rej_seq]["result"]["code"] == "SWAP_TARGET_SCREENED"
    assert by_seq[cross_seq]["type"] == "swap"
    assert by_seq[cross_seq]["matched_match_ids"] == ["m7"]
    # 跨场批次的完整 5 场清单仍在日志里（不只命中场）
    assert {c["match_id"] for c in by_seq[cross_seq]["payload"]["changes"]} == \
        {"m2", "m3", "m4", "m7", "m8"}

    # 同一条跨场事件同时命中 m2 与 m7：只列一次，命中列表含两场且按选场顺序
    r = client.get("/api/events/trace", params={"match_ids": ["m2", "m7"]})
    assert r.status_code == 200
    b2 = r.json()
    assert b2["pagination"]["total"] == 1
    assert len(b2["events"]) == 1
    assert b2["events"][0]["seq"] == cross_seq
    assert b2["events"][0]["matched_match_ids"] == ["m2", "m7"]

    # 逗号分隔参数等价
    r = client.get("/api/events/trace", params={"match_ids": "m2,m7"})
    assert r.status_code == 200
    assert [e["seq"] for e in r.json()["events"]] == [cross_seq]


def test_trace_infeasible_rejected_batch_is_indexed_by_full_batch(client):
    assert client.post("/api/demo/seed", json={"scenario": "infeasible"}).status_code == 200
    r = client.post("/api/swaps", json=seed.INFEASIBLE_SWAP)
    assert r.status_code == 409 and r.json()["error"]["code"] == "SWAP_INFEASIBLE"

    r = client.get("/api/events/trace", params={"match_ids": "m2"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["pagination"]["total"] == 1
    ev = body["events"][0]
    assert ev["type"] == "swap_rejected"
    assert ev["result"]["code"] == "SWAP_INFEASIBLE"
    assert ev["matched_match_ids"] == ["m2"]
    assert ev["payload"]["changes"] == seed.INFEASIBLE_SWAP["changes"]

    # m1 不在该批次内 -> 查不到这条退回
    r = client.get("/api/events/trace", params={"match_ids": "m1"})
    assert r.json()["pagination"]["total"] == 0
    assert r.json()["events"] == []


def test_trace_via_legacy_events_endpoint_with_match_ids(client):
    client.post("/api/demo/seed", json={})
    client.post("/api/demo/cross-swap")
    r = client.get("/api/events", params={"match_ids": "m2,m7"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mode"] == "match_trace"
    assert len(body["events"]) == 1
    assert body["events"][0]["matched_match_ids"] == ["m2", "m7"]


def test_original_recent_events_query_unchanged(client):
    client.post("/api/demo/seed", json={})
    client.post("/api/demo/cross-swap")
    r = client.get("/api/events")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"events"}  # 旧信封，不混入追查字段
    seqs = [e["seq"] for e in body["events"]]
    assert seqs == sorted(seqs, reverse=True)
    assert all(set(e.keys()) >= {"seq", "type", "created_at", "payload", "result"}
               for e in body["events"])
    # limit 仍生效
    r = client.get("/api/events", params={"limit": 1})
    assert len(r.json()["events"]) == 1


# --------------------------------------------------------------------------- #
# 分页 / 快照
# --------------------------------------------------------------------------- #

def test_trace_keyset_pagination_walk_no_duplicates(client):
    assert client.post("/api/setup", json=_small_world_setup()).status_code == 200
    setup_seq = client.get("/api/events", params={"limit": 1}).json()["events"][0]["seq"]
    for h, a in _PAIRS:
        assert client.post("/api/swaps", json=_swap_m1(h, a)).status_code == 200

    pages = _walk_all_pages(client, {"match_ids": "m1"}, page_size=5)
    assert [p["pagination"]["returned"] for p in pages] == [5, 5, 2]
    assert all(p["pagination"]["limit"] == 5 for p in pages)
    returned = [e["seq"] for p in pages for e in p["events"]]
    assert len(returned) == 12
    assert len(set(returned)) == 12  # 跨页无重复
    assert returned == sorted(returned, reverse=True)  # 全局倒序
    assert set(returned) == {setup_seq + 1 + i for i in range(12)}
    # 页标记链与 has_more
    assert pages[0]["pagination"]["has_more"] is True
    assert pages[-1]["pagination"]["has_more"] is False
    assert pages[-1]["pagination"]["next_page_token"] is None
    # 每页回显的选场与 as_of 始终是首查范围
    as_of = pages[0]["query"]["as_of_seq"]
    assert all(p["query"]["match_ids"] == ["m1"] for p in pages)
    assert all(p["query"]["as_of_seq"] == as_of for p in pages)
    assert as_of == setup_seq + 12


def test_trace_paging_snapshot_excludes_events_committed_mid_paging(client):
    assert client.post("/api/setup", json=_small_world_setup()).status_code == 200
    for h, a in _PAIRS:
        client.post("/api/swaps", json=_swap_m1(h, a))

    # 首查只取第一页（5 条），记录首查上界与页标记
    r = client.get("/api/events/trace", params={"match_ids": "m1", "limit": 5})
    first = r.json()
    as_of = first["query"]["as_of_seq"]
    assert first["pagination"]["total"] == 12
    token = first["pagination"]["next_page_token"]
    assert token

    # 翻页期间又有 3 笔换队入账（序号 > as_of）
    for h, a in [("ta", "tb"), ("tc", "ta"), ("td", "tb")]:
        rr = client.post("/api/swaps", json=_swap_m1(h, a))
        assert rr.status_code == 200

    # 用旧标记按同样页大小走完后续页：只能看到首查范围内的原 12 条
    seen = [e["seq"] for e in first["events"]]
    cur = token
    while cur:
        rr = client.get("/api/events/trace", params={"page_token": cur, "limit": 5})
        assert rr.status_code == 200, rr.text
        page = rr.json()
        seen.extend(e["seq"] for e in page["events"])
        cur = page["pagination"]["next_page_token"]
    assert len(seen) == 12 and len(set(seen)) == 12
    assert max(seen) <= as_of
    assert seen == sorted(seen, reverse=True)

    # 新首查才看得到翻页期间新入账的 3 条（共 15），且最新一条在最前
    r = client.get("/api/events/trace", params={"match_ids": "m1", "limit": 100})
    fresh = r.json()
    assert fresh["pagination"]["total"] == 15
    assert [e["seq"] for e in fresh["events"]][:3] == sorted(
        (e["seq"] for e in fresh["events"]), reverse=True)[:3]
    assert max(e["seq"] for e in fresh["events"]) > as_of


def test_trace_token_cannot_change_selection(client):
    client.post("/api/demo/seed", json={})
    client.post("/api/demo/cross-swap")
    r = client.get("/api/events/trace", params={"match_ids": ["m2", "m7"], "limit": 1})
    # 只有 1 条命中 -> 没有 next token；构造多事件场景
    client.post("/api/register", json=_register_m1_payload(
        client.get("/api/table").json()))
    client.post("/api/demo/race-swap")
    r = client.get("/api/events/trace", params={"match_ids": ["m1", "m7"], "limit": 1})
    token = r.json()["pagination"]["next_page_token"]
    assert token
    r = client.get("/api/events/trace",
                   params={"page_token": token, "match_ids": "m1"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "TRACE_QUERY_MISMATCH"


# --------------------------------------------------------------------------- #
# 清空 / 重载后的页标记失效（含序号重用）
# --------------------------------------------------------------------------- #

def test_stale_token_after_reset_and_reload_with_seq_reuse(client):
    client.post("/api/demo/seed", json={})
    table = client.get("/api/table").json()
    client.post("/api/register", json=_register_m1_payload(table))   # seq 2
    client.post("/api/demo/race-swap")                              # seq 3 退回
    client.post("/api/demo/cross-swap")                             # seq 4 跨场

    r = client.get("/api/events/trace",
                   params={"match_ids": ["m1", "m7"], "limit": 2})
    first = r.json()
    assert first["pagination"]["returned"] == 2 and first["pagination"]["has_more"]
    old_token = first["pagination"]["next_page_token"]
    old_epoch = first["query"]["epoch"]

    # 赛程清空：世代轮换
    assert client.post("/api/demo/reset").status_code == 200
    r = client.get("/api/events/trace", params={"page_token": old_token})
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "TRACE_PAGE_STALE"
    assert "重查" in err["message"]
    assert err["details"]["reason"] == "generation_changed"
    assert err["details"]["token_epoch"] == old_epoch

    # 清空后新首查可用，结果为空
    r = client.get("/api/events/trace", params={"match_ids": "m1"})
    assert r.status_code == 200 and r.json()["events"] == []

    # 重载演示赛程：events 清空且 sqlite_sequence 重置 -> seq 从 1 重用
    assert client.post("/api/demo/seed", json={}).status_code == 200
    r = client.post("/api/demo/cross-swap")
    assert r.status_code == 200
    new_cross_seq = r.json()["event_seq"]
    assert new_cross_seq == 2  # seed=1, cross=2，序号确实重用

    # 旧标记即使面对相同序号也必须仍被拒
    r = client.get("/api/events/trace", params={"page_token": old_token})
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRACE_PAGE_STALE"

    # 重新首查：新世代下 m1,m7 能查到新的跨场事件（seq=2）
    r = client.get("/api/events/trace", params={"match_ids": ["m1", "m7"]})
    body = r.json()
    assert r.status_code == 200
    assert [e["seq"] for e in body["events"]] == [2]
    assert body["events"][0]["matched_match_ids"] == ["m7"]


def test_stale_token_via_compat_events_endpoint(client):
    client.post("/api/demo/seed", json={})
    client.post("/api/register", json=_register_m1_payload(client.get("/api/table").json()))
    client.post("/api/demo/race-swap")
    client.post("/api/demo/cross-swap")
    token = client.get("/api/events/trace",
                       params={"match_ids": ["m1", "m7"], "limit": 1}).json()["pagination"]
    # limit=1 且 3 条命中 -> 有下一页标记
    token = token["next_page_token"]
    assert token
    client.post("/api/demo/reset")
    r = client.get("/api/events", params={"page_token": token})
    assert r.status_code == 409 and r.json()["error"]["code"] == "TRACE_PAGE_STALE"


# --------------------------------------------------------------------------- #
# 参数校验 / 文档
# --------------------------------------------------------------------------- #

def test_trace_parameter_validation(client):
    r = client.get("/api/events/trace")
    assert r.status_code == 400 and r.json()["error"]["code"] == "TRACE_MATCHES_REQUIRED"

    r = client.get("/api/events/trace", params={"page_token": "not-a-valid-token"})
    assert r.status_code == 400 and r.json()["error"]["code"] == "TRACE_TOKEN_INVALID"

    r = client.get("/api/events/trace", params={"match_ids": "m1", "limit": 0})
    assert r.status_code == 422

    params = [("match_ids", f"m{i}") for i in range(51)]
    r = client.get("/api/events/trace", params=params)
    assert r.status_code == 400 and r.json()["error"]["code"] == "TRACE_TOO_MANY_MATCHES"


def test_docs_and_home_expose_trace(client):
    spec = client.get("/openapi.json").json()
    assert "/api/events/trace" in spec["paths"]
    assert "/api/events" in spec["paths"]
    html = client.get("/").text
    assert "场次追查" in html and "traceFirst" in html
    assert client.get("/docs").status_code == 200


# --------------------------------------------------------------------------- #
# 旧 SQLite 数据直接可用：无索引表的旧库首次整理回填
# --------------------------------------------------------------------------- #

LEGACY_SCHEMA = """
CREATE TABLE events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (datetime('now')),
    payload     TEXT NOT NULL,
    result      TEXT
);
CREATE TABLE meta (
    key         TEXT PRIMARY KEY,
    value       TEXT NOT NULL
);
"""


def _plant_legacy_db(path: str) -> None:
    """模拟上一版本（无 event_match_index、无 trace meta）的 SQLite 库。"""
    conn = sqlite3.connect(path)
    try:
        conn.executescript(LEGACY_SCHEMA)
        events = [
            ("seed",
             {"competition_name": "旧版演示赛", "team_count": 14, "match_count": 11},
             {"explored_nodes": 42}),
            ("swap",
             seed.cross_swap(),
             {"accepted": True, "changed_matches": ["m2", "m3", "m4", "m7", "m8"],
              "renamed_count": 1}),
            ("register",
             _register_m1_payload_from_seed(),
             {"approved": True, "locked_team_ids": ["t_qf", "t_my"]}),
            ("swap_rejected",
             seed.race_swap(),
             {"code": "SWAP_TARGET_SCREENED",
              "screened": [{"match_id": "m1", "registered_at": "2026-12-07T10:00:00+00:00"}]}),
        ]
        for typ, payload, result in events:
            conn.execute(
                "INSERT INTO events(type, payload, result) VALUES (?,?,?)",
                (typ, json.dumps(payload, ensure_ascii=False),
                 json.dumps(result, ensure_ascii=False)),
            )
        conn.commit()
    finally:
        conn.close()


def _register_m1_payload_from_seed() -> dict:
    m1 = next(m for m in seed.CANONICAL_SETUP["matches"] if m["id"] == "m1")
    return {"match_id": m1["id"], "home_team_id": m1["home_team_id"],
            "away_team_id": m1["away_team_id"], "home_short": "清风",
            "away_short": "明月"}


def test_legacy_sqlite_db_backfilled_on_first_trace(tmp_path):
    db_file = tmp_path / "legacy.db"
    _plant_legacy_db(str(db_file))

    # 旧库没有索引表
    raw = sqlite3.connect(str(db_file))
    try:
        tables = {r[0] for r in raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert "event_match_index" not in tables
    finally:
        raw.close()

    # 首次追查：触发一次性整理
    body = service.trace_events(match_ids=["m1", "m7"], limit=20,
                                db_path=str(db_file))
    assert body["pagination"]["total"] == 3
    assert [e["seq"] for e in body["events"]] == [4, 3, 2]  # 退回 > 登记 > 跨场
    by_seq = {e["seq"]: e for e in body["events"]}
    assert by_seq[4]["matched_match_ids"] == ["m1"]
    assert by_seq[3]["type"] == "register" and by_seq[3]["matched_match_ids"] == ["m1"]
    assert by_seq[2]["matched_match_ids"] == ["m7"]

    # 索引与 meta 已落库
    raw = sqlite3.connect(str(db_file))
    raw.row_factory = sqlite3.Row
    try:
        idx_rows = raw.execute(
            "SELECT event_seq, match_id, match_role FROM event_match_index "
            "ORDER BY event_seq, match_id").fetchall()
        pairs = {(r["event_seq"], r["match_id"], r["match_role"]) for r in idx_rows}
        assert (2, "m2", "swap_batch") in pairs
        assert (2, "m7", "swap_batch") in pairs
        assert (2, "m8", "swap_batch") in pairs
        assert (3, "m1", "register") in pairs
        assert (4, "m1", "swap_batch") in pairs
        version = raw.execute("SELECT value FROM meta WHERE key='trace_index_version'").fetchone()
        assert version and version["value"] == trace.INDEX_VERSION
        epoch = raw.execute("SELECT value FROM meta WHERE key='trace_epoch'").fetchone()
        assert epoch and epoch["value"]
        # 分页主查询走索引（不扫描 events.payload）
        plan = raw.execute(
            "EXPLAIN QUERY PLAN SELECT DISTINCT event_seq FROM event_match_index "
            "WHERE match_id IN ('m1','m7') AND event_seq <= 4 "
            "ORDER BY event_seq DESC LIMIT 21").fetchall()
        plan_text = " | ".join(r[3] for r in plan)
        assert "event_match_index" in plan_text
        assert "idx_ematch_match_seq" in plan_text
    finally:
        raw.close()

    # 第二次追查走“已整理”路径，结果完全一致且不报错
    body2 = service.trace_events(match_ids=["m1", "m7"], limit=20,
                                 db_path=str(db_file))
    assert [e["seq"] for e in body2["events"]] == [4, 3, 2]
    # 原样最近事件查询对旧库同样可用
    recent = service.list_events(limit=50, db_path=str(db_file))
    assert [e["seq"] for e in recent] == [4, 3, 2, 1]
