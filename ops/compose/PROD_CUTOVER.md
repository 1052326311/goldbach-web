# Production Dual-Slot Cutover & 0.1s Rollback Runbook (`47.108.30.3`)

## Architecture
- **Pre-warmed isolated directory**: `/opt/goldbach-web-compose/` (completely separate from legacy `/opt/goldbach-web/`).
- **Image**: `goldbach-prod:runtime` (built from `Goldbach-Proofs/goldbach-web` `main`, `mem_limit: 1024m`, `network_mode: none`, `read_only: true`).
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
3. Point `STATE_DIRECTORY=/var/lib/goldbach-web` and `CREDENTIALS_DIRECTORY=/etc/goldbach-web` in `/etc/goldbach-web-compose/prod.env`, start the `blue` slot, and verify `/health` over `/opt/goldbach-web-compose/blue/site.sock`.
4. Update Nginx `proxy_pass` from `https://127.0.0.1:8443` to `http://unix:/opt/goldbach-web-compose/active.sock:`, then run `sudo nginx -t && sudo systemctl reload nginx`.
5. Stop (do NOT delete) legacy `goldbach-web.service` so it remains cold-standby.

## Emergency Rollback (<10s back to legacy OR 0.1s between blue/green slots)
- **Dual-slot 0.1s rollback (between `blue` and `green`)**:
  ```bash
  sudo ln -sfn green/site.sock /opt/goldbach-web-compose/.next && sudo mv -Tf /opt/goldbach-web-compose/.next /opt/goldbach-web-compose/active.sock
  ```
- **Full fallback to legacy `goldbach-web.service` (<10s)**:
  ```bash
  sudo systemctl start goldbach-web.service
  sudo cp -a /var/backups/goldbach.tech.pre-compose.bak /etc/nginx/sites-enabled/goldbach.tech
  sudo nginx -t && sudo systemctl reload nginx
  ```
