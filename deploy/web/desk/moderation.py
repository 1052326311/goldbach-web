"""跨研究台身份归因、五级反作弊惩罚与封禁管理（ModerationMixin）。

【设计意图】
把风控、UID 身份映射、违规阶梯封禁与跨台清退独立成模块，确保安全策略升级时不影响正常认领与积分计算代码。

【核心实现】
- GitHub 用户名 ↔ UID 稳定映射：`record_identity()`、`lookup_uid()`、`actor_aliases()`。
- 五级阶梯惩罚与状态判定：`strike_info()`、`ban_status()`、`ban_actor()`、`record_moderation_event()`（涵盖一击永封篡改、超时/OOM 阶梯封禁）。
- 违规清退：`evict_actor_leases()` 自动释放被封禁账号在各研究台的活跃租约。
"""

from contextlib import closing
from pathlib import Path
import sqlite3

from .protocol import (
    HEAD,
    TEMP_BAN_SECONDS,
    canonical_handle,
    effective_strikes,
    error,
    positive_id,
)


class ModerationMixin:
    def record_identity(self, github_uid, handle, now):
        if not positive_id(github_uid) or not handle:
            return
        with self.moderation_tx(write=True) as mconn:
            mconn.execute(
                "INSERT OR REPLACE INTO actor_identities (github_uid, handle, updated_at) VALUES (?, ?, ?)",
                (github_uid, handle, now),
            )

    def lookup_uid(self, handle):
        if not handle:
            return None
        with self.moderation_tx() as mconn:
            row = mconn.execute(
                "SELECT github_uid FROM actor_identities WHERE handle = ? ORDER BY updated_at DESC LIMIT 1",
                (handle,),
            ).fetchone()
            return int(row["github_uid"]) if row else None

    def ban_status(self, github_uid, handle, now):
        uid = github_uid if positive_id(github_uid) else self.lookup_uid(handle)
        with self.moderation_tx() as mconn:
            clauses = []
            params = []
            if uid is not None:
                clauses.append("actor_key = ? OR github_uid = ?")
                params.extend((f"uid:{uid}", uid))
            if handle:
                clauses.append("actor_key = ? OR handle = ?")
                params.extend((f"handle:{handle}", handle))
            if not clauses:
                return None
            params.append(now)
            row = mconn.execute(
                f"SELECT reason, created_at, expires_at FROM actor_bans "
                f"WHERE ({' OR '.join(clauses)}) AND (expires_at IS NULL OR expires_at > ?) "
                f"ORDER BY expires_at IS NOT NULL, expires_at DESC, created_at DESC LIMIT 1",
                params,
            ).fetchone()
            if row is None:
                return None
            return {
                "reason": row["reason"],
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "permanent": row["expires_at"] is None,
            }

    def strike_info(self, github_uid, handle, now):
        uid = github_uid if positive_id(github_uid) else self.lookup_uid(handle)
        keys = []
        if uid is not None:
            keys.append(f"uid:{uid}")
        if handle:
            keys.append(f"handle:{handle}")
        best_strikes, best_anchor = 0, now
        if keys:
            placeholders = ",".join("?" for _ in keys)
            with self.moderation_tx() as mconn:
                rows = mconn.execute(
                    f"SELECT strikes, last_strike_at, decayed_at FROM actor_strikes WHERE actor_key IN ({placeholders})",
                    keys,
                ).fetchall()
            for row in rows:
                cur, anchor = effective_strikes(row["strikes"], row["last_strike_at"], row["decayed_at"], now)
                if cur > best_strikes:
                    best_strikes, best_anchor = cur, anchor
        return {"strikes": best_strikes, "throttled": best_strikes >= 3, "anchor": best_anchor}

    def _revoke_open_leases_across_desks(self, github_uid, handle, now):
        state_dir = Path(self.db_path).parent
        for db_file in sorted(state_dir.glob("*.sqlite3")):
            if db_file.name in {"actor-moderation.sqlite3", "contributor-links.sqlite3", "page-views.sqlite3"}:
                continue
            with closing(sqlite3.connect(db_file, timeout=15)) as conn, conn:
                cols = {r[1] for r in conn.execute("PRAGMA table_info(goldbach_leases)")}
                if not cols:
                    continue
                if positive_id(github_uid) and "github_uid" in cols:
                    conn.execute("""
                        UPDATE goldbach_leases SET released_at = ?, release_reason = 'abandoned'
                        WHERE (github_uid = ? OR (? IS NOT NULL AND handle = ?))
                          AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
                    """, (now, github_uid, handle, handle))
                elif handle:
                    conn.execute("""
                        UPDATE goldbach_leases SET released_at = ?, release_reason = 'abandoned'
                        WHERE handle = ? AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
                    """, (now, handle))

    def ban_actor(self, *, github_uid=None, handle=None, reason, now, duration_seconds=None):
        uid = github_uid if positive_id(github_uid) else self.lookup_uid(handle)
        expires = None if duration_seconds is None else int(now + duration_seconds)
        keys = []
        if uid is not None:
            keys.append(f"uid:{uid}")
        if handle:
            keys.append(f"handle:{handle}")
        with self.moderation_tx(write=True) as mconn:
            for key in keys:
                existing = mconn.execute(
                    "SELECT expires_at FROM actor_bans WHERE actor_key = ?", (key,)
                ).fetchone()
                if existing is not None and existing["expires_at"] is None and expires is not None:
                    continue
                mconn.execute(
                    "INSERT OR REPLACE INTO actor_bans VALUES (?, ?, ?, ?, ?, ?)",
                    (key, uid, handle, reason, now, expires),
                )
        self._revoke_open_leases_across_desks(uid, handle, now)
        return expires

    def record_moderation_event(self, body, supplied, raw_body, now):
        if not self.signed(supplied, raw_body):
            return error(401, "invalid_signature")
        event_kind = body.get("kind")
        handle = canonical_handle(body.get("handle"))
        raw_uid = body.get("github_uid")
        run_id = body.get("run_id")
        gap = body.get("gap")
        head = body.get("head")
        detail = body.get("detail", "")
        if (
            event_kind not in {"tamper", "stage2_resource_limit"}
            or not handle
            or (raw_uid is not None and not positive_id(raw_uid))
            or (run_id is not None and not positive_id(run_id))
            or (gap is not None and not isinstance(gap, str))
            or (head is not None and (not isinstance(head, str) or not HEAD.fullmatch(head)))
            or not isinstance(detail, str)
        ):
            return error(400, "invalid_moderation_event")
        detail_short = detail[:1000]
        github_uid = raw_uid
        if github_uid is None and run_id is not None:
            with self.transaction() as conn:
                row = conn.execute("SELECT github_uid FROM goldbach_leases WHERE run_id = ?", (run_id,)).fetchone()
                if row and row["github_uid"]:
                    github_uid = int(row["github_uid"])
        if github_uid is None:
            github_uid = self.lookup_uid(handle)
        if github_uid is not None:
            self.record_identity(github_uid, handle, now)

        if detail_short and (run_id is not None or (gap and head)):
            with self.transaction(write=True) as conn:
                if run_id is not None:
                    conn.execute(
                        "UPDATE goldbach_leases SET private_diagnostic = ? WHERE run_id = ?",
                        (detail_short, run_id),
                    )
                else:
                    conn.execute(
                        "UPDATE goldbach_leases SET private_diagnostic = ? WHERE gap = ? AND head = ?",
                        (detail_short, gap, head),
                    )

        if event_kind == "tamper":
            self.ban_actor(
                github_uid=github_uid,
                handle=handle,
                reason=detail_short or "protocol_tamper",
                now=now,
                duration_seconds=None,
            )
            return 200, {"action": "permanent_ban", "strikes": 5, "throttled": True, "expires_at": None}

        actor_key = f"uid:{github_uid}" if github_uid is not None else f"handle:{handle}"
        with self.moderation_tx(write=True) as mconn:
            keys = [actor_key]
            if github_uid is not None:
                keys.append(f"handle:{handle}")
            placeholders = ",".join("?" for _ in keys)
            rows = mconn.execute(
                f"SELECT strikes, last_strike_at, decayed_at FROM actor_strikes WHERE actor_key IN ({placeholders})",
                keys,
            ).fetchall()
            cur = 0
            for row in rows:
                eff, _ = effective_strikes(row["strikes"], row["last_strike_at"], row["decayed_at"], now)
                cur = max(cur, eff)
            new_strikes = cur + 1
            for key in set(keys):
                mconn.execute(
                    "INSERT OR REPLACE INTO actor_strikes VALUES (?, ?, ?, ?, ?, ?)",
                    (key, github_uid, handle, new_strikes, now, now),
                )

        expires_at = None
        if new_strikes <= 2:
            action = "warn"
        elif new_strikes == 3:
            action = "throttled"
        elif new_strikes == 4:
            action = "temp_ban_24h"
            expires_at = self.ban_actor(
                github_uid=github_uid,
                handle=handle,
                reason=detail_short or "stage2_resource_limit_strike_4",
                now=now,
                duration_seconds=TEMP_BAN_SECONDS,
            )
        else:
            action = "permanent_ban"
            self.ban_actor(
                github_uid=github_uid,
                handle=handle,
                reason=detail_short or "stage2_resource_limit_strike_5",
                now=now,
                duration_seconds=None,
            )
        return 200, {
            "action": action,
            "strikes": new_strikes,
            "throttled": new_strikes >= 3,
            "expires_at": expires_at,
        }
