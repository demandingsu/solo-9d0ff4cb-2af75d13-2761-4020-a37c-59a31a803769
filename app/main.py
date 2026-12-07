"""FastAPI 应用：辩论赛导播短队名表。

启动：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
交互演示：http://localhost:8000/docs （Swagger UI）
"""
from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import ValidationError

from . import db, seed, service, trace
from .config import AUTO_SEED, DB_PATH
from .models import RegisterIn, SeedIn, SetupIn, SwapIn


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 启动即确保 schema（含场次-事件索引）并对旧库做一次性整理回填，
    # 这样容器挂载旧 SQLite 卷时，首次追查前索引已就绪。
    conn = db.connect(DB_PATH)
    try:
        db.init_db(conn)
        trace.organize_trace_index(conn)
    finally:
        conn.close()
    if AUTO_SEED:
        conn = db.connect(DB_PATH)
        try:
            db.init_db(conn)
            count = conn.execute("SELECT COUNT(*) FROM teams").fetchone()[0]
        finally:
            conn.close()
        if count == 0:
            service.seed_canonical(DB_PATH)
    yield


app = FastAPI(
    title="辩论赛导播 · 短队名表服务",
    description=(
        "接收对阵与至多 16 支队伍（含候补，每队至多 3 个简称），排出跨场一致、"
        "同场不重名的队名表；上屏登记核验相符后锁定两队简称；临时换队可一次调整"
        "多场未上屏对阵，在保住锁定简称前提下最小化保留队改名数，排不出则整体退回。"
        "状态持久化于 SQLite，写事务以 BEGIN IMMEDIATE 线性化登记/换队并发。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(service.ApiError)
async def api_error_handler(request: Request, exc: service.ApiError):
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
    )


@app.exception_handler(ValidationError)
async def pydantic_error_handler(request: Request, exc: ValidationError):
    return JSONResponse(status_code=422, content={"error": {"code": "VALIDATION_ERROR",
                                                           "message": "请求参数校验失败",
                                                           "details": exc.errors()}})


@app.get("/healthz", tags=["运维"], summary="健康检查")
def healthz():
    ok = True
    try:
        conn = db.connect(DB_PATH)
        try:
            conn.execute("SELECT 1").fetchone()
        finally:
            conn.close()
    except Exception:
        ok = False
    return {"status": "ok" if ok else "degraded", "db": DB_PATH, "auto_seed": AUTO_SEED}


@app.get("/api/state", tags=["队名表"], summary="获取完整赛况、现用队名表、锁定状态与审计事件")
def get_state():
    return service.get_state(DB_PATH)


@app.get("/api/table", tags=["队名表"], summary="只取队名表与每场画面简称")
def get_table():
    snap = service.get_state(DB_PATH)
    return {
        "competition_name": snap["competition_name"],
        "teams": [
            {"team_id": t["team_id"], "team_name": t["team_name"],
             "short": t["short"], "locked": t["locked"], "aliases": t["aliases"]}
            for t in snap["teams"]
        ],
        "matches": snap["matches"],
        "locked_teams": snap["locked_teams"],
    }


@app.get("/api/events", tags=["审计"],
         summary="入账事件流（默认最近事件；带 match_ids/page_token 时走场次追查分页）")
def get_events(
    limit: int = 100,
    match_ids: list[str] | None = Query(
        default=None,
        description="按所选场次追查：可重复参数 ?match_ids=m1&match_ids=m7，"
                    "也支持逗号分隔 ?match_ids=m1,m7。登记事件按登记场次命中；"
                    "换队/退回事件按提交的整批场次命中；一条事件命中多场只列一次。",
    ),
    page_token: str | None = Query(
        default=None, description="首查响应中的 next_page_token；翻页沿用首查场次与入账上界"),
    cursor: str | None = Query(default=None, description="page_token 的兼容别名"),
):
    if match_ids is not None or page_token is not None or cursor is not None:
        return service.trace_events(
            match_ids=match_ids, page_token=page_token, cursor=cursor,
            limit=max(1, min(limit, trace.MAX_LIMIT)), db_path=DB_PATH,
        )
    return {"events": service.list_events(limit=min(limit, 500), db_path=DB_PATH)}


@app.get("/api/events/trace", tags=["审计追查"],
         summary="按所选场次追查相关日志（seq 倒序、签名页标记分页、世代失效保护）",
         description=(
             "导播追查“哪几场比赛被同一批换队波及”的专用接口。\n\n"
             "- **命中规则**：`register` 按登记场次 `payload.match_id`；"
             "`swap` 与 `swap_rejected`（含整批退回）按提交批次的全部 "
             "`payload.changes[*].match_id`。\n"
             "- **去重**：一条事件命中多个所选场次只返回一次，"
             "`matched_match_ids` 回显命中的所选场次。\n"
             "- **分页**：首查传 `match_ids`（1..50 个），按 `seq DESC` 返回；"
             "响应 `pagination.next_page_token` 为不透明签名标记，后续页原样回传，"
             "服务端据此沿用首查场次与首查时已入账上界 `as_of_seq`，"
             "翻页期间新入账不会渗入旧页。\n"
             "- **失效保护**：赛程清空（`/api/demo/reset`）或重载"
             "（`/api/setup`、`/api/demo/seed`）后轮换世代；即使 seq 从 1 重用，"
             "旧标记返回 `409 TRACE_PAGE_STALE`，需重新首查。\n"
             "- **旧库兼容**：旧版 SQLite 库首次调用时一次性解析历史事件回填"
             " `event_match_index`，之后每页只走 `(match_id, event_seq DESC)` 索引。\n"
             "- 不带任何追查参数的 `GET /api/events?limit=` 仍是原来的最近事件查询。"
         ))
def get_events_trace(
    match_ids: list[str] | None = Query(default=None, description="所选场次 id（可重复或逗号分隔）"),
    page_token: str | None = Query(default=None, description="上一页响应的 next_page_token"),
    cursor: str | None = Query(default=None, description="page_token 兼容别名"),
    limit: int = Query(default=trace.DEFAULT_LIMIT, ge=1, le=trace.MAX_LIMIT,
                       description="每页条数（1..100，默认 20）"),
):
    return service.trace_events(
        match_ids=match_ids, page_token=page_token, cursor=cursor,
        limit=limit, db_path=DB_PATH,
    )


@app.post("/api/setup", tags=["受理"], summary="提交对阵与队伍（≤16，每队≤3 简称）并排出队名表")
def setup(payload: SetupIn):
    return service.setup_competition(payload, db_path=DB_PATH)


@app.post("/api/register", tags=["上屏登记"], summary="导播提交画面对阵+简称；与现用表相符才放行并锁定两队")
def register(payload: RegisterIn):
    return service.register_match(payload, db_path=DB_PATH)


@app.post("/api/swaps", tags=["临时换队"], summary="一次调整多场未上屏对阵；最小化保留队改名并返回改名清单")
def swap(payload: SwapIn):
    return service.apply_swap(payload, db_path=DB_PATH)


# ---- /docs 演示一键动作（等价于用固定剧情调用上面的通用接口） ----

@app.post("/api/demo/seed", tags=["演示"], summary="载入内置 14 队 11 场演示赛程（会重置当前数据）")
def demo_seed(body: SeedIn | None = None):
    scenario = body.scenario if body else "canonical"
    if scenario == "infeasible":
        return service.setup_competition(seed.INFEASIBLE_SETUP, db_path=DB_PATH, event_type="seed")
    return service.seed_canonical(DB_PATH)


@app.post("/api/demo/reset", tags=["演示"], summary="清空全部状态")
def demo_reset():
    return service.reset_state(DB_PATH)


@app.post("/api/demo/cross-swap", tags=["演示"], summary="执行跨场改名批次 CROSS_SWAP（5 场调整，唯一最优改 t_xf2→火）")
def demo_cross_swap():
    return service.apply_swap(seed.cross_swap(), db_path=DB_PATH)


@app.post("/api/demo/race-swap", tags=["演示"], summary="执行撞击登记的 m1 换队批次 RACE_SWAP")
def demo_race_swap():
    return service.apply_swap(seed.race_swap(), db_path=DB_PATH)


@app.post("/api/demo/lock-preserve-swap", tags=["演示"], summary="执行含锁定队清风的 m5 调整批次")
def demo_lock_preserve_swap():
    return service.apply_swap(seed.lock_preserve_swap(), db_path=DB_PATH)


_INDEX_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>辩论赛导播 · 短队名表</title>
<style>
  body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#0f172a;color:#e2e8f0}
  header{padding:20px 28px;background:#1e293b;border-bottom:1px solid #334155}
  h1{font-size:20px;margin:0 0 6px}
  a{color:#7dd3fc;margin-right:16px}
  main{padding:20px 28px;max-width:1100px;margin:auto}
  .cards{display:flex;gap:12px;flex-wrap:wrap;margin-bottom:18px}
  .card{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:12px 16px;min-width:150px}
  .card b{font-size:22px;display:block;color:#fbbf24}
  table{border-collapse:collapse;width:100%;background:#1e293b;border-radius:10px;overflow:hidden}
  th,td{border-bottom:1px solid #334155;padding:8px 10px;text-align:left;font-size:14px}
  th{background:#0f172a;color:#94a3b8;font-weight:600}
  .lock{color:#f87171;font-weight:700}
  .ok{color:#4ade80}.bad{color:#f87171}
  button{background:#2563eb;color:#fff;border:0;border-radius:8px;padding:8px 14px;margin:4px 8px 4px 0;cursor:pointer}
  button.sec{background:#475569}
  pre{background:#020617;padding:12px;border-radius:8px;overflow:auto;max-height:360px;font-size:12px}
  .trace-bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin:8px 0}
  .trace-bar input{background:#020617;border:1px solid #334155;color:#e2e8f0;border-radius:8px;padding:8px 10px;font-size:14px;min-width:280px}
  .trace-bar select{background:#020617;border:1px solid #334155;color:#e2e8f0;border-radius:8px;padding:8px}
  .trace-status{margin:6px 0 10px;font-size:13px;color:#94a3b8;line-height:1.7}
  .hit{background:#1d4ed8;border-radius:6px;padding:1px 7px;margin-right:4px;font-size:12px;white-space:nowrap}
  .badge{background:#b45309;color:#fff;border-radius:6px;padding:1px 7px;font-size:12px;white-space:nowrap}
  tr.same-batch td{background:#3a2c0e}
</style></head>
<body>
<header><h1>辩论赛导播 · 短队名表服务</h1>
<div><a href="/docs">📘 Swagger /docs</a><a href="/redoc">📕 ReDoc</a><a href="/api/state">/api/state</a><a href="/api/events">/api/events</a><a href="/api/events/trace?match_ids=m1,m7">场次追查示例</a></div></header>
<main>
  <div class="cards">
    <div class="card">队伍数<b id="n-teams">-</b></div>
    <div class="card">场次<b id="n-matches">-</b></div>
    <div class="card">已上屏<b id="n-reg">-</b></div>
    <div class="card">锁定简称<b id="n-locked">-</b></div>
  </div>
  <p>
    <button onclick="act('/api/demo/seed','POST')">① 载入演示赛程</button>
    <button onclick="act('/api/demo/cross-swap','POST')">② 跨场换队改名</button>
    <button class="sec" onclick="load()">刷新</button>
  </p>
  <h3>现用对阵与画面简称</h3>
  <table><thead><tr><th>场次</th><th>主队</th><th>画面简称</th><th></th><th>画面简称</th><th>客队</th><th>上屏</th></tr></thead>
  <tbody id="rows"></tbody></table>
  <h3>队伍名表</h3>
  <table><thead><tr><th>队伍</th><th>全称</th><th>报名简称</th><th>现用</th><th>锁定</th></tr></thead>
  <tbody id="teams"></tbody></table>
  <h3>场次追查：选几场，看是否被同一批换队波及（seq 倒序分页）</h3>
  <div class="trace-bar">
    <input id="trace-matches" placeholder="场次 id，逗号分隔，如 m1,m7（也可 m2,m7）" value="m1,m7"/>
    <select id="trace-limit">
      <option value="5">每页 5 条</option>
      <option value="10" selected>每页 10 条</option>
      <option value="20">每页 20 条</option>
      <option value="50">每页 50 条</option>
    </select>
    <button onclick="traceFirst()">🔍 首查</button>
    <button class="sec" id="trace-next-btn" onclick="traceNext()" disabled>下一页（沿用首查场次/入账范围）</button>
    <button class="sec" onclick="traceReset()">清除标记</button>
  </div>
  <div id="trace-status" class="trace-status">填写场次后点「首查」。登记日志按登记场次命中；换队与退回批次按整批场次命中；
  一条事件命中多场只列一次并标黄。赛程清空/重载后旧页标记会被退回并提示重查。</div>
  <table id="trace-table" style="display:none">
    <thead><tr><th>seq</th><th>类型</th><th>命中的所选场次</th><th>入账时间</th><th>日志要点（换队为整批场次）</th></tr></thead>
    <tbody id="trace-rows"></tbody></table>
  <pre id="trace-raw" style="display:none"></pre>
  <h3>最近入账事件</h3><pre id="events">loading…</pre>
</main>
<script>
async function load(){
  const s = await (await fetch('/api/state')).json();
  document.getElementById('n-teams').textContent = s.teams.length;
  document.getElementById('n-matches').textContent = s.matches.length;
  document.getElementById('n-reg').textContent = s.matches.filter(m=>m.registered).length;
  document.getElementById('n-locked').textContent = s.locked_teams.length;
  document.getElementById('rows').innerHTML = s.matches.map(m=>`<tr>
    <td>${m.match_id}</td><td>${m.home_team_id}</td>
    <td>${m.home_short??'—'}</td><td>vs</td><td>${m.away_short??'—'}</td><td>${m.away_team_id}</td>
    <td class="${m.registered?'lock':'ok'}">${m.registered?'已上屏':'未上屏'}</td></tr>`).join('');
  document.getElementById('teams').innerHTML = s.teams.map(t=>`<tr>
    <td>${t.team_id}${t.alternate?' <span class="bad">候补</span>':''}</td><td>${t.team_name}</td>
    <td>${t.aliases.join(' / ')}</td><td><b>${t.short??'—'}</b></td>
    <td class="${t.locked?'lock':''}">${t.locked?'🔒 '+ (t.locked_at??''):''}</td></tr>`).join('');
  document.getElementById('events').textContent = JSON.stringify(s.events.slice(0,12), null, 2);
}
async function act(url, method){
  const r = await fetch(url,{method});
  const j = await r.json().catch(()=>null);
  alert(r.ok ? ('操作成功：'+url) : ('被退回/冲突：'+JSON.stringify(j?.error??j)));
  await load();
}

// ---- 场次追查面板 ----
let traceToken = null;
function traceBatchSummary(e){
  if(e.type === 'register'){
    return `登记 ${e.payload.match_id}：${e.payload.home_short} vs ${e.payload.away_short}`;
  }
  if(e.type === 'swap' || e.type === 'swap_rejected'){
    const ch = (e.payload.changes||[]).map(c => `${c.match_id}:${c.home_team_id}→${c.away_team_id}`).join('；');
    const code = e.result && e.result.code ? ` [${e.result.code}]` : '';
    return `${e.type}${code} · 整批 ${(e.payload.changes||[]).length} 场：${ch}`;
  }
  return e.type;
}
async function traceFetch(url){
  const r = await fetch(url);
  const j = await r.json().catch(()=>null);
  if(!r.ok){
    const code = j?.error?.code || ('HTTP '+r.status);
    traceToken = null;
    document.getElementById('trace-next-btn').disabled = true;
    const tip = code === 'TRACE_PAGE_STALE'
      ? '⚠ 赛程已清空或重载（即使序号重用），旧页标记已退回失效。请重新点「首查」。'
      : `追查失败 ${code}：${j?.error?.message ?? ''}`;
    document.getElementById('trace-status').innerHTML = `<span class="bad">${tip}</span>`;
    return null;
  }
  return j;
}
function renderTrace(j, append){
  const p = j.pagination, q = j.query;
  document.getElementById('trace-next-btn').disabled = !p.has_more;
  document.getElementById('trace-status').innerHTML =
    `选场 <b>${q.match_ids.join(', ')}</b> ｜ 首查入账上界 as_of_seq=<b>${q.as_of_seq}</b> ` +
    `｜ 世代 ${String(q.epoch).slice(0,8)}… ｜ 范围内命中事件 <b>${p.total}</b> 条 ｜ ` +
    `本页 ${p.returned} 条 ｜ ${p.has_more ? '还有下一页' : '已到末页'}`;
  const html = j.events.map(e => {
    const multi = e.matched_match_ids.length >= 2;
    const hits = e.matched_match_ids.map(m => `<span class="hit">${m}</span>`).join('');
    return `<tr${multi ? ' class="same-batch"' : ''}><td>${e.seq}</td><td>${e.type}</td>` +
      `<td>${hits}${multi ? ' <span class="badge">同一批命中多场·只列一次</span>' : ''}</td>` +
      `<td>${e.created_at}</td><td>${traceBatchSummary(e)}</td></tr>`;
  }).join('');
  const tbody = document.getElementById('trace-rows');
  if(append){ tbody.insertAdjacentHTML('beforeend', html); } else { tbody.innerHTML = html; }
  document.getElementById('trace-table').style.display = 'table';
  const raw = document.getElementById('trace-raw');
  raw.style.display = 'block';
  raw.textContent = JSON.stringify(j, null, 2);
}
async function traceFirst(){
  const raw = document.getElementById('trace-matches').value.trim();
  if(!raw){ alert('请填写至少一个场次 id，如 m1,m7'); return; }
  const ids = raw.split(',').map(s => s.trim()).filter(Boolean);
  const q = new URLSearchParams();
  ids.forEach(m => q.append('match_ids', m));
  q.set('limit', document.getElementById('trace-limit').value);
  const j = await traceFetch('/api/events/trace?' + q.toString());
  if(!j) return;
  traceToken = j.pagination.next_page_token;
  renderTrace(j, false);
}
async function traceNext(){
  if(!traceToken) return;
  const q = new URLSearchParams({page_token: traceToken,
    limit: document.getElementById('trace-limit').value});
  const j = await traceFetch('/api/events/trace?' + q.toString());
  if(!j) return;
  traceToken = j.pagination.next_page_token;
  renderTrace(j, true);
}
function traceReset(){
  traceToken = null;
  document.getElementById('trace-rows').innerHTML = '';
  document.getElementById('trace-table').style.display = 'none';
  document.getElementById('trace-raw').style.display = 'none';
  document.getElementById('trace-status').textContent = '标记已清除；填写场次后点「首查」。';
  document.getElementById('trace-next-btn').disabled = true;
}
load();
</script>
</body></html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def index():
    return HTMLResponse(_INDEX_HTML)


# 便于 ``python -m app.main`` 直接启动
if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app.main:app", host="0.0.0.0", port=8000)
