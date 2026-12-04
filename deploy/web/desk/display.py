"""任务在线做题心跳报备与参与人数统计（DisplayMixin）。

【设计意图】
在新版“全员可见 + 自由并行做题 + 1 小时共享奖池”模式下，参与者不再必须独占领取租约，
但前端题单与任务详情仍需实时展示“当前有多少位不同 GitHub 账号正在做这道题”，帮助社区避开过度扎堆。
本模块将心跳报备从传统认领租约解耦，使用独立 SQLite 库（`task-display.sqlite3`）承载高频 60 秒续租心跳，
避免写锁阻塞主业务库的提交与核验事务。

【核心实现】
- `display_counts(now, gap_id=None)`：统计指定题或全研究台在当前有效窗口（180 秒）内的报备人数，按 `(gap, statement_sha256)` 分组。
- `display_lease(action, body, auth, now)`：处理 `register` / `renew` / `switch` 三类心跳操作，强制单 GitHub UID 同刻仅挂一道活跃题目，
  停止报备后 180 秒自动过期从人数中移除，切题通过 `switch` 原子替换旧租约。
"""

from contextlib import closing
import sqlite3
import time

if __package__ and __package__.startswith("deploy."):
    from ... import reductions
else:
    import reductions

from .protocol import (
    WORKBENCH_WINDOW,
    error,
    positive_id,
    verify_contributor_pass,
)


class DisplayMixin:
    def display_counts(self, now, gap_id=None):
        where = "desk=? AND expires_at>?"
        params = (self.slug, now)
        if gap_id is not None:
            where += " AND gap=?"
            params += (gap_id,)
        with closing(sqlite3.connect(self.display_db, timeout=5)) as db:
            return {(gap, sha): count for gap, sha, count in db.execute(f"""
                SELECT gap, statement_sha256, count(*) FROM task_display_leases
                WHERE {where} GROUP BY gap,statement_sha256
            """, params)}

    def display_lease(self, action, body, auth, now):
        identity = verify_contributor_pass(self.secret, auth, now)
        if not identity:
            return error(401, "contributor_auth_required")
        uid, handle = identity
        if self.ban_status(uid, handle, now):
            return error(403, "account_banned")
        lease_id = body.get("lease_id")
        if action != "register" and not positive_id(lease_id):
            return error(400, "invalid_lease_id")
        if action in {"register", "switch"}:
            gap_id = body.get("gap")
            if not isinstance(gap_id, str):
                return error(400, "invalid_gap")
            with self.transaction() as conn:
                gap = next(self.research_gaps(conn, gap_id), None)
                if not gap:
                    return error(404, "unknown_gap")
                if gap.get("claims_closed"):
                    return error(409, "task_closed")
                pool = self.reward_pool(conn, gap)
                cutoff = pool["closes_at"] if pool else None
                if cutoff is not None:
                    if now >= cutoff:
                        return error(409, "task_closed")
                elif gap.get("refutation") or self.gap_is_resolved(conn, gap_id):
                    return error(409, "task_closed")
                sha = reductions.digest(gap["statement"])
        with closing(sqlite3.connect(self.display_db, timeout=10)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            now = int(time.time())
            deadline = now + WORKBENCH_WINDOW
            if action == "renew":
                row = db.execute("""
                    UPDATE task_display_leases SET renewed_at=max(renewed_at,?),expires_at=max(expires_at,?)
                    WHERE lease_id=? AND github_uid=? AND desk=? AND expires_at>?
                    RETURNING lease_id,expires_at
                """, (now, deadline, lease_id, uid, self.slug, now)).fetchone()
            else:
                if action == "switch":
                    deleted = db.execute(
                        "DELETE FROM task_display_leases WHERE github_uid=? AND lease_id=?",
                        (uid, lease_id),
                    )
                    if not deleted.rowcount:
                        return error(409, "stale_display_lease")
                db.execute("DELETE FROM task_display_leases WHERE github_uid=? AND expires_at<=?", (uid, now))
                row = db.execute("""
                    INSERT INTO task_display_leases(github_uid,desk,gap,statement_sha256,created_at,renewed_at,expires_at)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(github_uid) DO UPDATE SET renewed_at=max(renewed_at,excluded.renewed_at),
                        expires_at=max(expires_at,excluded.expires_at)
                    WHERE desk=excluded.desk AND gap=excluded.gap AND statement_sha256=excluded.statement_sha256
                    RETURNING lease_id,expires_at
                """, (uid, self.slug, gap_id, sha, now, now, deadline)).fetchone()
            if row is None:
                if action == "renew":
                    return error(410, "display_lease_inactive")
                active = db.execute(
                    "SELECT lease_id,desk,gap FROM task_display_leases WHERE github_uid=?",
                    (uid,),
                ).fetchone()
                return 409, {"error": "already_reporting", "lease_id": active[0], "desk": active[1], "gap": active[2]}
            return 200, {"lease_id": row[0], "expires_at": row[1]}
