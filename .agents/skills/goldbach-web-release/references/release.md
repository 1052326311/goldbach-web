# goldbach-web 发布运行手册

## 常用命令

```bash
# 预发：合并 dev 后等预发切换
gh pr merge <n> --merge
until [ "$(curl -fsS https://staging.goldbach.tech/health | python3 -c 'import json,sys;print(json.load(sys.stdin)["site_revision"])')" = "$(git rev-parse origin/dev)" ]; do sleep 15; done

# 正式：dev -> main（需要 web/checks 与 staging/health）
gh pr create --base main --head dev --title "release: <主题>" --body "<变更与验证>"
gh pr checks <n> --watch --interval 20
gh pr merge <n> --merge
until [ "$(curl -fsS https://www.goldbach.tech/health | python3 -c 'import json,sys;print(json.load(sys.stdin)["site_revision"])')" = "$(git rev-parse origin/main)" ]; do sleep 15; done
```

边缘机（`47.108.30.3`，SSH 别名 `movan-tech`，root）上的运维命令：

```bash
sudo /usr/local/sbin/goldbach-prod-slot.sh status     # 当前槽位、SHA、/health
sudo /usr/local/sbin/goldbach-prod-slot.sh rollback   # 切回上一槽位并写 hold_sha
sudo /usr/local/sbin/goldbach-prod-release.py --resume # 回滚后恢复自动发布
```

## 凭据落点

- 正式（Compose）：`/etc/goldbach-web-compose/prod.env`，root 600，备份成 `prod.env.bak-<原因>-<时间>`；同时在 `/opt/goldbach-web-compose/compose.prod.yaml`（以及仓库 `ops/compose/compose.prod.yaml`）的 `environment:` 透传变量。发布脚本用 `--env-file` 读取它，容器重建后生效。
- 预发：预发机（`staging.goldbach.tech` 的反代目标）上的服务环境文件，例如 systemd 的 `EnvironmentFile=`；改完 `systemctl restart` 对应 unit。注意预发机与边缘机是两台，`mengyao-origin.goldbach.tech` 在公网 DNS 上可能解析到边缘 IP。
- 仓库里永远只有变量名，没有值；`git log -S` 检查是否误提交过 token。

## 已知坑

| 现象 | 原因 | 处理 |
| --- | --- | --- |
| 合并后立刻 `no checks reported` | 工作流尚未创建 run | 等 20–30 秒 |
| `mergeStateStatus=BLOCKED` 但两个 check 都绿 | `staging/health` 还没为新 SHA 回写 | 等 3–5 分钟再合并 |
| `build_assets.py --check` 报 drift 但 `git diff` 只剩换行 | Windows CRLF checkout | 归一化为 LF 或换 LF worktree 再验 |
| `tests/test_image_cdn.py` 因 `site.css` 哈希失败 | `published-images.json` 回执未随共享 bundle 更新 | 用 OSS 凭据重新 `publish_image_assets.py --upload`，不要手改回执 |
| 单独跑某测试模块通过，全量跑失败 | 既有用例会全局 patch `time.time`（`deploy/test_desk.py` 的并发用例） | 新测试自带固定时钟，不读 `time.time()` |
| `/api/donations` 空、页面空态 | 该环境没有 `AFDIAN_USER_ID`/`AFDIAN_TOKEN` | 配服务器 env 并重建进程，然后 `python ops/afdian.py status` 确认 |
| Webhook 面板显示失败 | 面板要求返回 `{"ec":200}` | 无签名测试请求已回 200；坏签名回 `400005` 是预期 |

## 上线汇报模板

- 合并 SHA（`main`）与线上 `/health` 的 `site_revision`
- 实际改动（文件/区块）与可见效果
- 核对过的数字或接口返回
- 回滚方式与凭据位置（不含值）
