# 辩论赛导播 · 短队名表服务（FastAPI + SQLite + Docker Compose）

辩论赛导播为每场画面配置短队名：受理**对阵 + 至多 16 支队伍（含候补）**，
每队可报**至多 3 个简称**；排出的队名表保证**同队跨场同一个简称、同场两队不重名**。
导播上屏前提交画面的对阵与简称，**与现用表相符才放行并锁定两队简称**；
临时换队可**一次调整多场未上屏对阵**，在保住锁定简称的前提下，
使“换队前后都参赛的队”改名数最少，并列出改名队与新简称；**排不出则整体退回**，
继续用原对阵和队名表。登记与换队并发时，各自按**入账（提交事务）时的状态**判断。

针对“查几场比赛是不是被同一批换队波及”，新增**场次追查** `GET /api/events/trace`：
按所选场次直接走 `event_match_index` 派生索引找日志，`seq` 倒序、签名页标记分页；
登记日志按登记场次命中，换队与**整批退回**日志按提交的整批场次命中；
一条事件命中多场只列一次；翻页沿用首查场次与首查时已入账范围；
赛程清空/重载后世代轮换，旧页标记（即使序号重用）一律 `409 TRACE_PAGE_STALE`
并提示重查；旧 SQLite 库首次追查时一次性回填索引，之后每页不扫描别场日志。
原 `GET /api/events?limit=` 最近事件查询保持不变（带 `match_ids/page_token` 时
同一端点也可进入追查模式）。

- 交互文档：启动后打开 <http://localhost:8000/docs>（Swagger UI），另有 `/redoc` 与首页 `/`
- 持久化：SQLite（WAL），文件路径由 `DEBATE_DB` 指定，容器内为 `/data/debate.db`（命名卷）
- 内置 14 队 / 11 场演示赛程，启动容器且库为空时自动载入（`AUTO_SEED=1`）

## 一、Docker Compose 启动（交付方式）

```bash
docker compose up --build -d
# 或 docker-compose up --build
docker compose ps
curl http://localhost:8000/healthz
# 浏览器打开 http://localhost:8000/docs
```

- 端口：宿主 `8000 -> 容器 8000`
- 数据卷：`debate-data:/data`，数据库 `/data/debate.db`，重建容器不丢状态
- 首次启动自动播种演示赛程；想清空可 `POST /api/demo/reset`
- 停止：`docker compose down`（加 `-v` 会连数据卷一起删除）

> 本仓库开发环境无 Docker 守护进程，因此未在本机实际 `docker compose up`；
> 已用与 Dockerfile 完全相同的依赖钉版（见 `requirements.txt`）和同一条
> `python -m uvicorn app.main:app` 启动命令完成 HTTP 实测，详见 `REPORT.md`。

## 二、本地直接运行

需要 Python 3.11（`python:3.11-slim` 同版本线）：

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export DEBATE_DB="$PWD/data/debate.db"   # 不设则默认仓库 data/debate.db
export AUTO_SEED=1                        # 可选：空库自动载入演示赛程
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

跑测试与端到端实测：

```bash
pip install pytest httpx        # httpx 已在 requirements 中（TestClient/实测脚本使用）
pytest -q                        # 33 个用例：求解器、API、真线程并发、场次追查
python scripts/live_check.py     # 起真实 uvicorn 跑完整剧情，转录到 docs/live_check_transcript.txt
python scripts/trace_check.py    # 场次追查专项 HTTP 自测（旧库回填/整批退回/翻页快照/重载失效）
                                 # 转录到 docs/trace_check_transcript.txt
```

## 三、在 /docs 上的推荐演示路径

1. `GET /healthz` — 健康检查。
2. `POST /api/demo/seed`（body 选 `canonical`）— 一键载入 14 队 11 场剧情。
   - 关键伏笔：星火一队 `t_xf1`、星火二队 `t_xf2` 的首选简称都是“星火”，
     初始赛程两队从不同场，故现用表允许同简称共存。
3. `GET /api/table` — 查看队名表与每场画面简称（m1 = 清风 vs 明月）。
4. `POST /api/demo/cross-swap` — 一次调整 5 场（m2/m3/m4/m7/m8）：
   - m7 变成 星火一队 vs 星火二队，旧表下双双“星火”，必须有保留队改名；
   - 跨场连锁使贪心改第二简称“燎原”会在 m11 撞 `t_yh=燎原`，
     改“燧光/星”会分别在 m9/m10 撞 `t_zf=燧光`、`t_lx=星`；
   - 精确最优解（改名数=1，唯一）：**`t_xf2 星火二队：星火 → 火`**，
     且“火”在 m7（vs 星火）与 m11（vs 燎原）两场跨场共用。
5. `POST /api/register`（用 `GET /api/table` 中 m1 的现值填 body）— 相符放行，锁定 `t_qf/t_my`。
6. `POST /api/demo/race-swap` — 尝试把已上屏的 m1 换成 `t_qf vs t_bh`，
   返回 `409 SWAP_TARGET_SCREENED`，整批退回，m1 不变。
7. 想观察“换队先入账”的碰撞：再调一次 `POST /api/demo/seed` 重置，
   直接 `POST /api/demo/race-swap`（成功，m1 变为 清风 vs 白虎），
   然后用旧画面 `{m1, t_qf, t_my, 清风, 明月}` 调 `POST /api/register`
   → `409 REGISTRATION_MISMATCH` 并回显期望值；按新表重提即放行并锁 `t_qf/t_bh`。
8. `POST /api/demo/seed` body `{"scenario":"infeasible"}` 后，
   用 `POST /api/swaps` 提交 `scripts/live_check.py` 中 `infeasible_swap()` 的批次
   （把只有单简称“同阈”的 t_y/t_z 配成 m2）→ `409 SWAP_INFEASIBLE`，
   原对阵与队名表不变，`/api/events` 可见 `swap_rejected` 留痕。
9. **场次追查（本次新增）**：重新 `POST /api/demo/seed`（canonical）后依次执行
   第 4 步 cross-swap、第 5 步登记 m1、第 6 步 race-swap（整批退回），然后在
   `/docs` 打开 `GET /api/events/trace`：
   - `match_ids=m1&match_ids=m7`（或 `match_ids=m1,m7`）→ 按 seq 倒序返回
     退回批次(seq 最大)、m1 登记、cross-swap（命中 m7）；
   - `match_ids=m2,m7` → 只有 cross-swap 一条，`matched_match_ids=["m2","m7"]`，
     直观看到 **m2 与 m7 被同一批 5 场换队波及且只列一次**；
   - 首页 `/` 新增“场次追查”面板可直接选场、翻页、看“同一批命中多场”标记；
   - 带响应里的 `next_page_token` 再请求即翻页；此时 `POST /api/demo/reset`
     或再次 seed 后用旧 token 翻页 → `409 TRACE_PAGE_STALE`，按提示重新首查。
   - 专项证据：`python scripts/trace_check.py`（49 项断言全过，含 304 条旧库
     日志回填后 16 页索引分页），转录 `docs/trace_check_transcript.txt`。

## 四、HTTP API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整赛况：队伍/简称/锁定、场次画面、最近事件 |
| GET | `/api/table` | 队名表 + 每场简称（导播取数用） |
| GET | `/api/events?limit=` | 入账事件流（`seq` 为提交入账顺序）；不带追查参数时与旧版完全一致 |
| GET | `/api/events/trace` | **场次追查**：`match_ids` 选场 + `page_token` 分页，seq 倒序、快照固定、世代失效保护 |
| GET | `/api/events?match_ids=...&page_token=...` | 同一追查能力的兼容入口（带追查参数时返回追查信封） |
| POST | `/api/setup` | 受理对阵与队伍并初次排表（整单替换） |
| POST | `/api/register` | 上屏登记核验 + 锁定两队简称 |
| POST | `/api/swaps` | 临时换队批次：多场调整 + 最小改名最优重排 |
| POST | `/api/demo/seed` | 载入内置剧情（`canonical` / `infeasible`） |
| POST | `/api/demo/reset` | 清空状态 |
| POST | `/api/demo/cross-swap` / `race-swap` / `lock-preserve-swap` | 剧情快捷动作 |

### `POST /api/setup` 示例

```json
{
  "competition_name": "示例赛",
  "teams": [
    {"id": "t_a", "name": "甲队", "aliases": ["甲", "甲甲"], "alternate": false},
    {"id": "t_b", "name": "乙队", "aliases": ["乙"]},
    {"id": "t_s1", "name": "候补一队", "aliases": ["候补甲"], "alternate": true}
  ],
  "matches": [
    {"id": "m1", "home_team_id": "t_a", "away_team_id": "t_b"}
  ]
}
```

约束：`teams` 1..16；每队 `aliases` 1..3 个非空字符串（自动去重保序，≤20 字）；
队伍/场次 id 唯一；比赛引用的队伍必须存在且双方不同。排不出返回 `409 SETUP_INFEASIBLE` 并回滚。

### `POST /api/register` 示例

```json
{
  "match_id": "m1",
  "home_team_id": "t_qf", "away_team_id": "t_my",
  "home_short": "清风", "away_short": "明月"
}
```

四项（对阵双方 id + 两个简称）与现用表完全一致才 `approved:true`，
并把两队 `team_names.locked=1`；重复提交同一画面幂等返回；不符返回
`409 REGISTRATION_MISMATCH`（`details.expected` 为现用表期望值，`problems` 列出字段级差异）。

### `POST /api/swaps` 示例

```json
{
  "reason": "临时候补换队",
  "changes": [
    {"match_id": "m2", "home_team_id": "t_ch", "away_team_id": "t_xb"},
    {"match_id": "m7", "home_team_id": "t_xf1", "away_team_id": "t_xf2"}
  ]
}
```

响应关键字段：`accepted`、`changed_matches`、`renamed=[{team_id,team_name,old_short,new_short}]`、
`renamed_count`、`optimal_renamed_retained`（主目标最优值）、`state`（新全量快照）。
错误码：`409 SWAP_TARGET_SCREENED`（批次含已上屏场，整批退回）、
`409 SWAP_INFEASIBLE`（排不出，整批回滚，原表不动）、`400 DUPLICATE_CHANGE/TEAM_NOT_FOUND/SELF_MATCH`、
`404 MATCH_NOT_FOUND`。

### `GET /api/events/trace` 场次追查与分页契约

参数（均为 query）：

| 参数 | 说明 |
|---|---|
| `match_ids` | 首查必填，1..50 个场次 id；可重复 `match_ids=m1&match_ids=m7`，也可逗号分隔 `match_ids=m1,m7`；语义为**并集**（命中任一所选场即返回） |
| `page_token` / `cursor` | 首查响应 `pagination.next_page_token`（HMAC 签名的不透明标记）；翻页原样回传，无需再带场次 |
| `limit` | 每页条数 1..100，默认 20（`/api/events` 兼容入口沿用其 `limit` 并夹到 1..100） |

命中规则（与题目口径一致，唯一出处 `app/trace.py:extract_match_refs`）：

- `register` → 其 `payload.match_id`（登记场次）；
- `swap` / `swap_rejected` → 提交批次 `payload.changes[*].match_id`（**整批**场次，
  含 `SWAP_TARGET_SCREENED` 与 `SWAP_INFEASIBLE` 两类退回）；
- 一条事件命中多个所选场只返回一次（`event_match_index` 主键 `(event_seq, match_id)`
  + `DISTINCT event_seq`），响应 `events[].matched_match_ids` 给出它命中的所选场次；
  事件 `payload` 始终是完整原始提交（换队批次包含未选中的其它场次）。

分页与快照：

- 顺序为 `seq DESC` 键集分页（取 `limit+1` 判 `has_more`，下一页用上一页末条 seq
  作严格上界）；响应信封：
  ```json
  {
    "mode": "match_trace",
    "query": {"match_ids": ["m1", "m7"], "as_of_seq": 4, "epoch": "…", "page_size": 20},
    "pagination": {"limit": 20, "returned": 3, "total": 3,
                   "has_more": false, "next_page_token": null, "next_cursor": null},
    "events": [{"seq": 4, "type": "swap_rejected", "created_at": "…",
                "payload": {}, "result": {}, "matched_match_ids": ["m1"]}]
  }
  ```
- 首查把当时已入账最大序号记为 `as_of_seq` 并写入页标记；后续页的查询边界固定为
  `seq <= as_of_seq`，翻页期间新入账（seq 更大）不会渗入旧页；新首查才会看到。
- 页标记内含赛程世代 `epoch`（meta `trace_epoch`，UUID）与 HMAC 签名
  （密钥 meta `trace_token_secret`，清空/重载时保留以便精确验签）。
  `POST /api/setup`、`POST /api/demo/seed`（整单替换）与 `POST /api/demo/reset`
  在**同一写事务**内清空 `event_match_index`、删除 `sqlite_sequence` 并轮换 epoch；
  此后旧标记翻页返回 `409 TRACE_PAGE_STALE`（`details.reason=generation_changed`，
  消息提示重新查询）；标记伪造/损坏返回 `400 TRACE_TOKEN_INVALID`；
  翻页时若另带与首查不同的 `match_ids` 返回 `400 TRACE_QUERY_MISMATCH`。

索引与旧库：

- 新表 `event_match_index(event_seq, match_id, match_role, PRIMARY KEY(event_seq,match_id))
  WITHOUT ROWID` + `idx_ematch_match_seq(match_id, event_seq DESC)`；
  所有事件写入（含两类退回留痕）在同一事务内同步维护索引。
- 旧版 SQLite 库（无此表/meta）开箱可用：应用启动与首次追查都会调用
  `organize_trace_index`，一次性解析全部历史 `events.payload` 回填并置
  `trace_index_version=1`（幂等）；之后分页的序号选择走覆盖索引
  （`EXPLAIN QUERY PLAN` 可见 `SEARCH event_match_index USING COVERING INDEX
  idx_ematch_match_seq`），不再扫描或解析别场日志。实测 304 条事件、302 条 m1
  命中、16 页翻页平均约 6.5ms/页（本机）。

## 五、一致性与并发模型

- 每个写请求一个 SQLite 连接，事务以 `BEGIN IMMEDIATE` 开始：立即取写锁，
  并发的登记/换队在数据库层串行化；后入账事务读到的一定是先入账事务已提交的状态，
  即“按各自入账时的状态判断”。`busy_timeout=30s`，WAL 模式。
- 校验、求解、写入在同一事务；失败即 `ROLLBACK`，业务状态不变；
  被退回的换队另写 `swap_rejected` 审计事件（同事务留痕后提交）。
- 求解器（`app/solver.py`）是**精确**算法而非贪心：位域 + `!=` 单值传播 +
  MRV 变量序 + 偏好值序 + 分支限界，规模 ≤16 队 / 每域 ≤3 值，实测节点数十至数百。
  目标字典序：① 换队前后都参赛的队中改名数最少；② 全表相对旧表变动队数最少（稳定 tie-break）。
  已用 40 个随机小实例与暴力枚举比对最优值（`tests/test_solver.py`）。

## 六、目录

```
app/
  config.py    环境配置（DEBATE_DB / AUTO_SEED / 上限）
  db.py        SQLite 连接、schema（含 event_match_index 索引）、write_tx
  models.py    Pydantic v2 请求模型与校验
  solver.py    精确 CSP 求解 + 最小改名优化
  seed.py      内置演示剧情（canonical / infeasible 与各批次）
  trace.py     场次追查：场次提取规则、旧库回填整理、世代/签名页标记、索引分页
  service.py   事务业务层：setup/register/swap/state/events/trace
  main.py      FastAPI 路由、异常处理、首页（含追查面板）、lifespan 播种与索引整理
scripts/
  live_check.py            真实 uvicorn HTTP 端到端实测（基线剧情 + 并发赛跑）
  trace_check.py           场次追查专项 HTTP 自测（旧库/退回/翻页快照/重载）
  docs/live_check_transcript.txt   基线实测完整转录
  docs/trace_check_transcript.txt  场次追查专项实测完整转录
tests/         33 个 pytest 用例（求解器、API、真线程并发、场次追查 12 例）
Dockerfile / docker-compose.yml / requirements.txt / .dockerignore
REPORT.md      功能清单、实测结果、余项（含场次追查增量章节）
```
