# Goldbach v3 — 零耦合 L3 独立证明与拆题平台

彻底脱离老域名（`www.movan.tech`）、老单体（`/opt/goldbach-web`）、Jenkins（`18080`）、双机 8 步 HMAC 回调、`gh` CLI、GitHub App 与反向 SSH 隧道的全新 Clean-Room 实现。

## 核心架构

- **`server/` (`gb-server`)**：唯一控制面 & 权威数据源（纯 Python 3 标准库 + SQLite WAL）。
  - 自建 `Bearer` API Token 鉴权（`admin` / `publisher` / `contributor` / `worker`）
  - 权威题库（历史基线 + 动态发题/改题/关题 + 动态 Cut 拆题与自动装配）
  - 一步交题（单文件 / 最多 64 文件目录直传，同事务落盘入队）
  - 权威已验证明库（本地存储 + 实时自产 `/verified-imports.json`）
  - 统一校验策略下发（`/api/v1/policy`）与内置实时看板（`/`）
- **`worker/` (`gb-worker`)**：主动出站 HTTPS Pull 模式轻量执行器。
  - 复用 `114.55.113.128` 现成 Lean 4.36.0 + Mathlib + `outside-guard.mjs` + Docker `runc` + Leck v0.3.5
  - 统一处理 `verify`（交题核验）、`check_statement`（发题 5 秒声明检查）、`assembly`（Cut 自动装配）
  - 杭州 6 台 ECS 只要能出网访问主站 HTTPS 即可直接接入，无需反向 SSH 隧道
- **`cli/gb.py`**：全新单文件、零三方依赖交题与拆题工具（无 `gh`、无本地 git 强绑，直接托管在 `GET /downloads/gb.py`）
- **`scripts/import_seed.py`**：一次性从现有 `gaps.json` / `problems.json` / `verified-imports.json` / `lean/Conjectures/` 导入数学资产
- **`deploy/`**：`gb-server.service`、`gb-worker.service`、Nginx 配置与切换脚本

## 快速本地启动与测试

```bash
# 1. 启动服务端
python -m server.app --state ./dev-state --host 127.0.0.1 --port 8787

# 2. 签发测试 Token
python -m server.admin --state ./dev-state token issue --handle alice --scopes admin,publish,submit
python -m server.admin --state ./dev-state token issue --handle worker-1 --scopes worker

# 3. 启动 Mock Worker（生产使用 --engine leck）
python -m worker.runner --url http://127.0.0.1:8787 --token <WORKER_TOKEN> --engine mock --name worker-1

# 4. 使用全新 CLI 拆题与交题
python cli/gb.py login --url http://127.0.0.1:8787 --token <USER_TOKEN>
python cli/gb.py tasks
python cli/gb.py submit <TASK_ID> path/to/Proof.lean --model gpt-5.4 --harness codex --wait
```
