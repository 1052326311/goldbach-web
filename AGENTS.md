# goldbach-web 协作说明

- 上线一律走 CI 发布流程：PR → `dev`（自动部署预发）→ PR `dev` → `main`（必检 `web/checks` + `staging/health`）→ 双槽自动切槽。不要手动修改服务器上的 release 目录、槽位或运行时代码。
- 发布、回滚、服务器凭据与已知坑见 [.agents/skills/goldbach-web-release/SKILL.md](.agents/skills/goldbach-web-release/SKILL.md)。
- 凭据只放服务器环境（Compose 的 `prod.env` / systemd 的 `EnvironmentFile`），仓库与 PR 里不出现 token；新增环境变量要同步 `ops/compose/compose.prod.yaml` 的 `environment:` 透传。
- 改 `deploy/src/js/**`、`deploy/src/css/**`、`tools/cli/**` 后运行 `python tools/build_assets.py`，并让 `--check` 通过；改 `deploy/site.css` 前先确认 CDN 回执（`deploy/web/published-images.json`）。
- 本地检查用 `bash ops/check.sh`；页面或接口改动要在预发或线上用 `/health` 的 `site_revision` 核对后再汇报。
