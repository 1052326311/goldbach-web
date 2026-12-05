# Goldbach 纯动态题库与零点击发题平台技术方案（彻底脱离 PR）

> **核心理念**：Git 只用来存**已通过权威核验的 `.lean` 证明源码**；**题目本身（发题、改文案、关题、路线挂载）全部收口到 `goldbach-web` 的独立动态题库 DB**。
> **最终体验**：一条 CLI 命令（或极简 Web 表单）提交 → 自动静态预检 + 5 秒 Lean 声明编译校验 → **写库即刻上线（0 秒延迟、0 Git PR、0 合并冲突、0 人工点击）**。

---

## 1. 新旧架构对比

```mermaid
flowchart LR
    subgraph Old["旧模式（静态 Git PR）"]
        O1["手写 tasks/*.json"] --> O2["build_catalogue.py\n改 gaps.json（易冲突）"]
        O2 --> O3["提 PR + 人工审核合并"] --> O4["等 5 分钟定时拉快照"] --> O5["热重载上线"]
    end

    subgraph New["新模式（纯 DB 动态题库，彻底脱离 PR）"]
        N1["CLI `goldbach.py task add`\n或 Web `/tasks/new`"] --> N2["goldbach-web\n白名单鉴权 + 秒级静态预检"]
        N2 --> N3["Jenkins 轻量校验接口\n3～5秒 Lean Prop 检查"]
        N3 --> N4["写入 SQLite `dynamic_tasks`\n+ 失效内存缓存"]
        N4 --> N5["0 秒上线全站可领\n（看板/CLI/核验/发布全自动打通）"]
    end
```

### 彻底砍掉的历史包袱
* 不再需要建 Git 分支、提目录 PR、维护 GitHub App Bot；
* 不再需要 `build_catalogue.py` 合成全量 `gaps.json` / `problems.json`，彻底消灭合并冲突；
* 不再需要配置 `GOLDBACH_CATALOGUE_MERGER_IDS` 和等待 5 分钟 `goldbach-catalogue.timer`；
* 改双语说明、补 `imports`、关闭错题（`claims_closed`）全部 0 秒即时生效，无需重新走 PR。

> **向后兼容**：现有 `gaps.json` / `problems.json` 里的全部历史题目继续只读加载，与新 DB 里的 `dynamic_tasks` 在内存中无缝合并，**零数据迁移风险**。

---

## 2. 端到端全链路（从发题 → 答题 → 核验 → 发布证明）

```mermaid
sequenceDiagram
    autonumber
    actor Publisher as 发题人 / 拆题 Agent
    participant CLI as tools/goldbach.py
    participant Web as goldbach-web
    participant DB as <desk>.sqlite3 (dynamic_tasks)
    participant CI as Jenkins 核验机

    Note over Publisher,CI: 阶段一：零点击发题（约 5 秒完成上线）
    Publisher->>CLI: goldbach.py task add --file split.json
    CLI->>Web: POST /api/tasks/manage (带 X-Goldbach-Auth)
    Web->>Web: ① 验白名单 UID ② Schema/查重/无环/静态守卫
    Web->>CI: POST /api/check-statement (HMAC 签名)
    CI->>CI: 无网沙箱 lake env lean 验 #check_statement_scope + Prop
    CI-->>Web: 200 {ok: true}（失败则返回精确 Lean 报错）
    Web->>DB: 事务写入 dynamic_tasks + goldbach_task_openings + dynamic_routes
    Web->>Web: invalidate_desk_cache(desk)
    Web-->>CLI: 201 Created {id, module, file, url}（此刻网站已立刻可领！）

    Note over Publisher,CI: 阶段二：社区答题与核验（完全无缝复用现有流程）
    Publisher->>CLI: goldbach.py prepare <ID> / submit --gap <ID>
    CLI->>Web: POST /api/desk/prepare-task & /api/desk/submit-direct
    Web-->>CLI: 签发 upload_ticket（已含 statement/module/file/imports）
    CLI->>CI: 上传加密证明包
    CI->>Web: GET /api/desk/task?module=<module>（当本地 gaps.json 无此题时回源）
    Web-->>CI: 返回 dynamic_tasks 冻结命题描述符
    CI->>CI: outside-guard + Lean 内核核验 → POST /api/verdict (ACCEPTED)
    CI->>CI: merge_proofs.py 将通过核验的 .lean 提交到 GitHub main（只存证明源码）
```

---

## 3. 核心模块详细设计（精确到文件与改动点）

整套方案横跨 **3 个位置**，代码非常集中：
1. **`goldbach-web` 服务端**：新建 `deploy/dynamic_tasks.py`，并接入 `reductions.py` / `server.py` / `verdicts.py` / `handler_get.py` / `handler_post.py`。
2. **`goldbach-web` CLI**：新建 `tools/cli/task_manage.py` 并修改 `tools/cli/catalogue.py`（放行 DB 动态题）和 `entrypoint.py`。
3. **Jenkins 核验机（仅 3 处极小改动）**：新增轻量 `check-statement` 接口 + `prepare_proof.py`（~6 行）+ `merge_proofs.py`（~6 行）。

---

### 3.1 数据模型（直接建在各研究台的现有 SQLite 中）

直接建在每个 `Desk` 已有的 SQLite 库（`verdicts.sqlite3` / `<slug>.sqlite3`）里——这样写入新题、写入开题计分时间 `goldbach_task_openings`、查重、认领、核验全在**同一个 ACID 事务**里完成，不存在跨库不一致。

```sql
-- 动态发布的新题（与静态 gaps.json 合并构成完整题库）
CREATE TABLE IF NOT EXISTS dynamic_tasks (
    id                TEXT PRIMARY KEY,          -- 如 L-goldbach-pointwise-square-split
    module            TEXT NOT NULL UNIQUE,      -- 如 Conjectures.Goldbach.PointwiseSquareSplit
    file              TEXT NOT NULL UNIQUE,      -- 如 lean/Conjectures/Goldbach/PointwiseSquareSplit.lean
    statement         TEXT NOT NULL,             -- 冻结的 Lean Prop（写入后不可修改！）
    statement_sha256  TEXT NOT NULL,             -- 用于 O(1) 全站查重与冻结校验
    descriptor_json   TEXT NOT NULL,             -- 完整 gap JSON（plain_statement, brief, track, program, depends_on, imports, source, parallel, reductions...）
    claims_closed     INTEGER NOT NULL DEFAULT 0,-- 1 = 已下架/停止领取（0秒生效）
    closed_reason     TEXT,                      -- 下架原因
    author_uid        INTEGER NOT NULL,
    author_handle     TEXT NOT NULL,
    lean_checked_at   INTEGER,                   -- 通过 Jenkins Lean 声明检查的时间戳
    created_at        INTEGER NOT NULL,
    updated_at        INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_dynamic_tasks_stmt_sha ON dynamic_tasks(statement_sha256);
CREATE INDEX IF NOT EXISTS idx_dynamic_tasks_module ON dynamic_tasks(module);

-- 可选：动态新增的路线（不改 ROADMAP / gaps.json 也能挂新路线）
CREATE TABLE IF NOT EXISTS dynamic_routes (
    id                TEXT PRIMARY KEY,          -- 路线 slug，如 signed-window
    descriptor_json   TEXT NOT NULL,             -- {id, title:{zh,en}, description:{zh,en}, feeds:[...]}
    author_uid        INTEGER NOT NULL,
    created_at        INTEGER NOT NULL
);

-- 操作审计日志（发题 / 改文案 / 关题 / 重开全留痕）
CREATE TABLE IF NOT EXISTS dynamic_task_audit (
    seq               INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id           TEXT NOT NULL,
    action            TEXT NOT NULL,             -- 'create' | 'update' | 'close' | 'reopen'
    actor_uid         INTEGER NOT NULL,
    actor_handle      TEXT NOT NULL,
    detail_json       TEXT NOT NULL,
    created_at        INTEGER NOT NULL
);
```

> **核心不变量（铁律）**：`id`、`module`、`file`、`statement` 一旦创建即**永久冻结不可修改**（与原系统一致，保证所有进行中租约、已提交证明和历史裁决的哈希绝对一致）。只有非语义元数据（`plain_statement`、`brief`、`source`、`track`、`imports`、`claims_closed`）允许热更新。

---

### 3.2 `goldbach-web` 服务端接入点（无缝融入现有目录体系）

只需改 5 个精准挂载点，全站看板、搜索、领题、提交、榜单、计分**全部自动识别动态题**：

1. **统一目录合并（`deploy/reductions.py:catalogue()` & `deploy/web/desk/verdicts.py:research_gaps()`）**
   * `catalogue(conn, static)` 原本合并 `static` + `cut_tasks`；现在扩展为合并 **`static` + `cut_tasks` + `dynamic_tasks`**（如果 `claims_closed = 1`，注入 `"claims_closed": True`）。
   * 写入新题的同一事务中，向 `goldbach_task_openings` 插入 `(task_id, now)`，新题立刻自动享受 3 分钟涨 1 分的计分规则。
   * 单题查询 `research_gaps(conn, gap_id)` 查不到 `self.gaps` 和 `cut_tasks` 时，顺延查 `dynamic_tasks`。

2. **动态研究台路由定位（`deploy/server.py:gap_desk()`）**
   * 当前 `gap_desk(gap)` 只查启动时固化的静态字典 `GAP_DESKS` 和 `GENERATED_ID`（`L-<slug>-cut-*`）。
   * 改为：先查 `GAP_DESKS`；未命中时按 `DESKS` 的 slug（按长度降序）匹配 `gap.startswith(f"L-{slug}-")` 拿到对应 `Desk`，并在该 `Desk` 的 `dynamic_tasks`（或 `cut_tasks`）中确认存在即可。
   * 这样**完全不需要重启容器**，`POST /api/desk/authorize`、`POST /api/verdict`、`GET /api/task` 全部能瞬间路由到新题所属研究台。

3. **供 Jenkins 回源查冻结命题（`deploy/web/desk/verdicts.py:resolve_module()` & `deploy/web/handler_get.py:_get_desk_task_module()`）**
   * 当前 `_get_desk_task_module` 正则只放行 `Conjectures.Cuts.(Cut|Refute|Task)[0-9a-f]{24}`，且 `resolve_module` 只查 `goldbach_leases`。
   * 扩展：
     * `_get_desk_task_module` 放宽为合法社区模块名 `Conjectures\.[A-Z][A-Za-z0-9_]*\.[A-Z][A-Za-z0-9_]*`（并保留原有 `Conjectures.Cuts.*`）。
     * `resolve_module(module)` 先查 `goldbach_leases`（兼容 cut/refute）；若未命中，直接查 `dynamic_tasks WHERE module = ?`，返回 `{"kind": "prove", "gap": descriptor, "dynamic": True}`。

4. **缓存实时失效（`deploy/web/board.py`）**
   * 每次发题 / 改文案 / 关题事务提交后，立即调用 `app.invalidate_desk_cache(desk, verdicts=True)`，并实时合并 `dynamic_routes` 到 `desk_routes()` / `TASK_ROUTE`——前台刷新页面 **0 秒看到新题**。

5. **准入白名单（支持热读文件，改完 0 秒生效）**
   * 优先读取 `/credentials/task-publisher-uids`（即宿主机 `/etc/goldbach-web/task-publisher-uids`，每行一个 GitHub 数字 UID，支持 `#` 注释，按文件 `mtime` 自动热加载，**加人删人不用重启容器**）；同时兼容环境变量 `GOLDBACH_TASK_PUBLISHER_UIDS`。
   * 请求头复用 `X-Goldbach-Auth`（`verify_contributor_pass` 验证签名和 90 天有效期 + 检查未被封禁）。

---

### 3.3 HTTP 管理 API（`deploy/dynamic_tasks.py`）

| 方法与路径 | 鉴权 | 功能 |
| :--- | :--- | :--- |
| `POST /api/tasks/manage` | `X-Goldbach-Auth` + 白名单 UID | **创建新题（支持单题或 `change-set.v1` 批量）**。<br>支持 `?dry_run=1` 仅跑预检+Lean校验不入库。校验通过后事务写库、清缓存，返回 `201` + 派生 `module/file` + 题目直达链接。 |
| `PATCH /api/tasks/manage/<task_id>` | `X-Goldbach-Auth` + 白名单 UID | **热更新非冻结元数据**（`plain_statement`、`brief`、`source`、`track`、`imports`、`depends_on`）。严禁修改 `statement` / `module` / `file`。 |
| `POST /api/tasks/manage/<task_id>/close` | `X-Goldbach-Auth` + 白名单 UID | **0 秒下架/关闭领取**（写 `claims_closed = 1`，记录 `reason`，并可选释放尚未提交的活跃租约）。 |
| `POST /api/tasks/manage/<task_id>/reopen` | `X-Goldbach-Auth` + 白名单 UID | 重新开放已关闭的动态题。 |
| `POST /api/routes/manage` | `X-Goldbach-Auth` + 白名单 UID | 动态新增一条研究路线（`id`、双语 `title`/`description`、`feeds`），0 秒挂载到研究地图。 |
| `GET /api/tasks/manage/export?problem=goldbach` | `X-Goldbach-Auth` + 白名单 UID | 导出当前所有动态题 JSON 备份（用于离线备份或审计）。 |

> **可选极简 Web 发题页（`GET /tasks/new`）**：提供一个单页双语表单（选研究台/路线、填 ID + Lean 声明 + 说明，或粘贴 JSON），提交直接调 `POST /api/tasks/manage` 并实时显示 5 秒 Lean 校验结果与新题链接。

---

### 3.4 新题入库前校验流水线（秒级静态 + 5 秒 Lean 真机编译）

在写入 `dynamic_tasks` 之前，必须全部通过以下两道自动检查：

#### 第一道：`goldbach-web` 纯 Python 秒级预检
1. **字段与格式**：`problem` 存在、`id` 匹配 `^L-<problem>-[a-z0-9]+(-[a-z0-9]+)*$`（≤ 64 字符）、双语 `plain_statement`/`brief` 非空、`source` 为合法 `https://` URL、`track` 存在于静态路线或 `dynamic_routes`。
2. **模块与路径派生**：复用 `proof_location(problem, id)` 派生 `module` 和 `file`，校验 `id`、`module`、`file`（忽略大小写）在全站静态题库 + `dynamic_tasks` + `cut_tasks` 中唯一。
3. **全站声明查重**：计算规范化 `statement` SHA-256，与全站静态题、`dynamic_tasks`、`cut_tasks` 比对，重题直接 `409` 并指出已有题号。
4. **依赖与导入检查**：`depends_on` 全部存在于本台（静态 + 动态 + 本批次）且 `TopologicalSorter` 确认无环；`imports` 全部在当前 `verified-imports.json` 中。
5. **基础静态守卫**：拦截 `sorry`、`admit`、`axiom`、双引号 `"`、`«»`、未配对括号。

#### 第二道：Jenkins 轻量 Lean 声明编译校验（3～5 秒）
* 在 Jenkins 核验机（已常驻锁定版 Lean 4.36.0 + Mathlib `.olean` 缓存）新增一个极简只读 HTTP 端点（可复用现有 `receive-webhook.py` 进程，仅多 ~50 行）：
  * **接口**：`POST /check-statement`（用现有 `GOLDBACH_DESK_SECRET` HMAC-SHA256 验签，超时 30 秒）。
  * **执行内容**：在现有无网只读 gVisor/Docker 沙箱里，用 `lake env lean` 编译：
    ```lean
    import Mathlib
    -- 加载 research/check-statement-scope.lean
    set_option autoImplicit false
    #check_statement_scope (<statement>)
    example : Prop := (<statement>)
    ```
  * **返回值**：成功返回 `{"ok": true, "elapsed_ms": 2840}`；编译失败返回 `{"ok": false, "diagnostic": "<Lean 精确报错>"}`。
  * **可选防平庸扩展位**：如需防止水题，可加一个配置开关，在同一次编译里附带检查 5 秒内是否被 `by first | simp | omega | ring | linarith | norm_num` 秒杀。

---

### 3.5 CLI 改动（`tools/cli/`）

#### ① 放行 DB 动态题（`tools/cli/catalogue.py`，约 15 行）
* 当前 `matching_task(gap, expected, kind, problem)` 在本地 `git show HEAD:research/gaps.json` 找不到 `expected` 时，只放行 `L-<problem>-cut-<24hex>`。
* 改为：如果服务端返回的 `gap` 带 `"dynamic": true`（且 `id` 匹配 `^L-<problem>-[a-z0-9-]+$`、`module` 匹配 `proof_location(problem, id)`、`file == "lean/" + module.replace(".", "/") + ".lean"`），直接放行，**不再要求它出现在本地 Git 的 `gaps.json` 中**！
* 效果：**答题者连 `git pull` 都不用频繁跑**，服务端刚发的新题，答题者直接 `goldbach.py prepare <ID>` → 写证明 → `goldbach.py submit --gap <ID>` 就能一次通过！

#### ② 新增发题管理命令（`tools/cli/task_manage.py` + `entrypoint.py`）

```bash
# 1. 一键发题（单题 JSON 或 change-set.v1.json，5 秒后即刻上线）
python tools/goldbach.py task add --file split.json

# 2. 命令行直接传参发一题（适合拆题 Agent 直接调）
python tools/goldbach.py task add \
  --problem goldbach --route minor-truncation \
  --id L-goldbach-pointwise-square-split \
  --statement "∀ a b : ℂ, (a + b)^2 = a^2 + 2 * a * b + b^2" \
  --zh "两个复数之和的平方展开。" \
  --en "Expand the square of a sum of two complex numbers." \
  --brief-zh "用环恒等式验证。" \
  --brief-en "Prove via ring identity." \
  --program correlation --source "https://arxiv.org/abs/2607.27282v2"

# 3. 仅跑预检 + Lean 声明检查，不入库
python tools/goldbach.py task add --file split.json --dry-run

# 4. 0 秒改文案 / 补推荐导入
python tools/goldbach.py task update L-goldbach-pointwise-square-split \
  --brief-zh "新版提示..." --imports Conjectures.Goldbach.PrimeWeightExtraction

# 5. 0 秒下架误发的题
python tools/goldbach.py task close L-goldbach-pointwise-square-split --reason "已被更强引理替代"

# 6. 动态新建一条研究路线
python tools/goldbach.py route add --problem goldbach --id signed-window \
  --title-zh "有符号窗口" --title-en "Signed windows" \
  --desc-zh "比较移位与原目标误差" --desc-en "Compare shifted and original errors" \
  --feeds minor-truncation
```

---

### 3.6 Jenkins 核验与发布侧改动（共 3 个文件，总计 ~70 行）

这是彻底脱离 `gaps.json` 的最后一公里，改动极其精准：

#### ① `deploy/jenkins/prepare_proof.py`（改动 ~10 行）
原本第 58～71 行和第 170～176 行只对 `Conjectures.Cuts.*` 回源查 Desk：
```python
# 现状（仅放行 Cuts 前缀）：
if module.startswith("Conjectures.Cuts.") and not any(g["file"] == file for g in gaps):
    receipt = generated_task(module)
```
改为：**只要本地 `gaps.json` / `problems.json` 里查不到这个 `file`，且 `module` 满足 `PROOF_MODULE`（`Conjectures.*`），就统一调 `desk_task(module)` 向 `goldbach-web` 的 `/api/desk/task?module=...` 获取冻结描述符**，并写入临时的 `/input/gaps.json` 交给 `outside-guard.mjs` 校验！
* `outside-guard.mjs`、Lean 编译器、`checklemma` **全部一行不用改**！

#### ② `deploy/jenkins/merge_proofs.py`（改动 ~10 行）
原本第 123～139 行 `resolve_record_target(record, base)`：
```python
# 现状：非 Conjectures.Cuts.* 必须查本地 gaps.json，查不到就抛 SkipMerge
gap = task(base, record["lemma_id"])
```
改为：当 `record` 中带有已签名的 `module` 且在本地 `gaps.json` 查不到 `lemma_id` 时，向 `goldbach-web` 的 `/api/desk/task?module=<module>` 核对 `gap["id"] == record["lemma_id"]` 与 `gap["module"] == module`，通过后按 `lean/<module_path>.lean` 正常将已验证的 `.lean` 证明文件提交到 GitHub `main` 并回写 `verified-imports.json`！
* **结果**：动态题被证明后，证明源码依然像以前一样自动归档进 GitHub `main`、获得官方绿勾、并被全站其他题目 `import` 复用！

#### ③ `deploy/jenkins/receive-webhook.py`（新增 ~50 行）
在现有的接收服务上增加 `POST /check-statement`（HMAC 验签），在现有无网只读沙箱跑 3～5 秒的 `lake env lean` 声明检查并返回 JSON。

---

## 4. 运维配置（极简，仅 2 项）

相比 PR 方案砍掉了 GitHub App、Workflow、合并白名单等一堆东西，现在**只需 2 处极简配置**：

1. **发题白名单文件（热读，改完 0 秒生效，不重启容器）**
   在生产机 `/etc/goldbach-web/task-publisher-uids` 写入允许发题的 GitHub 数字 UID：
   ```text
   # 每行一个 GitHub 数字 UID
   12345678  # 你的账号
   87654321  # 拆题 Agent 账号
   ```
2. **声明校验地址（配进 `/etc/goldbach-web-compose/prod.env`）**
   ```ini
   GOLDBACH_STATEMENT_CHECK_URL=https://<jenkins-receiver>/check-statement
   ```
   （共用现成已挂载的 `/credentials/webhook` 做 HMAC 签名，无需新建任何密钥！）

---

## 5. 数据备份、安全与边界

1. **防错删 / 防丢失**：
   * `dynamic_tasks` 随 `verdicts.sqlite3` / `<slug>.sqlite3` 自动纳入你们现有的 `goldbach-db-backup.service` 定时一致备份（见 `ops/compose/PROD_CUTOVER.md`）。
   * 随时可用 `GET /api/tasks/manage/export` 导出纯 JSON 快照存档。
2. **防乱改冻结命题**：
   * 代码层与数据库层双重禁止修改已发布题目的 `statement`、`module`、`file`；若数学陈述本身有误，只能 `task close` 关掉旧 ID，再用新 ID 发修正版（保留历史裁决完整性）。
3. **双槽发布与热重载兼容**：
   * `goldbach-web` 蓝绿双槽共享同一个挂载的 `/state` 目录；`dynamic_tasks` 存在 `/state` 的 SQLite 中，**代码升级切槽或上游快照切换时，所有动态题 100% 持久保留、绝不丢失**。
4. **可平滑升级到社区开放**：
   * 以后如果要对社区高声誉用户开放自助发题，只需把白名单校验扩展为“白名单 OR 已通过 ≥ N 题 + 日配额”，并在 `check-statement` 里打开 5 秒防平庸检查 + 24h 防自证冷却，架构无需任何重构。

---

## 6. 改动清单与推荐落地顺序

| 阶段 | 仓库 / 服务器 | 文件 | 工作量 |
| :--- | :--- | :--- | :--- |
| **Step 1** | `goldbach-web` | 新增 `deploy/dynamic_tasks.py`；接入 `reductions.py`、`server.py`、`verdicts.py`、`handler_get.py`、`handler_post.py`、`board.py` | 核心后端 + 单元测试（~600 行） |
| **Step 2** | `goldbach-web` | 新增 `tools/cli/task_manage.py`；更新 `tools/cli/catalogue.py`、`entrypoint.py` | CLI 发题/改题/关题 + 放行动态题（~250 行） |
| **Step 3** | Jenkins（`goldbach-proofs`） | `deploy/jenkins/prepare_proof.py`、`merge_proofs.py`、`receive-webhook.py` | 核验/发布回源动态题 + `/check-statement` 接口（~80 行） |
| **Step 4（可选）** | `goldbach-web` | 新增极简发题网页 `GET /tasks/new` | 给不习惯 CLI 的人用（~120 行） |
