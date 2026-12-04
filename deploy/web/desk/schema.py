"""研究台 SQLite 表结构初始化、增量列迁移与索引管理。

【设计意图】
直接回应「表结构与业务逻辑深度耦合」痛点：把所有 `CREATE TABLE`、`ALTER TABLE` 增量迁移、索引构建和历史数据回填集中到独立模块，业务模块只管读写、不再掺杂建表逻辑。

【核心实现】
- `init_moderation_db()`：初始化跨研究台共享的 `actor-moderation.sqlite3`（身份映射表、惩罚状态表、封禁事件表）。
- `init_desk_db()`：初始化单个猜想研究台库（租约、提交、裁决、积分调整、额外证明、拆题树、工作台心跳等全部表与索引），并自动补齐历史开放时间与结算积分。
"""

from contextlib import closing
import sqlite3
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .protocol import NO_RESEARCH_DEADLINE


def init_moderation_db(moderation_db):
    with closing(sqlite3.connect(moderation_db)) as mconn, mconn:
        mconn.execute("PRAGMA journal_mode=WAL")
        mconn.executescript("""
            CREATE TABLE IF NOT EXISTS actor_identities (
                github_uid INTEGER PRIMARY KEY,
                handle TEXT NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS actor_identities_handle ON actor_identities(handle);
            CREATE TABLE IF NOT EXISTS actor_bans (
                actor_key TEXT PRIMARY KEY,
                github_uid INTEGER,
                handle TEXT,
                reason TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                expires_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS actor_strikes (
                actor_key TEXT PRIMARY KEY,
                github_uid INTEGER,
                handle TEXT NOT NULL,
                strikes INTEGER NOT NULL DEFAULT 0,
                last_strike_at INTEGER NOT NULL,
                decayed_at INTEGER NOT NULL
            );
        """)


def init_desk_db(desk, openings):
    """Initialize and migrate the desk SQLite database, returning the gap openings dict."""
    with closing(sqlite3.connect(desk.db_path)) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS goldbach_check_failures (
                run_id INTEGER PRIMARY KEY, at INTEGER NOT NULL, gap TEXT NOT NULL,
                handle TEXT NOT NULL, pr INTEGER NOT NULL, head TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS goldbach_leases (
                token_hash TEXT PRIMARY KEY,
                gap TEXT NOT NULL,
                statement_sha256 TEXT NOT NULL,
                handle TEXT NOT NULL,
                ip_key TEXT NOT NULL,
                claimed_at INTEGER NOT NULL,
                expires_at INTEGER NOT NULL,
                absolute_expires_at INTEGER NOT NULL,
                pr INTEGER,
                head TEXT,
                submitted_at INTEGER,
                run_id INTEGER UNIQUE,
                checking_at INTEGER,
                released_at INTEGER,
                release_reason TEXT,
                finished_at INTEGER,
                verdict TEXT CHECK(verdict IN ('ACCEPTED', 'REJECTED'))
            );
            CREATE INDEX IF NOT EXISTS goldbach_leases_ip_time
                ON goldbach_leases(ip_key, claimed_at);
            CREATE UNIQUE INDEX IF NOT EXISTS goldbach_leases_authorized_head
                ON goldbach_leases(pr, head) WHERE run_id IS NOT NULL;
        """)
        conn.executescript(reductions.SCHEMA)
        columns = {row[1] for row in conn.execute("PRAGMA table_info(goldbach_leases)")}
        if "kind" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kind TEXT NOT NULL DEFAULT 'prove'")
        if "target_module" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN target_module TEXT")
        if "last_polled_at" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN last_polled_at INTEGER")
        # Additive migration keeps existing leases/verdicts and old clients usable.
        for column in ("model", "harness", "harness_version"):
            if column not in columns:
                conn.execute(f"ALTER TABLE goldbach_leases ADD COLUMN {column} TEXT NOT NULL DEFAULT 'unknown'")
        if "agent_reported" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN agent_reported INTEGER NOT NULL DEFAULT 0")

        conn.execute("CREATE INDEX IF NOT EXISTS lease_target_module ON goldbach_leases(target_module)")
        conn.execute("CREATE INDEX IF NOT EXISTS lease_pr_head ON goldbach_leases(pr, head) WHERE pr>0")
        conn.execute("CREATE INDEX IF NOT EXISTS lease_gap_proof ON goldbach_leases(gap, statement_sha256, kind) WHERE pr>0")
        conn.execute("CREATE INDEX IF NOT EXISTS goldbach_leases_gap ON goldbach_leases(gap)")
        conn.execute("""CREATE TABLE IF NOT EXISTS workbench_sessions (
            token_hash TEXT PRIMARY KEY, instance TEXT NOT NULL, last_seen INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS workbench_seen ON workbench_sessions(last_seen)")
        if "points" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN points INTEGER")
        if "github_uid" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN github_uid INTEGER")
        if "source_sha256" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN source_sha256 TEXT")
        if "kproof_sha256" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kproof_sha256 TEXT")
        if "kernel_verified_at" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN kernel_verified_at INTEGER")
        if "private_diagnostic" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN private_diagnostic TEXT")
        if "published_sha" not in columns:
            conn.execute("ALTER TABLE goldbach_leases ADD COLUMN published_sha TEXT")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_active
            ON goldbach_leases(expires_at, gap, submitted_at, run_id)
            WHERE released_at IS NULL AND finished_at IS NULL""")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_refutations
            ON goldbach_leases(run_id DESC)
            WHERE kind = 'refute' AND verdict = 'ACCEPTED'""")
        conn.execute("""CREATE INDEX IF NOT EXISTS goldbach_leases_accepted
            ON goldbach_leases(verdict, kind, finished_at)
            WHERE verdict = 'ACCEPTED' AND run_id IS NOT NULL""")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='verdicts'").fetchone():
            conn.execute("""CREATE INDEX IF NOT EXISTS accepted_proved_lemma ON verdicts
                (json_extract(CAST(body AS TEXT), '$.lemma_id'))
                WHERE json_extract(CAST(body AS TEXT), '$.verdict') = 'ACCEPTED'
                  AND COALESCE(json_extract(CAST(body AS TEXT), '$.kind'), 'prove') = 'prove'""")
        conn.execute("""CREATE TABLE IF NOT EXISTS goldbach_task_openings (
            gap TEXT PRIMARY KEY, opened_at INTEGER NOT NULL
        )""")
        now = int(time.time())
        conn.execute("""
            UPDATE goldbach_leases SET expires_at = ?, absolute_expires_at = ?
            WHERE expires_at > ? AND expires_at < ? AND submitted_at IS NULL
                AND released_at IS NULL AND finished_at IS NULL
        """, (NO_RESEARCH_DEADLINE, NO_RESEARCH_DEADLINE, now, NO_RESEARCH_DEADLINE))
        conn.executemany(
            "INSERT OR IGNORE INTO goldbach_task_openings VALUES (?, ?)",
            [(gap, min(now, (openings or {}).get(gap, now))) for gap in desk.gaps],
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS goldbach_resolution_targets (
            gap TEXT PRIMARY KEY, target TEXT NOT NULL
        )""")
        conn.executemany(
            "INSERT OR IGNORE INTO goldbach_resolution_targets VALUES (?, ?)",
            desk.refutation_targets.items(),
        )
        conn.execute("""CREATE TABLE IF NOT EXISTS point_adjustments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            handle TEXT NOT NULL,
            github_uid INTEGER,
            points INTEGER NOT NULL,
            reason TEXT NOT NULL,
            gap TEXT,
            run_id INTEGER UNIQUE,
            effective_at INTEGER NOT NULL,
            created_at INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS point_adjustments_handle ON point_adjustments(handle)")
        conn.execute("""CREATE TABLE IF NOT EXISTS additional_proofs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            gap TEXT NOT NULL,
            handle TEXT NOT NULL,
            github_uid INTEGER,
            original_run_id INTEGER UNIQUE,
            original_submitted_at INTEGER NOT NULL,
            reverified_at INTEGER NOT NULL,
            source_sha256 TEXT NOT NULL,
            commit_sha TEXT NOT NULL,
            file_path TEXT NOT NULL,
            reason TEXT NOT NULL,
            counts_as_proof INTEGER NOT NULL DEFAULT 1,
            created_at INTEGER NOT NULL
        )""")
        conn.execute("CREATE INDEX IF NOT EXISTS additional_proofs_gap ON additional_proofs(gap, original_submitted_at, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS additional_proofs_handle ON additional_proofs(handle)")
        conn.execute("""INSERT OR IGNORE INTO goldbach_task_openings
            SELECT p.child, MIN(l.finished_at) FROM cut_premises p
            JOIN cut_tasks t ON t.id=p.child JOIN goldbach_leases l ON l.run_id=p.run
            WHERE l.finished_at IS NOT NULL GROUP BY p.child""")
        conn.commit()
        desk.openings = dict(conn.execute("SELECT gap, opened_at FROM goldbach_task_openings"))
        # Submissions registered before points existed keep the value locked at registration.
        legacy = conn.execute("""
            SELECT token_hash, gap, submitted_at FROM goldbach_leases
            WHERE points IS NULL AND typeof(submitted_at) = 'integer'
        """).fetchall()
        conn.executemany("UPDATE goldbach_leases SET points = ? WHERE token_hash = ?", [
            (
                desk.points(gap, submitted_at) if desk.refutation_targets.get(gap, gap) in desk.openings else 1,
                token_hash,
            )
            for token_hash, gap, submitted_at in legacy
        ])
        conn.commit()
