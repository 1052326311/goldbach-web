---
name: goldbach-web-release
description: Release goldbach-web to staging or production, verify the deployed revision, configure server-side credentials, or roll back. Use when merging a web change, checking whether dev or main is live, editing the Compose or systemd environment, configuring the Afdian donation sync, or debugging a CDN/asset receipt or bundle-drift failure.
---

# goldbach-web 发布

两条流水线都是自动的：**合 PR 就是发布**，不要手动改服务器上的 release 目录或拉代码。

| 环境 | 触发 | 生效时间 | 核对 |
| --- | --- | --- | --- |
| 预发 `staging.goldbach.tech` | PR 合入 `dev` | ~1–2 分钟 | `/health` 的 `site_revision` = 合并提交 SHA |
| 正式 `www.goldbach.tech` | PR `dev` → `main`，必检 `web/checks` + `staging/health` | ~2–4 分钟 | 同上；`catalogue_revision` 是上游 proof 仓库的 SHA |

正式环境跑双槽 Compose（`goldbach-prod-blue/green-web-1`，`active.sock` 原子切换），由边缘机 `goldbach-prod-release.timer` 每 2 分钟核对 `main` 的 CI 结果后自动切槽。回滚：边缘机 `sudo /usr/local/sbin/goldbach-prod-slot.sh rollback`，状态 `... status`，恢复自动发布 `... --resume`。

## 标准动作

1. 改动 → PR 到 `dev`；`gh pr checks <n> --watch`。刚开 PR 时可能短暂报 `no checks reported`，等 20–30 秒再试。
2. 合并后轮询预发：`curl -s https://staging.goldbach.tech/health` 的 `site_revision` 直到等于合并 SHA，再打开页面看实际效果。
3. `dev` → `main` PR：`staging/health` 由预发机异步回写，合完 dev 后可能要等 3–5 分钟；它未出现时 `mergeStateStatus=BLOCKED`（这是缺状态，不是冲突）。两个检查都绿后合并。
4. 轮询正式 `/health` 到合并 SHA，然后打开页面与相关接口核对数字。

预发是**公开数据快照**环境：页面能验证布局与代码路径，但不保证业务数据（例如捐赠）齐全，看到空态先确认是数据源而不是代码。

## 服务器凭据（只在服务器环境，绝不进仓库）

- Compose（正式）：值写 `/etc/goldbach-web-compose/prod.env`（root 600），并且要在 `ops/compose/compose.prod.yaml` 的 `environment:` 里显式透传，否则容器收不到。改完下一次发布重建容器才生效。单独校验可用 `SLOT_PATH=/tmp/x docker compose -f ... --env-file ... config`（`SLOT_PATH` 平时由发布脚本注入）。
- systemd（`ops/systemd/` 里的样例）：值写 `/etc/goldbach-web/<instance>.env`。
- 爱发电捐赠：`AFDIAN_USER_ID` / `AFDIAN_TOKEN`（后台线程每 5 分钟对账，`GOLDBACH_AFDIAN_SYNC_SECONDS` 可调，最小 60），`GOLDBACH_DONATIONS=0` 隐藏整块。手动排查 `python ops/afdian.py status|sync`。Webhook `POST /api/sponsors/afdian` 验签后入库，无签名的后台测试请求回 `{"ec":200,"em":"unsigned"}` 且不入库。

凭据轮换后要同时改服务器 env 并让进程重建（Compose 发布一次或重启对应 unit），否则线上仍用旧值。

## 资源、CDN 与打包

- `deploy/site.css` 被 `deploy/web/published-images.json` 回执固定：改它必须先用 OSS 凭据 `python tools/publish_image_assets.py --upload`（或 `bash deploy/upload-assets.sh`）上传新 bundle 并提交回执，否则 `tests/test_image_cdn.py` 会失败。只加一个区块样式时，避开共享 bundle 的内联方式见 `deploy/donations.css`（由 `donations.py` 读入注入 `<head>`）。
- 改 `deploy/src/js/**`、`deploy/src/css/**`、`tools/cli/**` 后必须 `python tools/build_assets.py` 重新生成 `deploy/site.js`、`deploy/site.css`、`tools/goldbach.py`；`--check` 必须通过。Windows 工作区若是 CRLF，`--check` 会误报，先归一化或改用 LF worktree。
- 新增静态文件要同时登记 `deploy/web/storage.py` 的 `ASSETS`/`VERSIONED_ASSETS`（需要 CDN 时再登记 `deploy/web/static_release.py` 的 `EXTRA_FILES`）。

## 验证清单

- CI 同款：`bash ops/check.sh`；局部至少跑改动相关的 `python -B -m unittest deploy.test_*`、`node --test deploy/tests/*`、`python tools/build_assets.py --check`。
- 线上：`/health` 的 SHA、目标区块是否渲染、相关 JSON 接口是否返回预期数据、合计数字与数据源一致。
- 汇报时给出合并 SHA、实际改动、线上核对结果和回滚手段；不要贴 token。

更细的命令与已知坑见 [发布运行手册](references/release.md)。
