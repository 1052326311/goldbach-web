# Goldbach Web

Goldbach's web runtime is released from this repository. The proof catalogue and Lean sources are read from the upstream proof repository. Runtime claims, verdicts and points stay in the environment's databases.

## Data

The independent data timer fetches branch refs into a bare Git store. It publishes the catalogue, roadmap and verified import index under an atomic `current` link and retains four snapshots by default. Historical Lean files stay in Git. The index is generated upstream by CI and is absent from the upstream Git tree. The synchronizer checks its SHA-256 entries against merged Lean blobs before publishing them. An incomplete sync leaves the previous snapshot active.

`/versions` compares two branches or full commit IDs. Its API exposes paginated file and line statistics, per-file Lean patches and versioned catalogue or source content. Claims, verdicts, points and presence belong to the database and are excluded from snapshots.

## Development and release

Install Python 3.13, Git, Node and the packages in `requirements.txt`. Run `ops/check.sh` for the independent checks. The large-catalogue integration suite uses `GOLDBACH_TEST_DATA` pointing to a data snapshot. Cross-project proof tests additionally require `GOLDBACH_TEST_CI_TREE` pointing to a separate upstream checkout.

Configure the data service with `DATA_ROOT` and run `ops/content.py` before starting a site. Each site needs its own database, credentials and publisher directories. The credentials directory contains a random webhook secret and, for staging, a `staging-basic` file with a unique username and password separated by a colon. Use restrictive permissions. The gateway listens on loopback. A remote deployment needs its own TLS endpoint in front.

`ops/release.py` checks the environment's branch with `git ls-remote` every 60 seconds. Staging follows `dev`; production follows `main`. A separate listener tests the candidate's health and exact release SHA before switching new requests. Active requests drain through the old process. Failure keeps the last healthy release serving and records the rejected SHA in the status and event journal. Each environment retains four release directories. Data synchronization and application release use separate stores and locks.

Send changes to `dev`, verify staging, and merge a reviewed `dev` → `main` PR. Example Linux units and settings are under `ops/`. The web service user needs read-only access to data and write access only to its own state. For a remote installation give each environment a separate host, account, secrets and database.

Upstream runtime baseline: `5434804ef9bec40816ca6d4a1642182a5bdf5615` in CGandGameEngineLearner/goldbach-proofs.

### Public images and frontend releases

The CDN is `https://static.goldbach.tech` and the private OSS bucket is `goldbach-web` in Beijing. Users submit logos through their signed-in session. SQLite retains the normalized PNG and its revision. Public pages select the currently approved revision.

Enable `GOLDBACH_UPLOADS_CDN=1` in production to manage logo objects. A background worker uploads the public PNG to `uploads/sponsors/<id>-<revision>.png`, verifies its bytes through the CDN, then makes the CDN URL available to the page. Until then the origin serves the public image. Editing, moving or withdrawing a revision retires the old object. The worker deletes it from OSS and submits a file-level CDN purge. SQLite records progress across restarts. Blue and green serialize their cloud writes without locking the moderation database during network calls. The first run adopts and verifies the migrated objects, including withdrawals made before rollout. Purges propagate asynchronously and browser copies expire according to their cache headers.

`GOLDBACH_IMAGE_CDN` defaults to `1` in production and `0` locally and in staging. The reader can still serve previously published images when the worker is disabled. For a display rollback, leave the worker running to clean up withdrawals and set both `GOLDBACH_IMAGE_CDN=0` and `GOLDBACH_STATIC_CDN=0`. Staging and local website processes never run the production publisher.

**Local build and upload.** Run `bash deploy/upload-assets.sh --dry-run` to inspect the object list, then `bash deploy/upload-assets.sh` to build and publish. The equivalent Python command is `python tools/build_assets.py --upload`. Set `GOLDBACH_PUBLISH_ASSETS=1` to publish on normal builds in an already configured local publisher environment. The launcher can read the ignored `deploy/.env` and `deploy/.env.publisher` or use `GOLDBACH_CDN_CONFIG` and `GOLDBACH_PUBLISHER_CONFIG` to select existing files. `--check` and `--dry-run` run offline.

Each release includes public JS, CSS, images and invitation QR codes under `assets/site/<content-hash>/`. The publisher verifies MIME type and exact bytes over HTTPS before recording success. A repeated release checks the public copies and repairs missing objects. A local upload also writes `index.html` and `index-<content-hash>.html` in `.local/preview/`. Override this location with `--preview-dir` or `GOLDBACH_PREVIEW_DIR`. Previews use the signed-out homepage renderer and temporary state. Set `GOLDBACH_PREVIEW_BASE_URL` for site navigation and `GOLDBACH_PREVIEW_DATA` for an optional catalogue containing `gaps.json` and `problems.json`. Account forms, private previews and API calls stay on the website origin. The original `python tools/publish_image_assets.py` command still verifies the migrated image bundle. Its `--upload` option updates that bundle and its tracked receipt.

**Production.** Rebuild the runtime image with the updated `requirements.txt` and install the reviewed Compose file. Set `GOLDBACH_PUBLISH_ASSETS=1` for frontend publication and `GOLDBACH_UPLOADS_CDN=1` for moderated logos. Both cloud writers default to off. Compose runs the static publisher before the candidate web service starts and keeps its manifest in the slot's writable `.static-cdn/` directory. The host branch watcher also publishes before selecting a new backend. A failed publication leaves the serving slot in place. Immutable URLs and release-specific manifests support rollback.

Store `oss-publisher.json` in `ASSET_CREDENTIALS_DIRECTORY` for the Compose asset job and `oss-media.json` in the website's `CREDENTIALS_DIRECTORY`. Make each file readable by its service UID. For the host branch watcher, put `oss-publisher.json` in its credentials directory. The JSON accepts `OSS_ACCESS_KEY_ID`, `OSS_ACCESS_KEY_SECRET` and optional `OSS_SESSION_TOKEN`, or a single `GOLDBACH_OSS_ECS_ROLE` field. The local launcher also accepts these environment variables. Grant the static identity `oss:PutObject` on `goldbach-web/assets/site/*`. The media identity needs `oss:PutObject` and `oss:DeleteObject` on `goldbach-web/uploads/sponsors/*`, plus `cdn:RefreshObjectCaches` on `acs:cdn:*:<account-id>:domain/static.goldbach.tech`. Verification reads through the public CDN URL. [Alibaba Cloud file refresh permissions](https://help.aliyun.com/zh/cdn/developer-reference/api-cdn-2018-05-10-refreshobjectcaches)

Staging runs the unit and static checks before activating a new commit. Set `PUBLISH_GITHUB_STATUS=1` to publish `web/checks` using an authorized GitHub CLI on the release host. The optional Actions equivalent is under `ops/examples/`.

For protected promotion, run `ops/staging_status.py` with the staging release directory and a GitHub identity allowed to post commit statuses. Require both `web/checks` and `staging/health` on main. A failed health check posts a failing status even when unit tests passed.
