# Production Dual-Slot Cutover & 0.1s Rollback Runbook (`47.108.30.3`)

## Architecture
- **Pre-warmed isolated directory**: `/opt/goldbach-web-compose/` (completely separate from legacy `/opt/goldbach-web/`).
- **Image**: `goldbach-prod:runtime` (built from `Goldbach-Proofs/goldbach-web` `main`, `mem_limit: 1024m`, `read_only: true`, `network_mode: host` for loopback proxy `127.0.0.1:7890` to `github.com` OAuth while binding zero TCP ports — inbound enters solely via the bind-mounted Unix socket).
- **Dual slots**: `blue` (`/opt/goldbach-web-compose/blue/site.sock`) and `green` (`/opt/goldbach-web-compose/green/site.sock`), switched atomically via `/opt/goldbach-web-compose/active.sock` (~0.1s).

## Stage B Cutover (Low-Traffic Window, After Team Rehearsal)
1. Run an immediate consistent SQLite backup & verify:
   ```bash
   sudo systemctl start goldbach-db-backup.service
   sudo /usr/bin/python3 /usr/local/sbin/goldbach-db-backup.py --verify-latest
   ```
2. Back up live Nginx site config:
   ```bash
   sudo cp -a /etc/nginx/sites-enabled/goldbach.tech /var/backups/goldbach.tech.pre-compose.bak
   ```
3. Ensure `ops/content.py` (`goldbach-data.timer`) refreshes `/opt/goldbach-web-compose/data` (catalogue + `verified-imports.json` + `fact-graph.sqlite`), set `STATE_DIRECTORY=/var/lib/goldbach-web`, `CREDENTIALS_DIRECTORY=/etc/goldbach-web`, `GOLDBACH_GITHUB_CLIENT_ID`, `GOLDBACH_INITIAL_ADMIN_PROFILE`, and `GOLDBACH_SHARED_REWARDS=0` in `/etc/goldbach-web-compose/prod.env`, start the `blue` slot, and verify `/health` over `/opt/goldbach-web-compose/blue/site.sock`.
4. Stop & disable legacy `goldbach-site-release.timer` and stop (do NOT delete) legacy `goldbach-web.service` so it remains cold-standby and does not compete for SQLite WAL locks.
5. Update Nginx `proxy_pass` from `https://127.0.0.1:8443` to `http://unix:/opt/goldbach-web-compose/active.sock:` and widen the cached logo regex to `^/sponsors/logo/[1-9][0-9]{0,15}(?:-[0-9]{1,16})?\.png$`, then run `sudo nginx -t && sudo systemctl reload nginx`.

## Emergency Rollback (<10s back to legacy OR 0.1s between blue/green slots)
- **Dual-slot 0.1s rollback (auto-select opposite slot + health-gate before switching)**:
  ```bash
  CUR=$(readlink /opt/goldbach-web-compose/active.sock)
  TARGET=$([ "$CUR" = "blue/site.sock" ] && echo green || echo blue)
  curl --unix-socket "/opt/goldbach-web-compose/$TARGET/site.sock" -fsS http://localhost/health >/dev/null \
    && sudo ln -sfn "$TARGET/site.sock" /opt/goldbach-web-compose/.next \
    && sudo mv -Tf /opt/goldbach-web-compose/.next /opt/goldbach-web-compose/active.sock \
    && echo "Rolled back active.sock -> $TARGET/site.sock"
  ```
  > If the standby slot fails `/health` (or is stale/stopped), do **not** flip `active.sock`; execute the `<10s` legacy fallback below immediately.
- **Full fallback to legacy `goldbach-web.service` (<10s)**:
  ```bash
  sudo systemctl start goldbach-web.service
  sudo cp -a /var/backups/goldbach.tech.pre-compose.bak /etc/nginx/sites-enabled/goldbach.tech
  sudo nginx -t && sudo systemctl reload nginx
  ```
