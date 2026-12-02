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

Staging runs the unit and static checks before activating a new commit. Set `PUBLISH_GITHUB_STATUS=1` to publish `web/checks` using an authorized GitHub CLI on the release host. The optional Actions equivalent is under `ops/examples/`.

For protected promotion, run `ops/staging_status.py` with the staging release directory and a GitHub identity allowed to post commit statuses. Require both `web/checks` and `staging/health` on main. A failed health check posts a failing status even when unit tests passed.
