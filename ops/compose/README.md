# Staging releases

The host runs the public data mirror and the release controller. Each release mounts a pinned code directory and the content mirror read-only. The two web slots have no network interface beyond loopback. Nginx reaches the active slot through a Unix socket. Only the staging sandbox database and the slot socket directory are writable. Keep the GitHub status publisher and its credential outside both slots.

The operator installs the controller, Compose file and runner from a reviewed revision. Build the runtime from the repository root with `docker build -f ops/compose/Dockerfile -t goldbach-staging:runtime .`. Set the host paths in the staging environment file. A systemd timer invokes `control.py update` every minute. Each successful candidate records its exact SHA and retains the other slot for rollback.

Run `sudo systemctl start goldbach-compose-rollback.service` to switch to the preceding healthy slot. The controller holds that rollback until the remote dev SHA changes or the operator runs `sudo systemctl start goldbach-compose-resume.service`.

Production publishes only the projected public SQLite views. Its read-only SSH principal may return the current digest or one immutable compressed bundle. The staging puller skips an unchanged digest and keeps the latest three verified snapshots. Only the isolated business database accepts staging writes.

For a data-only rollback, run `sudo systemctl start goldbach-public-rollback.service`. The puller holds the rejected generation until production advertises a new digest. A failed checksum, broken SQLite image, or failed integrity check leaves the serving database in place.
