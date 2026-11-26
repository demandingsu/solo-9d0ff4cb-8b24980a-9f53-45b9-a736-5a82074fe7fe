# 社区乒乓球赛 · Flask 裁判台

一个可直接用 Docker Compose 启动的社区乒乓球赛裁判 Web 台：Flask + 服务端渲染 + SQLite，
无外部服务、无前端构建。内置 A、B 两组各三人的单循环赛程（共六场），支持整表录入/更正、
自动排名、半决赛对阵、按场记分、球台对调、撤场封存、同两人重新配对、旧页面交分裁决，
并在两场现行半决赛都有比分后才显示决赛选手（另附轻量决赛/冠军）。

---

## 1. 快速开始

### 方式 A：Docker Compose（交付方式）

```bash
docker compose up --build
# 打开 http://localhost:5000
# 若宿主机 5000 端口被占用：
PORT=8080 docker compose up --build   # 然后访问 http://localhost:8080
```

- SQLite 文件位于命名卷 `pingpong-sqlite-data` 内的 `/data/referee.db`，重启/重建容器数据不丢。
- 容器入口会自动建表并播种 6 名球员、6 场小组赛和初始半决赛对阵。
- **沿用旧数据卷启动时自动迁移**：给 `matches` 补 `archive_seq`（封存序号）列并回填——
  原有封存按撤场时间倒序、同秒按场次号倒序编号，随后建封存分页索引。
- 自带 `/healthz` 健康检查。

### 方式 B：本地 Python 运行

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

python wsgi.py
# 或：DB_PATH=./data/referee.db gunicorn --bind 127.0.0.1:5000 --preload wsgi:app
```

### 跑测试 / 黑盒试跑

```bash
pip install pytest
pytest -q                                   # 26 个行为测试

# 先起服务，再跑纯标准库黑盒剧本（对调球台 + 撤场重配 + 旧页交分 + 历史页定位/翻页）
DB_PATH=/tmp/trial.db gunicorn --bind 127.0.0.1:5555 --preload wsgi:app &
python scripts/e2e_trial.py http://127.0.0.1:5555
```

---

## 2. 赛制与排名（严格按需求实现）

- 内置球员与抽签号（抽签号全局唯一，页面可见）：

  | 组 | 抽签号 / 球员 |
  |---|---|
  | A | 1 陈一鸣、2 林浩然、3 赵子轩 |
  | B | 4 周雨桐、5 吴俊杰、6 郑晓峰 |

- 每组三人单循环，固定 3 场，两组合计 **6 场**，首页一张整表一次提交/更正。
- 排名键只有两条，顺序固定：**胜场数降序 → 抽签号升序**
  （代码见 `app/tournament.py::compute_standings`，不掺入小分/相互战绩）。
- 半决赛默认：**一号台 A1 对 B2（SF1）**、**二号台 B1 对 A2（SF2）**。
- 小组整表提交后，半决赛对阵立即按最新排名调和更新。

---

## 3. 核心身份模型：场次 ≠ 球台 ≠ 球员对

这是“换台比分照旧 / 撤下可查 / 重配重新记分 / 旧页面交分裁决”的关键。
淘汰赛每一次“配对发生”都是 `matches` 表中一条独立记录，拥有稳定自增 `id`：

| 操作 | 对数据做了什么 | 旧页面交分结果 |
|---|---|---|
| **对调球台** | 只交换两条 active 记录的 `table_no`，`score1/score2` 原样不动 | 旧表单 POST 到固定的 `/matches/<id>/score`，场次仍 active → **接受** |
| **撤下对阵** | 记录置 `status='withdrawn'`，比分、时间、原因全部保留，历史页/旧链接可查 | 旧 `id` 已是 withdrawn → **HTTP 409 + “请刷新”提示**（JSON 返回 `code=match_withdrawn`） |
| **同两人重新配对** | 插入一条**全新 id、空白比分**的 active 记录；绝不继承旧比分 | 旧 id 仍 withdrawn → **继续拒绝**；新 id 页面正常记分 |

数据库还有两个部分唯一索引兜底业务不变量：同一轮次同一对球员至多一条现行场次、
同一轮次同一张球台至多一条现行场次。

### 小组重新整表提交时，已有半决赛怎么办？

调和逻辑（`app/services.py::reconcile_semifinals`）按“球员对”匹配：

- 球员对仍属于 A1-B2 / B1-A2：保留同一条场次，**已录比分和球台都保留**；
- 球员对已不在最新对阵中：
  - 从未记分的自动空壳 → 删除，避免历史噪音；
  - 已记分或人工重配场次 → 标记 `withdrawn / lineup_update`，比分封存可查，再生成空白新场。

---

## 4. 历史页：现行单列 + 封存倒序分页

`GET /history` 分两块：

- **现行场次**单列在上方（带撤下、记分页入口）；
- **封存记录**按撤场先后倒序（最新在前），**每页最多 20 条**。

封存顺序由 `matches.archive_seq` 决定：每次撤场（手动撤下或小组对阵更新封存）都取
`MAX(archive_seq)+1`，单调递增；旧数据卷启动时按“撤场时间升序、同秒场次号升序”回填，
因此倒序展示正好是“撤场时间倒序、同秒场次号倒序”。

查询参数（全部状态都在 URL 里，**重启后原翻页链接照常可用**）：

| 参数 | 含义 |
|---|---|
| `asof` | 快照锚点：本轮定位/翻页只看 `archive_seq ≤ asof` 的封存（首次打开列表时已封存的场次） |
| `match` | 按场次号定位：在本轮快照内找到该场后跳转到 `start` |
| `start` | 定位落点：从该封存序号（含）往更早看 |
| `before` / `after` | 往更早 / 往更新翻页 |

- 首次打开 `/history`（或点页面上的**「从头查看」**）会以当前最大封存序号重新锚定，
  刚提交的封存立即可查；而**同一轮定位与翻页不会混入之后新撤下的场次**（翻页中途撤场不串页）。
- 按号定位时，若该场次**不在本轮列表**（不存在 / 仍是现行场次 / 列表打开后才封存），
  保留当前页并用 flash 提示原因；提示里会引导点「从头查看」纳入新封存。
- 查询全部走索引：定位走主键，分页走部分索引
  `idx_matches_archive_seq (archive_seq) WHERE status='withdrawn'`；
  每页只取 **21 行**（20 行本页 + 1 行判断是否还能翻），反方向用一次索引 `EXISTS` 判断。
- 原场次链接（`/matches/<id>`）与「同两人重配」操作在封存行上保留不变。

---

## 5. 页面与 HTTP / JSON 接口

页面（服务端渲染，中文界面，关键元素带 `data-testid`）：

| 页面 | 地址 |
|---|---|
| 裁判台（排名 + 六场整表 + 球台 + 决赛选手） | `GET /` |
| 某场次的固定“旧页面”（active 可记分；withdrawn 封存/提示刷新/重配） | `GET /matches/<id>` |
| 历史对阵与撤场记录（现行单列 + 封存倒序分页 + 按号定位）、通用重新配对 | `GET /history`（分页/定位参数见第 4 节） |
| 完整 JSON 状态 | `GET /api/state` |
| 健康检查 | `GET /healthz` |

主要写接口（表单与 JSON 同源；`/api/...` 返回 JSON，表单提交走 PRG 跳转/错误页）：

| 行为 | 表单/页面 | JSON |
|---|---|---|
| 六场比分整表提交 | `POST /groups/scores`（字段 `score_<gmId>_p1/p2`） | `POST /api/groups/scores`，body `{"scores":{"1":[3,1], …}}` |
| 按场登记/更正比分 | `POST /matches/<id>/score`（`score1`,`score2`） | `POST /api/matches/<id>/score` |
| 旧球台页交分（支持 `match_id` 或 `player1_id/player2_id`/`pair_key` 解析） | `POST /tables/<n>/score` | 同名，JSON |
| 对调两张球台 | `POST /semifinals/swap-tables` | `POST /api/semifinals/swap-tables` |
| 单场换台 | `POST /matches/<id>/table` | — |
| 撤下对阵 | `POST /matches/<id>/withdraw` | `POST /api/matches/<id>/withdraw` |
| 原班两人重新配对 | `POST /matches/<id>/re-pair`（兼容别名 `/repait`） | `POST /api/matches/<id>/repait` |
| 任意两人新建配对 | `POST /pairings` | 同名，JSON |

另提供语义别名 `POST /semifinals/<id>/score`、`POST /semifinal/<id>/score`、`POST /swap-tables`。

比分规则：两格必须同时填写；允许 0–999 的整数（可填局分或小分）；
乒乓球必须分胜负，**双方相等会被拒绝**并给出中文错误（小组整表为原子提交，任一场不合法则六场都不入库）。

决赛选手判定：现行半决赛**恰好两场且两场都有可分胜负的比分**时，
`#finalists` 区域才显示两位决赛选手；否则显示 `已完成 x/y` 与原因。
决赛选手产生后会出现轻量决赛记分与冠军横幅（加分项）。

---

## 6. 收尾核对：做成了什么、实际测了什么、还有什么没做

### 6.1 本次改动做了什么（历史页改造）

- ✅ **现行场次单列**：`/history` 上方单独列出现行场次（撤下、记分页入口保留）；
  下方封存记录按撤场先后倒序，**每页最多 20 条**。
- ✅ **按场次号定位**：输入场次号 → 从该场开始往更早看，也可点「← 更新的记录」翻回；
  场次**不在本轮列表**（不存在 / 仍是现行 / 列表打开后才封存）时**保留当前页**并 flash 提示原因。
- ✅ **快照式翻页**：首次打开列表时锚定 `asof`（当时最大封存序号），本轮定位与翻页只看
  当时已封存的场次，翻页中途撤场不串页；点**「从头查看」**重新锚定、纳入新封存。
  所有状态都在 URL 里，**重启后原翻页链接照常可用**（实测重启前后同一链接返回完全相同的一页）。
- ✅ **索引直查**：新增部分索引 `idx_matches_archive_seq (archive_seq) WHERE status='withdrawn'`；
  分页/边界判断走该索引（`EXPLAIN QUERY PLAN` 实测为 `SEARCH ... USING INDEX`），
  按号定位走主键；每页只取 21 行（20 + 1 判断能否再翻），反方向一次索引 `EXISTS`。
- ✅ **封存提交即可查**：手动撤场与对阵更新封存统一走 `_seal_match`
  （一条 UPDATE 内 `archive_seq = MAX+1`），提交后新开的列表立即可见。
- ✅ **旧数据卷迁移**：启动时自动补 `archive_seq` 列并回填——原有封存按撤场时间倒序、
  同秒按场次号倒序（缺失撤场时间的极端旧行按创建/更新时间兜底排到最旧），再建索引。
- ✅ 原场次链接（`/matches/<id>`）与「同两人重配」操作在封存行上保留；新建配对的表单原样保留。

### 6.2 实际测了什么（都是本环境真实执行，非仅阅读代码）

- ✅ `pytest -q`：**26 passed**（原 15 个 + 新增 11 个历史页用例）。新增覆盖：
  现行/封存分栏、封存倒序、20 条/页与双向翻页、按号定位（含落点页内容、往更新翻）、
  三类定位失败“保留当前页 + 原因”、翻页中途撤场不串页且「从头查看」纳入、
  翻页链接跨应用实例（模拟重启）可用、**旧数据卷回填顺序（同秒按场次号倒序、NULL 撤场时间兜底）**、
  分页查询走索引。
- ✅ **拿旧库实测**：用旧 schema（无 `archive_seq` 列）造了含 26 条封存的数据卷
  （含 3 场同秒撤下、1 场撤场时间缺失），以镜像同款命令
  `gunicorn --workers 2 --threads 4 --preload wsgi:app` 启动，19 项人工核对全部通过：
  自动迁移回填、同秒按场次号倒序、按号定位、中途撤场快照不串、「从头查看」纳入、
  **杀掉 gunicorn 重启后原翻页链接返回完全相同的一页**。
- ✅ `python scripts/e2e_trial.py`：对真实 gunicorn + 文件 SQLite 跑纯 HTTP 黑盒剧本，
  **44 项检查全部通过**（原 32 项 + 历史页分栏/定位/快照 12 项）。
- ✅ `EXPLAIN QUERY PLAN` 实测：分页与边界查询 `SEARCH matches USING INDEX
  idx_matches_archive_seq`，按号定位 `USING INTEGER PRIMARY KEY`。
- ✅ 用 PyYAML 解析校验 `docker-compose.yml`，JSON 解析校验 Dockerfile `CMD`；
  全部 Python 文件 `py_compile` 通过；试跑期间 gunicorn 无 traceback / 500
  （仅有一条本沙箱 `HOME` 不可写导致的 gunicorn 控制套接字权限提示，与业务无关）。

### 6.3 还有什么没做 / 已知边界（如实说明）

- ⚠️ **本沙箱没有 docker / podman，无法真正 `docker compose build && up`**。
  Compose/Dockerfile 仅做静态校验，并用与镜像相同的 gunicorn 命令在本机完整试跑
  （含旧数据卷迁移）；镜像内的 `pip install` 未实跑。首次在有 Docker 的机器上构建时
  仍可能遇到网络/拉取基础镜像问题。启动方式不变：`docker compose up --build`。
- 历史页改造只动了淘汰赛封存记录；**小组赛六场仍是原地更新、不保留历史版本**。
- 快照锚点 `asof` 是明文 URL 参数，用户可手改；只影响自己看到的分页范围，不改数据。
- 并发控制仍依赖 SQLite 事务 + `busy_timeout` + 部分唯一索引；`archive_seq` 的
  `MAX+1` 在单条 UPDATE 内完成，极端并发撤场下与既有写法一样可能遇到
  `BUSY_SNAPSHOT`（社区单台场景可忽略）。
- 未做登录/权限、逐局小分、审计日志、浏览器级自动化测试（同前版说明）。
