#!/usr/bin/env python3
"""场次追查（/api/events/trace）HTTP 端到端自测。

与 Dockerfile 同一条启动命令（python -m uvicorn app.main:app）起真实服务，
分两阶段：

A. 旧 SQLite 数据直接可用：手工构造“上一版本”库（只有 events/meta，无
   event_match_index），播种 300+ 条历史日志；服务启动/首次追查时一次性整理
   回填索引，随后走索引倒序分页走完 302 条 m1 命中，核验去重、顺序、页标记链、
   EXPLAIN 计划与耗时。
B. 新库完整剧情，重点自测题目点名的三件事：
   1) 整批退回：已上屏 m1 的 race-swap 退回、以及“含已上屏场 + 另一未上屏场”
      的多场批次被退回，都按整批场次可追查；跨场批次命中多场只列一次；
   2) 翻页期间新入账：首查固定 as_of 与页标记，翻页途中新增 3 笔，旧页仍只
      含首查范围的 12 条，新首查才见 15 条；
   3) 重载：seed 重载 / reset 清空后旧页标记 409 TRACE_PAGE_STALE；seq 从 1
      重用也不复活旧标记；重新首查恢复正常。

输出同时写入 docs/trace_check_transcript.txt；服务日志 docs/trace_check_uvicorn.log。
用法：.venv/bin/python scripts/trace_check.py
"""
from __future__ import annotations

import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
DOCS.mkdir(exist_ok=True)
TRANSCRIPT = DOCS / "trace_check_transcript.txt"
SERVER_LOG = DOCS / "trace_check_uvicorn.log"

_lines: list[str] = []
_failures: list[str] = []


def log(msg: str = "") -> None:
    print(msg, flush=True)
    _lines.append(str(msg))


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    log(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
    if not cond:
        _failures.append(f"{name}: {detail}")


def free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def start_server(db_path: Path, port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["DEBATE_DB"] = str(db_path)
    env["AUTO_SEED"] = "0"
    env["PYTHONPATH"] = str(ROOT)
    log_f = open(SERVER_LOG, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    deadline = time.time() + 45
    last_err = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"uvicorn 提前退出，见 {SERVER_LOG}")
        try:
            r = httpx.get(base + "/healthz", timeout=2)
            if r.status_code == 200:
                return proc
        except Exception as e:  # noqa: BLE001
            last_err = e
            time.sleep(0.4)
    raise RuntimeError(f"服务未就绪: {last_err}; 日志 {SERVER_LOG}")


def stop_server(proc: subprocess.Popen | None) -> None:
    if proc and proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


def m1_payload(table: dict) -> dict:
    m = next(m for m in table["matches"] if m["match_id"] == "m1")
    return {"match_id": "m1", "home_team_id": m["home_team_id"],
            "away_team_id": m["away_team_id"],
            "home_short": m["home_short"], "away_short": m["away_short"]}


def walk_trace(cli: httpx.Client, **params) -> tuple[list[dict], list[dict], float]:
    """沿页标记走完，返回 (全部事件, 各页信封, 各页耗时ms)。"""
    pages: list[dict] = []
    timings: list[float] = []
    q = dict(params)
    while True:
        t0 = time.perf_counter()
        r = cli.get("/api/events/trace", params=q)
        timings.append((time.perf_counter() - t0) * 1000)
        assert r.status_code == 200, r.text
        body = r.json()
        pages.append(body)
        token = body["pagination"]["next_page_token"]
        if not token:
            return [e for p in pages for e in p["events"]], pages, timings
        q = {"page_token": token, "limit": q.get("limit", 20)}


# --------------------------------------------------------------------------- #
# 阶段 A：旧库回填 + 大规模索引分页
# --------------------------------------------------------------------------- #

LEGACY_SCHEMA = """
CREATE TABLE events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    payload TEXT NOT NULL,
    result TEXT
);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def plant_legacy_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(LEGACY_SCHEMA)
        seed_payload = {"competition_name": "旧版演示赛", "team_count": 14, "match_count": 11}
        cross_payload = {
            "reason": "旧版跨场批次",
            "changes": [
                {"match_id": "m2", "home_team_id": "t_ch", "away_team_id": "t_xb"},
                {"match_id": "m3", "home_team_id": "t_ql", "away_team_id": "t_hm"},
                {"match_id": "m4", "home_team_id": "t_qz", "away_team_id": "t_zf"},
                {"match_id": "m7", "home_team_id": "t_xf1", "away_team_id": "t_xf2"},
                {"match_id": "m8", "home_team_id": "t_bh", "away_team_id": "t_hm"},
            ],
        }
        register_payload = {"match_id": "m1", "home_team_id": "t_qf",
                             "away_team_id": "t_my", "home_short": "清风",
                             "away_short": "明月"}
        rejected_payload = {"reason": "旧版撞登记批次",
                            "changes": [{"match_id": "m1", "home_team_id": "t_qf",
                                          "away_team_id": "t_bh"}]}
        conn.execute("INSERT INTO events(type,payload,result) VALUES(?,?,?)",
                     ("seed", json.dumps(seed_payload, ensure_ascii=False), "{}"))
        conn.execute("INSERT INTO events(type,payload,result) VALUES(?,?,?)",
                     ("swap", json.dumps(cross_payload, ensure_ascii=False),
                      json.dumps({"accepted": True, "renamed_count": 1}, ensure_ascii=False)))
        conn.execute("INSERT INTO events(type,payload,result) VALUES(?,?,?)",
                     ("register", json.dumps(register_payload, ensure_ascii=False), "{}"))
        conn.execute("INSERT INTO events(type,payload,result) VALUES(?,?,?)",
                     ("swap_rejected", json.dumps(rejected_payload, ensure_ascii=False),
                      json.dumps({"code": "SWAP_TARGET_SCREENED"}, ensure_ascii=False)))
        # 300 条历史 m1 单场换队日志（旧库中常见的批量操作痕迹）
        for i in range(300):
            p = {"reason": f"历史 m1 调整 #{i}",
                 "changes": [{"match_id": "m1",
                              "home_team_id": "ta" if i % 2 == 0 else "tb",
                              "away_team_id": "tb" if i % 2 == 0 else "ta"}]}
            conn.execute("INSERT INTO events(type,payload,result) VALUES(?,?,?)",
                         ("swap", json.dumps(p, ensure_ascii=False),
                          json.dumps({"accepted": True})))
        conn.commit()
    finally:
        conn.close()


def phase_a_legacy(work: Path) -> bool:
    log("\n" + "#" * 78)
    log("# 阶段 A：旧 SQLite 库（无追查索引）直接可用 + 首次整理回填 + 索引分页")
    log("#" * 78)
    legacy_db = work / "legacy.db"
    plant_legacy_db(legacy_db)
    raw = sqlite3.connect(str(legacy_db))
    before_tables = {r[0] for r in raw.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    raw.close()
    check("旧库确无 event_match_index 表", "event_match_index" not in before_tables,
          str(sorted(before_tables)))
    n_events = 304

    port = free_port()
    proc = start_server(legacy_db, port)
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base, timeout=30) as cli:
            check("healthz", cli.get("/healthz").status_code == 200)

            r = cli.get("/api/events/trace", params={"match_ids": "m7"})
            check("旧库首查 m7 -> 200", r.status_code == 200, r.text[:300])
            b = r.json()
            check("旧库 m7 仅命中跨场批次 seq=2",
                  b["pagination"]["total"] == 1 and [e["seq"] for e in b["events"]] == [2],
                  json.dumps(b.get("pagination"), ensure_ascii=False))

            events, pages, timings = walk_trace(cli, match_ids="m1", limit=20)
            seqs = [e["seq"] for e in events]
            check(f"旧库 m1 翻完全部页命中 {len(seqs)} 条（期望 302）", len(seqs) == 302,
                  f"got {len(seqs)}")
            check("跨页无重复且全局 seq 倒序",
                  len(set(seqs)) == 302 and seqs == sorted(seqs, reverse=True),
                  f"first={seqs[:3]} last={seqs[-3:]}")
            check("首条为最新历史日志 seq=304、末条为登记 seq=3",
                  seqs[0] == 304 and seqs[-1] == 3, f"first={seqs[0]} last={seqs[-1]}")
            check("页数=16（15×20+2）且末页 has_more=false",
                  len(pages) == 16 and pages[-1]["pagination"]["has_more"] is False,
                  f"pages={len(pages)}")
            log(f"  分页请求耗时：avg={sum(timings)/len(timings):.2f}ms "
                f"max={max(timings):.2f}ms（{len(timings)} 页，全部走索引）")
            check("每页查询耗时 < 200ms", max(timings) < 200, f"max={max(timings):.1f}ms")

            r = cli.get("/api/events", params={"limit": 3})
            check("原 /api/events 最近查询对旧库照常",
                  r.status_code == 200 and len(r.json()["events"]) == 3
                  and r.json()["events"][0]["seq"] == 304, r.text[:200])

        # 直接核验整理结果与执行计划
        raw = sqlite3.connect(str(legacy_db))
        raw.row_factory = sqlite3.Row
        try:
            idx_count = raw.execute("SELECT COUNT(*) FROM event_match_index").fetchone()[0]
            m1_rows = raw.execute(
                "SELECT COUNT(*) FROM event_match_index WHERE match_id='m1'").fetchone()[0]
            version = raw.execute(
                "SELECT value FROM meta WHERE key='trace_index_version'").fetchone()
            epoch = raw.execute("SELECT value FROM meta WHERE key='trace_epoch'").fetchone()
            check("索引已回填且 m1 关联 302 行", idx_count >= 302 and m1_rows == 302,
                  f"idx={idx_count} m1={m1_rows}")
            check("meta 标记整理版本=1 且世代存在",
                  bool(version and version["value"] == "1" and epoch and epoch["value"]))
            plan = raw.execute(
                "EXPLAIN QUERY PLAN SELECT DISTINCT event_seq FROM event_match_index "
                "WHERE match_id IN ('m1') AND event_seq <= 304 "
                "ORDER BY event_seq DESC LIMIT 21").fetchall()
            plan_text = " | ".join(r[3] for r in plan)
            log(f"  EXPLAIN QUERY PLAN: {plan_text}")
            check("分页计划使用 idx_ematch_match_seq 索引",
                  "idx_ematch_match_seq" in plan_text and "event_match_index" in plan_text,
                  plan_text)
        finally:
            raw.close()
    finally:
        stop_server(proc)
    return not _failures


# --------------------------------------------------------------------------- #
# 阶段 B：三项点名自测
# --------------------------------------------------------------------------- #

SMALL_SETUP = {
    "competition_name": "追查分页小赛",
    "teams": [
        {"id": "ta", "name": "甲队", "aliases": ["甲"]},
        {"id": "tb", "name": "乙队", "aliases": ["乙"]},
        {"id": "tc", "name": "丙队", "aliases": ["丙"]},
        {"id": "td", "name": "丁队", "aliases": ["丁"]},
    ],
    "matches": [{"id": "m1", "home_team_id": "ta", "away_team_id": "tb"}],
}
PAIRS = [("ta", "tc"), ("ta", "td"), ("tb", "tc"), ("tb", "td"),
         ("tc", "td"), ("ta", "tb"), ("ta", "tc"), ("ta", "td"),
         ("tb", "tc"), ("tb", "td"), ("tc", "td"), ("ta", "tb")]


def swap_m1(h: str, a: str) -> dict:
    return {"reason": f"m1 换队 {h} vs {a}",
            "changes": [{"match_id": "m1", "home_team_id": h, "away_team_id": a}]}


def phase_b_scenarios(work: Path) -> bool:
    log("\n" + "#" * 78)
    log("# 阶段 B：整批退回 / 翻页期间新入账 / 重载失效 三项自测（真实 HTTP）")
    log("#" * 78)
    db_path = work / "fresh.db"
    port = free_port()
    proc = start_server(db_path, port)
    base = f"http://127.0.0.1:{port}"
    try:
        with httpx.Client(base_url=base, timeout=30) as cli:
            check("/docs 可访问且 openapi 含追查路径",
                  cli.get("/docs").status_code == 200 and
                  "/api/events/trace" in cli.get("/openapi.json").json()["paths"])

            # ---- B1：整批退回（单场 + 多场批次）与同批多场去重 ----
            log("\n[B1] 载入 canonical -> 登记 m1 -> 跨场批次 -> 两类整批退回")
            r = cli.post("/api/demo/seed", json={})
            check("seed 200", r.status_code == 200, r.text[:200])
            table = cli.get("/api/table").json()
            r = cli.post("/api/register", json=m1_payload(table))
            check("登记 m1 放行", r.status_code == 200 and r.json()["approved"], r.text[:200])
            reg_seq = cli.get("/api/events", params={"limit": 1}).json()["events"][0]["seq"]

            r = cli.post("/api/demo/cross-swap")
            check("cross-swap 200（整批 5 场）", r.status_code == 200, r.text[:200])
            cross_seq = r.json()["event_seq"]

            r = cli.post("/api/demo/race-swap")
            check("race-swap 整批退回 409 SWAP_TARGET_SCREENED",
                  r.status_code == 409 and r.json()["error"]["code"] == "SWAP_TARGET_SCREENED")
            rej1_seq = cli.get("/api/events", params={"limit": 1}).json()["events"][0]["seq"]

            # 多场退回批次：m1（已上屏）+ m9（未上屏）在同一提交批次
            multi_reject = {"reason": "含已上屏 m1 与 m9 的多场批次（应整批退回）",
                            "changes": [
                                {"match_id": "m1", "home_team_id": "t_qf",
                                 "away_team_id": "t_my"},
                                {"match_id": "m9", "home_team_id": "t_xf1",
                                 "away_team_id": "t_zf"}]}
            r = cli.post("/api/swaps", json=multi_reject)
            check("多场批次含已上屏场 -> 409 整批退回",
                  r.status_code == 409 and r.json()["error"]["code"] == "SWAP_TARGET_SCREENED"
                  and any(s["match_id"] == "m1"
                          for s in r.json()["error"]["details"]["screened"]), r.text[:300])
            rej2_seq = cli.get("/api/events", params={"limit": 1}).json()["events"][0]["seq"]

            r = cli.get("/api/events/trace", params={"match_ids": ["m1", "m7"], "limit": 20})
            b = r.json()
            log("  trace m1,m7 -> " + json.dumps(
                [{"seq": e["seq"], "type": e["type"], "hit": e["matched_match_ids"],
                  "code": (e.get("result") or {}).get("code")} for e in b["events"]],
                ensure_ascii=False))
            check("m1,m7 命中 4 条（两次退回+跨场+登记）",
                  b["pagination"]["total"] == 4 and
                  [e["seq"] for e in b["events"]] == [rej2_seq, rej1_seq, cross_seq, reg_seq],
                  json.dumps([e["seq"] for e in b["events"]]))
            by_seq = {e["seq"]: e for e in b["events"]}
            check("单场退回日志按 m1 命中且保留整批 payload",
                  by_seq[rej1_seq]["type"] == "swap_rejected" and
                  by_seq[rej1_seq]["matched_match_ids"] == ["m1"] and
                  by_seq[rej1_seq]["payload"]["changes"][0]["match_id"] == "m1")
            check("多场退回日志在 m1,m7 页中按所选集合回显命中 m1，且 payload 含整批两场",
                  by_seq[rej2_seq]["matched_match_ids"] == ["m1"] and
                  {c["match_id"] for c in by_seq[rej2_seq]["payload"]["changes"]} ==
                  {"m1", "m9"})
            r9 = cli.get("/api/events/trace", params={"match_ids": ["m1", "m9"]})
            b9 = r9.json()
            seqs9 = [e["seq"] for e in b9["events"]]
            ev_rej2 = next((e for e in b9["events"] if e["seq"] == rej2_seq), None)
            check("选 m1,m9（并集）：多场退回事件命中两场且只列一次，"
                  "另含只命中 m1 的登记/单场退回",
                  b9["pagination"]["total"] == 3 and seqs9.count(rej2_seq) == 1 and
                  ev_rej2 is not None and ev_rej2["matched_match_ids"] == ["m1", "m9"],
                  json.dumps({"total": b9["pagination"]["total"], "seqs": seqs9},
                             ensure_ascii=False))

            r = cli.get("/api/events/trace", params={"match_ids": ["m2", "m7"]})
            b27 = r.json()
            check("选 m2,m7：跨场批次一条事件命中两场只列一次",
                  b27["pagination"]["total"] == 1 and
                  len(b27["events"]) == 1 and
                  b27["events"][0]["seq"] == cross_seq and
                  b27["events"][0]["matched_match_ids"] == ["m2", "m7"],
                  json.dumps(b27.get("events"), ensure_ascii=False)[:400])
            check("跨场日志 payload 仍是完整 5 场批次",
                  {c["match_id"] for c in b27["events"][0]["payload"]["changes"]} ==
                  {"m2", "m3", "m4", "m7", "m8"})

            r = cli.get("/api/events", params={"limit": 5})
            check("原最近事件查询 /api/events?limit=5 信封与倒序照常",
                  r.status_code == 200 and set(r.json().keys()) == {"events"}
                  and len(r.json()["events"]) == 5 and
                  [e["seq"] for e in r.json()["events"]] ==
                  sorted([e["seq"] for e in r.json()["events"]], reverse=True), r.text[:200])

            # ---- B2：翻页期间新入账 ----
            log("\n[B2] 整单替换为 4 队小赛 -> 12 笔 m1 换队；首查翻页途中再入 3 笔")
            r = cli.post("/api/setup", json=SMALL_SETUP)
            check("setup 小赛 200（赛程重载，世代轮换）", r.status_code == 200, r.text[:200])
            for h, a in PAIRS:
                rr = cli.post("/api/swaps", json=swap_m1(h, a))
                if rr.status_code != 200:
                    check("12 笔换队全部成功", False, rr.text[:200])
                    break
            else:
                check("12 笔 m1 换队全部入账", True)

            r = cli.get("/api/events/trace", params={"match_ids": "m1", "limit": 5})
            first = r.json()
            as_of = first["query"]["as_of_seq"]
            page1_seqs = [e["seq"] for e in first["events"]]
            token = first["pagination"]["next_page_token"]
            check("首查第 1 页 5 条且带页标记，as_of 固定",
                  len(page1_seqs) == 5 and token and first["pagination"]["total"] == 12,
                  f"page1={page1_seqs} as_of={as_of}")
            log(f"  首查 as_of_seq={as_of} 第1页 seq={page1_seqs}")

            for h, a in [("ta", "tb"), ("tc", "ta"), ("td", "tb")]:
                rr = cli.post("/api/swaps", json=swap_m1(h, a))
                check("翻页期间新换队入账 200", rr.status_code == 200, rr.text[:200])

            seen = list(page1_seqs)
            cur = token
            pages_n = 1
            while cur:
                rr = cli.get("/api/events/trace", params={"page_token": cur, "limit": 5})
                check("旧页标记翻页 200", rr.status_code == 200, rr.text[:200])
                page = rr.json()
                seen.extend(e["seq"] for e in page["events"])
                cur = page["pagination"]["next_page_token"]
                pages_n += 1
            check("旧标记走完共 3 页（5+5+2）", pages_n == 3, f"pages={pages_n}")
            check("旧页范围恰为首查时 12 条、无重复、全部 <= as_of",
                  len(seen) == 12 and len(set(seen)) == 12 and max(seen) <= as_of
                  and seen == sorted(seen, reverse=True),
                  f"seen={seen} as_of={as_of}")
            r = cli.get("/api/events/trace", params={"match_ids": "m1", "limit": 100})
            fresh = r.json()
            fresh_seqs = [e["seq"] for e in fresh["events"]]
            check("新首查可见翻页期间新入账：共 15 条且最新 seq > as_of",
                  fresh["pagination"]["total"] == 15 and max(fresh_seqs) > as_of
                  and fresh_seqs == sorted(fresh_seqs, reverse=True),
                  f"total={fresh['pagination']['total']} top={fresh_seqs[:4]} as_of={as_of}")

            # ---- B3：重载 / 清空后旧标记退回 + 序号重用 ----
            log("\n[B3] seed 重载与 reset 清空后旧页标记必须 409 TRACE_PAGE_STALE")
            r = cli.get("/api/events/trace", params={"match_ids": "m1", "limit": 4})
            small_token = r.json()["pagination"]["next_page_token"]
            check("小赛世界取得页标记", bool(small_token))

            r = cli.post("/api/demo/seed", json={})
            check("seed 重载 canonical 200", r.status_code == 200, r.text[:200])
            r = cli.post("/api/demo/cross-swap")
            new_cross_seq = r.json().get("event_seq")
            check("重载后序号从 1 重用：seed=1、cross=2", new_cross_seq == 2,
                  f"cross_seq={new_cross_seq}")

            r = cli.get("/api/events/trace", params={"page_token": small_token})
            err = r.json().get("error", {})
            check("重载后旧标记 -> 409 TRACE_PAGE_STALE 并提示重查",
                  r.status_code == 409 and err.get("code") == "TRACE_PAGE_STALE"
                  and "重查" in err.get("message", ""),
                  json.dumps(err, ensure_ascii=False)[:300])

            r = cli.get("/api/events/trace", params={"match_ids": ["m1", "m7"]})
            b = r.json()
            check("重载后重新首查正常：m7 命中新 cross seq=2",
                  r.status_code == 200 and [e["seq"] for e in b["events"]] == [2]
                  and b["events"][0]["matched_match_ids"] == ["m7"], r.text[:200])

            # 在新世界造一个带标记的页，再清空
            table = cli.get("/api/table").json()
            cli.post("/api/register", json=m1_payload(table))  # seq 3
            cli.post("/api/demo/race-swap")                    # seq 4 退回
            r = cli.get("/api/events/trace",
                        params={"match_ids": ["m1", "m7"], "limit": 2})
            can_token = r.json()["pagination"]["next_page_token"]
            check("canonical 新世界取得翻页标记", bool(can_token))
            r = cli.post("/api/demo/reset")
            check("reset 清空 200", r.status_code == 200, r.text[:200])
            r = cli.get("/api/events/trace", params={"page_token": can_token})
            err = r.json().get("error", {})
            check("清空后旧标记 -> 409 TRACE_PAGE_STALE",
                  r.status_code == 409 and err.get("code") == "TRACE_PAGE_STALE",
                  json.dumps(err, ensure_ascii=False)[:300])
            r = cli.get("/api/events/trace", params={"match_ids": "m1"})
            check("清空后重查返回空页（200）",
                  r.status_code == 200 and r.json()["pagination"]["total"] == 0
                  and r.json()["events"] == [])

            # ---- B4：参数错误与原查询 ----
            r = cli.get("/api/events/trace")
            check("无 match_ids/标记 -> 400 TRACE_MATCHES_REQUIRED",
                  r.status_code == 400 and r.json()["error"]["code"] == "TRACE_MATCHES_REQUIRED")
            r = cli.get("/api/events/trace", params={"page_token": "tampered.token"})
            check("非法页标记 -> 400 TRACE_TOKEN_INVALID",
                  r.status_code == 400 and r.json()["error"]["code"] == "TRACE_TOKEN_INVALID")
            r = cli.get("/api/events")
            check("原最近事件查询 /api/events 路由仍可用（清空后为空流信封）",
                  r.status_code == 200 and set(r.json().keys()) == {"events"}
                  and isinstance(r.json()["events"], list), r.text[:200])
    finally:
        stop_server(proc)
    return not _failures


def run() -> int:
    work = Path(tempfile.mkdtemp(prefix="debate-trace-check-"))
    log("=" * 78)
    log("辩论赛导播 · 场次追查（/api/events/trace）HTTP 自测")
    log(f"项目根: {ROOT}  Python: {sys.executable}")
    log(f"临时工作目录: {work}")
    log("=" * 78)

    ok_a = phase_a_legacy(work)
    ok_b = phase_b_scenarios(work)

    log("\n" + "=" * 78)
    if _failures:
        log(f"自测完成：{len(_failures)} 项失败")
        for f in _failures:
            log("  FAIL " + f)
        rc = 1
    else:
        log("自测完成：全部断言通过（旧库整理 / 整批退回 / 翻页快照 / 重载失效）")
        rc = 0
    log("=" * 78)
    TRANSCRIPT.write_text("\n".join(_lines) + "\n", encoding="utf-8")
    print(f"\n转录已写入 {TRANSCRIPT}", flush=True)
    return rc if (ok_a and ok_b) else 1


if __name__ == "__main__":
    raise SystemExit(run())
