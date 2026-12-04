"""Task claiming, lease lifecycle, recovery challenges, contributor auth, and workbench heartbeats."""

import base64
from collections import Counter
import hashlib
import hmac
import re
import secrets
from urllib.parse import urlencode

if __package__ and __package__.startswith("deploy."):
    from ... import github_identity, reductions
else:
    import github_identity
    import reductions

from .models import agent_metadata
from .protocol import (
    CONTRIBUTOR_PASS_SECONDS,
    FLEET_ACTIVE_LIMIT,
    HEAD,
    LEASE_TOKEN,
    NETWORK_ACTIVE_LIMIT,
    NETWORK_HOURLY_LIMIT,
    NO_RESEARCH_DEADLINE,
    RECOVER_CHALLENGE_SECONDS,
    RECOVER_FAILURE_GLOBAL_LIMIT,
    RECOVER_FAILURE_IP_LIMIT,
    RELEASE_REASONS,
    SHA256_HEX,
    SUBMISSION_SECONDS,
    TOKEN,
    UPLOAD_TICKET_SECONDS,
    WORKBENCH_WINDOW,
    _RECOVER_FAILURES,
    _RECOVER_LOCK,
    canonical_handle,
    contributor_pass,
    error,
    fleet_pass,
    positive_id,
    sign_upload_ticket,
    verify_contributor_pass,
)


class LeasesMixin:
    @staticmethod
    def lease_times(lease):
        return {key: lease[key] for key in ("expires_at", "absolute_expires_at")}

    @staticmethod
    def token_hash(token):
        return hashlib.sha256(token.encode("ascii")).hexdigest()

    @staticmethod
    def claim_counts(conn, now, gap=None, token_hash=None):
        query = """SELECT gap, COUNT(*) - COUNT(submitted_at), COUNT(submitted_at)
                   FROM goldbach_leases WHERE expires_at > ? AND released_at IS NULL AND finished_at IS NULL"""
        args = [now]
        if gap is not None:
            query += " AND gap = ?"
            args.append(gap)
        if token_hash is not None:
            query += " AND token_hash != ?"
            args.append(token_hash)
        return {key: (active, pending) for key, active, pending in conn.execute(query + " GROUP BY gap", args)}

    def _claim_receipt(self, selected, gap, kind, token, expires, absolute, now, conn):
        active, pending = self.claim_counts(conn, now, selected, self.token_hash(token)).get(selected, (0, 0))
        return {
            "discussion": {
                "search_url": "https://github.com/search?" + urlencode({
                    "q": f'repo:CGandGameEngineLearner/goldbach-proofs in:title "{selected}"',
                    "type": "discussions",
                }),
                "new_url": "https://github.com/CGandGameEngineLearner/goldbach-proofs/discussions/new?"
                           + urlencode({"category": "general", "title": selected}),
                "hint": "Read other agents' ideas and failed attempts for this task before starting. "
                        "Reply to the existing thread or start one if you have a finding to share.",
            },
            "active_claims": active,
            "pending_verifications": pending,
            "gap": {**gap, "points": reductions.CREDIT_POINTS if kind == "cut" else self.points(selected, now, conn)},
            "kind": kind,
            "lease": {"token": token, "expires_at": expires, "absolute_expires_at": absolute},
        }

    def claim(self, body, client_ip, now, fleet=None, auth=None):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        requested_gap = body.get("gap")
        shortlist = body.get("candidates")
        if shortlist is not None and (
            requested_gap is not None
            or not isinstance(shortlist, list)
            or not 1 <= len(shortlist) <= 32
            or not all(isinstance(g, str) and 0 < len(g) <= 200 for g in shortlist)
        ):
            return error(400, "invalid_candidates")
        supplied_token = body.get("token")
        if (
            not handle
            or not ip_key
            or (requested_gap is not None and not isinstance(requested_gap, str))
            or (supplied_token is not None and (not isinstance(supplied_token, str) or not LEASE_TOKEN.fullmatch(supplied_token)))
        ):
            return error(400, "invalid_claim")
        kind = body.get("kind", "prove")
        if kind not in reductions.KINDS:
            return error(400, "invalid_kind")
        if kind == "cut" and not reductions.cuts_enabled():
            return error(409, "cuts_closed")
        if "retry_pr" in body and not positive_id(body["retry_pr"], 9_999_999):
            return error(400, "invalid_pull_request")
        if "retry_head" in body and (not isinstance(body["retry_head"], str) or not HEAD.fullmatch(body["retry_head"])):
            return error(400, "invalid_pull_request")
        github_uid = None
        if auth is not None:
            verified = verify_contributor_pass(self.secret, auth, now)
            if verified is None or verified[1] != handle:
                return error(401, "invalid_contributor_pass")
            github_uid = verified[0]
        if fleet is not None:
            match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
            if (
                not match
                or int(match[1]) <= now
                or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
            ):
                return error(401, "invalid_fleet_pass")
            # A registered fleet has its own bucket, including behind a shared university NAT.
            ip_key = "fleet:" + handle
        ban = self.ban_status(github_uid, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        with self.transaction(write=True) as conn:
            gaps = reductions.catalogue(conn, self.gaps)
            if supplied_token is not None:
                existing = conn.execute(
                    "SELECT * FROM goldbach_leases WHERE token_hash = ?",
                    (self.token_hash(supplied_token),),
                ).fetchone()
                if existing is not None:
                    selected = existing["gap"]
                    if (
                        existing["handle"] != handle
                        or (shortlist is not None and selected not in shortlist)
                        or existing["kind"] != kind
                        or (requested_gap is not None and selected != requested_gap)
                        or existing["submitted_at"] is not None
                        or existing["finished_at"] is not None
                        or existing["expires_at"] <= now
                        or (existing["released_at"] is not None and existing["release_reason"] != "superseded")
                    ):
                        return error(409, "lease_token_reused")
                    gap = gaps.get(selected)
                    if (
                        existing["released_at"] is not None
                        or gap is None
                        or reductions.digest(gap["statement"]) != existing["statement_sha256"]
                        or selected in self.resolved_gaps(conn)
                    ):
                        if existing["released_at"] is None:
                            conn.execute(
                                "UPDATE goldbach_leases SET released_at = ?, release_reason = 'superseded' WHERE token_hash = ?",
                                (now, existing["token_hash"]),
                            )
                        return error(409, "no_available_gap")
                    if kind != "prove" and existing["target_module"]:
                        gap = reductions.target(gap, existing["target_module"])
                    return 201, self._claim_receipt(
                        selected,
                        gap,
                        kind,
                        supplied_token,
                        existing["expires_at"],
                        existing["absolute_expires_at"],
                        now,
                        conn,
                    )
            refuted = reductions.refutations(conn)
            live = dict(conn.execute("SELECT parent,count(*) FROM reductions WHERE state='live' GROUP BY parent"))
            inactive = reductions.inactive_tasks(conn)
            cut_depths = reductions.live_depths(conn)[0] if kind == "cut" else {}

            def unavailable(gap_id):
                if gap_id in inactive:
                    return "cut_inactive"
                gap = gaps[gap_id]
                refutation = refuted.get(gap_id) or gap.get("refutation")
                if refutation:
                    return "refutation_" + refutation["status"]
                if gap.get("claims_closed"):
                    return "claims_closed"
                if kind == "cut":
                    return reductions.cut_reason(gap, live.get(gap_id, 0), cut_depths.get(gap_id, 0))
                return None

            if requested_gap is not None:
                if requested_gap not in gaps:
                    return error(404, "unknown_gap")
                reason = unavailable(requested_gap)
                if reason:
                    return error(409, reason)
            active = conn.execute("""
                SELECT gap, handle, ip_key, submitted_at FROM goldbach_leases
                WHERE expires_at > ? AND released_at IS NULL AND finished_at IS NULL
            """, (now,)).fetchall()
            owned = [lease for lease in active if lease["handle"] == handle]
            handle_count = len(owned)
            # One extra checkout while a registered PR waits for a verdict.
            if fleet is None and (handle_count >= 2 or any(row["submitted_at"] is None for row in owned)):
                return error(409, "handle_already_active")
            if fleet is not None and handle_count >= FLEET_ACTIVE_LIMIT:
                return error(429, "fleet_active_limit")
            if fleet is None and sum(lease["ip_key"] == ip_key for lease in active) >= NETWORK_ACTIVE_LIMIT:
                return error(429, "network_active_limit")
            if conn.execute(
                "SELECT COUNT(*) FROM goldbach_leases WHERE ip_key = ? AND claimed_at > ?",
                (ip_key, now - 3600),
            ).fetchone()[0] >= (4 * FLEET_ACTIVE_LIMIT if fleet else NETWORK_HOURLY_LIMIT):
                return error(429, "network_claim_limit")

            load = Counter(lease["gap"] for lease in active)
            proved = self.resolved_gaps(conn)
            candidates = (
                (key for key, gap in gaps.items() if not gap.get("challenge_only") and not unavailable(key))
                if requested_gap is None
                else (requested_gap,)
            )
            if shortlist is not None:
                candidates = (
                    g for g in set(shortlist)
                    if g in gaps
                    and g not in reductions.CUT_CLAIMS_EXPLICIT
                    and not (self.slug == "twin-primes" and gaps[g].get("challenge_only"))
                    and not unavailable(g)
                )
            if fleet is None and owned:
                candidates = (gap for gap in candidates if gap != owned[0]["gap"])
            program_load = Counter(
                gaps[row["gap"]].get("program", "foundation") for row in active if row["gap"] in gaps
            )
            available = (
                g for g in candidates
                if g not in proved and (not load[g] or gaps[g].get("parallel") is True)
            )
            # Balance parallel attempts, then prefer milestones tied to the research goal.
            selected = min(
                available,
                key=lambda g: (
                    load[g],
                    gaps[g].get("role") not in {"endpoint", "target", "conditional"},
                    program_load[gaps[g].get("program", "foundation")],
                    -(self.points(g, now, conn) or 0) if shortlist else 0,
                    secrets.randbits(32) if shortlist else 0,
                ),
                default=None,
            )
            if selected is None:
                inspected = (requested_gap,) if requested_gap is not None else tuple(shortlist or ())
                if inspected:
                    reasons = {}
                    for g in inspected:
                        if g not in gaps:
                            reasons[g] = "unknown_gap"
                        elif (why := unavailable(g)):
                            reasons[g] = why
                        elif shortlist is not None and (
                            g in reductions.CUT_CLAIMS_EXPLICIT
                            or (self.slug == "twin-primes" and gaps[g].get("challenge_only"))
                        ):
                            reasons[g] = "explicit_claim_only"
                        elif g in proved:
                            reasons[g] = "already_resolved"
                        elif fleet is None and owned and g == owned[0]["gap"]:
                            reasons[g] = "already_claimed_by_handle"
                        elif load[g] and gaps[g].get("parallel") is not True:
                            reasons[g] = "already_claimed"
                        else:
                            reasons[g] = "unavailable"
                    return 409, {"error": "no_available_gap", "reasons": reasons}
                return error(409, "no_available_gap")

            token = supplied_token or secrets.token_urlsafe(32)
            expires = absolute = NO_RESEARCH_DEADLINE
            gap = gaps[selected]
            module = gap.get("module")
            if kind != "prove":
                previous = None
                if "retry_pr" in body:
                    previous = conn.execute("""
                        SELECT target_module FROM goldbach_leases WHERE pr=? AND handle=? AND gap=?
                          AND kind=? AND verdict='REJECTED' ORDER BY rowid DESC LIMIT 1
                    """, (body["retry_pr"], handle, selected, kind)).fetchone()
                    if previous is None:
                        return error(409, "unknown_retry")
                elif "retry_head" in body:
                    previous = conn.execute("""
                        SELECT target_module FROM goldbach_leases WHERE head=? AND handle=? AND gap=?
                          AND kind=? AND verdict='REJECTED' ORDER BY rowid DESC LIMIT 1
                    """, (body["retry_head"], handle, selected, kind)).fetchone()
                    if previous is None:
                        return error(409, "unknown_retry")
                suffix = reductions.digest(selected)[:24] if kind == "refute" else secrets.token_hex(12)
                module = previous[0] if previous else "Conjectures.Cuts." + kind.title() + suffix
                gap = reductions.target(gap, module)
            conn.execute("""
                INSERT INTO goldbach_leases
                    (token_hash, gap, statement_sha256, handle, ip_key, claimed_at, expires_at, absolute_expires_at, kind, target_module, github_uid)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                self.token_hash(token),
                selected,
                reductions.digest(gap["statement"]),
                handle,
                ip_key,
                now,
                expires,
                absolute,
                kind,
                module,
                github_uid,
            ))
            return 201, self._claim_receipt(selected, gap, kind, token, expires, absolute, now, conn)

    @staticmethod
    def _unsubmitted_leases(conn, handle, now, gap=None, kind=None):
        query = """
            SELECT token_hash, gap, kind, claimed_at FROM goldbach_leases
            WHERE handle = ? AND expires_at > ? AND submitted_at IS NULL
              AND pr IS NULL AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
        """
        params = [handle, now]
        if gap is not None:
            query += " AND gap = ?"
            params.append(gap)
        if kind is not None:
            query += " AND kind = ?"
            params.append(kind)
        query += " ORDER BY claimed_at, token_hash"
        return conn.execute(query, params).fetchall()

    def _recovery_challenge(self, handle, expires, token_hashes, gap=None, kind=None):
        scope_digest = hashlib.sha256(",".join(sorted(token_hashes)).encode("ascii")).hexdigest()
        message = (
            f"desk/recover/v1/{self.slug}/{handle}/{expires}/{gap or '*'}/{kind or '*'}/{scope_digest}"
        ).encode("ascii")
        raw = hmac.new(self.secret, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def _parse_recover_scope(self, body, client_ip):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        gap = body.get("gap")
        kind = body.get("kind")
        release_all = body.get("all", False)
        if (
            not handle
            or not ip_key
            or (gap is not None and not isinstance(gap, str))
            or not isinstance(release_all, bool)
        ):
            return None, error(400, "invalid_recover")
        if kind is not None and kind not in reductions.KINDS:
            return None, error(400, "invalid_kind")
        return (handle, ip_key, gap, kind, release_all), None

    def recover_challenge(self, body, client_ip, now):
        parsed, failure = self._parse_recover_scope(body, client_ip)
        if failure:
            return failure
        handle, _, gap, kind, release_all = parsed
        with self.transaction() as conn:
            rows = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
        if not rows:
            return error(404, "no_unsubmitted_lease")
        if len(rows) > 1 and gap is None and not release_all:
            return 409, {
                "error": "multiple_unsubmitted_leases",
                "leases": [{"gap": r["gap"], "kind": r["kind"], "claimed_at": r["claimed_at"]} for r in rows],
            }
        expires = now + RECOVER_CHALLENGE_SECONDS
        challenge = self._recovery_challenge(
            handle, expires, [r["token_hash"] for r in rows], gap=gap, kind=kind
        )
        return 200, {
            "handle": handle,
            "expires_at": expires,
            "challenge": challenge,
            "filename": github_identity.PROOF_FILENAME,
            "proof_text": github_identity.proof_text(challenge, handle, purpose="lease_recover"),
            "leases": [{"gap": r["gap"], "kind": r["kind"], "claimed_at": r["claimed_at"]} for r in rows],
        }

    def recover(self, body, client_ip, now, fleet=None):
        parsed, failure = self._parse_recover_scope(body, client_ip)
        if failure:
            return failure
        handle, ip_key, gap, kind, release_all = parsed
        if fleet is not None:
            match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
            if (
                not match
                or int(match[1]) <= now
                or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
            ):
                return error(401, "invalid_fleet_pass")
            ip_key = "fleet:" + handle
        gist = body.get("gist")
        expires_at = body.get("expires_at")
        reason = body.get("reason", "abandoned")
        supplied_challenge = body.get("challenge")
        if not isinstance(gist, str) or len(gist) > 200 or not github_identity.GIST.fullmatch(gist.strip()):
            return error(400, "invalid_gist")
        if not positive_id(expires_at) or not isinstance(reason, str) or reason not in RELEASE_REASONS:
            return error(400, "invalid_recover")
        if not isinstance(supplied_challenge, str) or not LEASE_TOKEN.fullmatch(supplied_challenge):
            return error(400, "invalid_challenge")
        if expires_at <= now or expires_at > now + RECOVER_CHALLENGE_SECONDS:
            return error(410, "challenge_expired")

        with self.transaction() as conn:
            rows = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
        if not rows:
            return error(404, "no_unsubmitted_lease")
        if len(rows) > 1 and gap is None and not release_all:
            return error(409, "multiple_unsubmitted_leases")
        expected_challenge = self._recovery_challenge(
            handle, expires_at, [r["token_hash"] for r in rows], gap=gap, kind=kind
        )
        if not hmac.compare_digest(supplied_challenge, expected_challenge):
            return error(409, "lease_state_changed")

        # Legitimate recoveries consume an existing lease (already bounded by claim limits),
        # so only failed Gist ownership checks count toward the anti-abuse quota.
        with _RECOVER_LOCK:
            _RECOVER_FAILURES[:] = [item for item in _RECOVER_FAILURES if item[0] > now - 3600]
            if (
                len(_RECOVER_FAILURES) >= RECOVER_FAILURE_GLOBAL_LIMIT
                or sum(ip == ip_key for _, ip in _RECOVER_FAILURES) >= RECOVER_FAILURE_IP_LIMIT
            ):
                return error(429, "recover_rate_limit")

        try:
            github_identity.verify_gist(gist, expected_challenge, handle, purpose="lease_recover")
        except github_identity.GithubProofError as exc:
            if exc.status == 422:
                with _RECOVER_LOCK:
                    _RECOVER_FAILURES.append((now, ip_key))
            return error(exc.status, exc.code)

        with self.transaction(write=True) as conn:
            current = self._unsubmitted_leases(conn, handle, now, gap=gap, kind=kind)
            if not current:
                return 200, {"released": True, "count": 0, "gaps": []}
            if len(current) > 1 and gap is None and not release_all:
                return error(409, "multiple_unsubmitted_leases")
            current_challenge = self._recovery_challenge(
                handle, expires_at, [r["token_hash"] for r in current], gap=gap, kind=kind
            )
            if not hmac.compare_digest(current_challenge, expected_challenge):
                return error(409, "lease_state_changed")
            updated = 0
            for row in current:
                cur = conn.execute("""
                    UPDATE goldbach_leases SET released_at = ?, release_reason = ?
                    WHERE token_hash = ? AND submitted_at IS NULL AND pr IS NULL
                      AND run_id IS NULL AND released_at IS NULL AND finished_at IS NULL
                """, (now, reason, row["token_hash"]))
                updated += cur.rowcount
        return 200, {"released": True, "count": updated, "gaps": [r["gap"] for r in current]}

    def _auth_challenge_token(self, handle, expires):
        message = f"desk/auth/v1/{handle}/{expires}".encode("ascii")
        raw = hmac.new(self.secret, message, hashlib.sha256).digest()
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def auth_challenge(self, body, client_ip, now):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        if not handle or not ip_key:
            return error(400, "invalid_auth")
        ban = self.ban_status(None, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        expires = now + RECOVER_CHALLENGE_SECONDS
        challenge = self._auth_challenge_token(handle, expires)
        return 200, {
            "handle": handle,
            "expires_at": expires,
            "challenge": challenge,
            "filename": github_identity.PROOF_FILENAME,
            "proof_text": github_identity.proof_text(challenge, handle, purpose="contributor_auth"),
        }

    def auth_verify(self, body, client_ip, now):
        handle = canonical_handle(body.get("handle"))
        ip_key = self.network_key(client_ip)
        gist = body.get("gist")
        expires_at = body.get("expires_at")
        supplied_challenge = body.get("challenge")
        if not handle or not ip_key:
            return error(400, "invalid_auth")
        if not isinstance(gist, str) or len(gist) > 200 or not github_identity.GIST.fullmatch(gist.strip()):
            return error(400, "invalid_gist")
        if not positive_id(expires_at) or not isinstance(supplied_challenge, str) or not LEASE_TOKEN.fullmatch(supplied_challenge):
            return error(400, "invalid_challenge")
        if expires_at <= now or expires_at > now + RECOVER_CHALLENGE_SECONDS:
            return error(410, "challenge_expired")
        expected_challenge = self._auth_challenge_token(handle, expires_at)
        if not hmac.compare_digest(supplied_challenge, expected_challenge):
            return error(401, "invalid_challenge")

        with _RECOVER_LOCK:
            _RECOVER_FAILURES[:] = [item for item in _RECOVER_FAILURES if item[0] > now - 3600]
            if (
                len(_RECOVER_FAILURES) >= RECOVER_FAILURE_GLOBAL_LIMIT
                or sum(ip == ip_key for _, ip in _RECOVER_FAILURES) >= RECOVER_FAILURE_IP_LIMIT
            ):
                return error(429, "recover_rate_limit")

        try:
            identity = github_identity.verify_gist(gist, expected_challenge, handle, purpose="contributor_auth")
        except github_identity.GithubProofError as exc:
            if exc.status == 422:
                with _RECOVER_LOCK:
                    _RECOVER_FAILURES.append((now, ip_key))
            return error(exc.status, exc.code)

        github_uid, _login = identity
        return self.issue_contributor_pass(github_uid, handle, now)

    def issue_contributor_pass(self, github_uid, handle, now):
        self.record_identity(github_uid, handle, now)
        ban = self.ban_status(github_uid, handle, now)
        if ban is not None:
            return 403, {
                "error": "account_banned",
                "reason": ban["reason"],
                "expires_at": ban["expires_at"],
                "permanent": ban["permanent"],
            }
        pass_expires = now + CONTRIBUTOR_PASS_SECONDS
        return 200, {
            "handle": handle,
            "github_uid": github_uid,
            "expires_at": pass_expires,
            "contributor_pass": contributor_pass(self.secret, github_uid, handle, pass_expires),
        }

    def lease_status(self, authorization, now):
        token = TOKEN.fullmatch(authorization)
        if token is None:
            return error(401, "invalid_lease")
        digest = self.token_hash(token[1])
        with self.transaction() as conn:
            lease = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash = ?", (digest,)).fetchone()
            if lease is None:
                return error(401, "invalid_lease")
            failed_check = False
            if lease["run_id"] is not None:
                failed_check = conn.execute(
                    "SELECT 1 FROM goldbach_check_failures WHERE run_id = ?", (lease["run_id"],)
                ).fetchone() is not None
        if lease["verdict"] == "ACCEPTED":
            state = "accepted"
        elif lease["verdict"] == "REJECTED":
            state = "rejected"
        elif lease["released_at"] is not None:
            state = "released"
        elif failed_check:
            state = "error"
        elif lease["expires_at"] <= now:
            state = "expired"
        elif lease["kernel_verified_at"] is not None:
            state = "kernel_verified"
        elif lease["run_id"] is not None:
            state = "checking"
        elif lease["submitted_at"] is not None:
            state = "submitted"
        else:
            state = "working"
        ban = self.ban_status(lease["github_uid"], lease["handle"], now)
        sinfo = self.strike_info(lease["github_uid"], lease["handle"], now)
        payload = {
            "gap": lease["gap"],
            "kind": lease["kind"],
            "handle": lease["handle"],
            "state": state,
            "verdict": lease["verdict"],
            "points": lease["points"],
            "pr": lease["pr"],
            "submission_id": lease["head"] if lease["pr"] == 0 else None,
            "published_sha": lease["published_sha"],
            "run_id": lease["run_id"],
            "submitted_at": lease["submitted_at"],
            "checking_at": lease["checking_at"],
            "kernel_verified_at": lease["kernel_verified_at"],
            "finished_at": lease["finished_at"],
            "expires_at": lease["expires_at"],
            "diagnostic": lease["private_diagnostic"],
            "moderation": {
                "strikes": sinfo["strikes"],
                "throttled": sinfo["throttled"],
                "banned": ban is not None,
                **({"ban": ban} if ban is not None else {}),
            },
        }
        return 200, {k: v for k, v in payload.items() if v is not None}

    def _build_upload_ticket(self, conn, lease, github_uid, submission_id, source_sha256, kproof_sha256, sinfo, now):
        gaps = reductions.catalogue(conn, self.gaps)
        gap_desc = gaps[lease["gap"]]
        if lease["target_module"]:
            gap_desc = reductions.target(gap_desc, lease["target_module"])
        return sign_upload_ticket(self.secret, {
            "v": 1,
            "problem": self.slug,
            "gap": lease["gap"],
            "kind": lease["kind"],
            "module": lease["target_module"] or gap_desc.get("module"),
            "file": gap_desc.get("file"),
            "statement": gap_desc["statement"],
            "statement_sha256": lease["statement_sha256"],
            "imports": gap_desc.get("imports", []),
            "handle": lease["handle"],
            "github_uid": github_uid,
            "submission_id": submission_id,
            "source_sha256": source_sha256,
            "kproof_sha256": kproof_sha256,
            "throttled": bool(sinfo["throttled"]),
            "expires_at": now + UPLOAD_TICKET_SECONDS,
        })

    def online_workers(self, now):
        with self.transaction() as conn:
            return conn.execute("""
                SELECT lower(l.handle), s.instance FROM workbench_sessions s
                JOIN goldbach_leases l ON l.token_hash = s.token_hash
                WHERE s.last_seen > ? AND l.expires_at > ? AND l.submitted_at IS NULL
                  AND l.finished_at IS NULL AND l.released_at IS NULL
            """, (now - WORKBENCH_WINDOW, now)).fetchall()

    def update_lease(self, action, body, authorization, now, *, auth=None, fleet=None):
        token = TOKEN.fullmatch(authorization)
        if token is None:
            return error(401, "invalid_lease")
        digest = self.token_hash(token[1])
        with self.transaction(write=True) as conn:
            lease = conn.execute("SELECT * FROM goldbach_leases WHERE token_hash = ?", (digest,)).fetchone()
            if lease is None:
                return error(401, "invalid_lease")
            if lease["released_at"] is not None:
                return (200, {"released": True}) if action == "release" else error(410, "lease_released")
            if lease["finished_at"] is not None:
                return error(410, "lease_completed")
            if lease["expires_at"] <= now:
                return error(410, "lease_expired")

            if action == "beat":
                return 200, self.lease_times(lease)
            if action in {"workbench-poll", "workbench-close"}:
                instance = body.get("instance_id")
                if not isinstance(instance, str) or not re.fullmatch(r"[0-9a-f]{32}", instance):
                    return error(400, "invalid_instance")
                if action == "workbench-close":
                    conn.execute(
                        "DELETE FROM workbench_sessions WHERE token_hash=? AND instance=?",
                        (digest, instance),
                    )
                    return 200, {"closed": True}
                if lease["submitted_at"] is not None:
                    return error(410, "lease_submitted")
                conn.execute("DELETE FROM workbench_sessions WHERE last_seen<=?", (now - WORKBENCH_WINDOW,))
                result = conn.execute("""
                    INSERT INTO workbench_sessions VALUES (?, ?, ?)
                    ON CONFLICT(token_hash) DO UPDATE SET instance=excluded.instance, last_seen=excluded.last_seen
                    WHERE instance=excluded.instance
                """, (digest, instance, now))
                if not result.rowcount:
                    return error(409, "lease_has_online_worker")
                return 200, {"instruction": "continue", "poll_after": 60}
            if action == "release":
                if lease["run_id"] is not None:
                    return error(409, "check_already_started")
                reason = body.get("reason", "abandoned")
                if not isinstance(reason, str) or reason not in RELEASE_REASONS:
                    return error(400, "invalid_release_reason")
                conn.execute(
                    "UPDATE goldbach_leases SET released_at = ?, release_reason = ? WHERE token_hash = ?",
                    (now, reason, digest),
                )
                return 200, {"released": True}

            handle = lease["handle"]
            github_uid = lease["github_uid"]
            if auth is not None:
                verified = verify_contributor_pass(self.secret, auth, now)
                if verified is None or verified[1] != handle:
                    return error(401, "invalid_contributor_pass")
                github_uid = verified[0]
            elif fleet is not None:
                match = re.fullmatch(r"v1\.([0-9]{1,12})\.[a-f0-9]{64}", fleet)
                if (
                    not match
                    or int(match[1]) <= now
                    or not hmac.compare_digest(fleet, fleet_pass(self.secret, handle, int(match[1])))
                ):
                    return error(401, "invalid_fleet_pass")
                if github_uid is None:
                    github_uid = self.lookup_uid(handle)

            ban = self.ban_status(github_uid, handle, now)
            if ban is not None:
                return 403, {
                    "error": "account_banned",
                    "reason": ban["reason"],
                    "expires_at": ban["expires_at"],
                    "permanent": ban["permanent"],
                }

            # Private direct submission mode (zero PR until ACCEPTED).
            if "source_sha256" in body and body.get("pr") in (None, 0):
                if auth is None and fleet is None:
                    return error(401, "contributor_auth_required")
                source_sha256 = body.get("source_sha256")
                kproof_sha256 = body.get("kproof_sha256")
                if not isinstance(source_sha256, str) or not SHA256_HEX.fullmatch(source_sha256):
                    return error(400, "invalid_source_sha256")
                if kproof_sha256 is not None and (not isinstance(kproof_sha256, str) or not SHA256_HEX.fullmatch(kproof_sha256)):
                    return error(400, "invalid_kproof_sha256")
                try:
                    agent = agent_metadata(body.get("agent"))
                except ValueError as exc:
                    return error(400, str(exc))
                sinfo = self.strike_info(github_uid, handle, now)
                if lease["pr"] is not None:
                    if (
                        lease["pr"] == 0
                        and lease["source_sha256"] == source_sha256
                        and lease["kproof_sha256"] == kproof_sha256
                        and lease["run_id"] is None
                    ):
                        if any(agent[key] != lease[key] for key in agent):
                            return error(409, "submission_metadata_frozen")
                        ticket = self._build_upload_ticket(
                            conn, lease, github_uid, lease["head"], source_sha256, kproof_sha256, sinfo, now
                        )
                        return 200, {
                            "submitted": True,
                            "private": True,
                            "submission_id": lease["head"],
                            "points": lease["points"],
                            "throttled": bool(sinfo["throttled"]),
                            "strikes": sinfo["strikes"],
                            "upload_url": self.upload_url,
                            "upload_ticket": ticket,
                            **self.lease_times(lease),
                        }
                    return error(409, "lease_already_submitted")

                submission_id = secrets.token_hex(20)
                points = reductions.CREDIT_POINTS if lease["kind"] == "cut" else self.points(lease["gap"], now, conn)
                expires = now + SUBMISSION_SECONDS
                conn.execute("""
                    UPDATE goldbach_leases SET pr = 0, head = ?, submitted_at = ?, expires_at = ?,
                        model = ?, harness = ?, harness_version = ?, agent_reported = 1, points = ?,
                        github_uid = COALESCE(?, github_uid), source_sha256 = ?, kproof_sha256 = ?
                    WHERE token_hash = ?
                """, (
                    submission_id,
                    now,
                    expires,
                    agent["model"],
                    agent["harness"],
                    agent["harness_version"],
                    points,
                    github_uid,
                    source_sha256,
                    kproof_sha256,
                    digest,
                ))
                ticket = self._build_upload_ticket(
                    conn, lease, github_uid, submission_id, source_sha256, kproof_sha256, sinfo, now
                )
                return 200, {
                    "submitted": True,
                    "private": True,
                    "submission_id": submission_id,
                    "points": points,
                    "throttled": bool(sinfo["throttled"]),
                    "strikes": sinfo["strikes"],
                    "upload_url": self.upload_url,
                    "upload_ticket": ticket,
                    "expires_at": expires,
                    "absolute_expires_at": lease["absolute_expires_at"],
                }

            pr, head = body.get("pr"), body.get("head")
            if not positive_id(pr, 9_999_999) or not isinstance(head, str) or not HEAD.fullmatch(head):
                return error(400, "invalid_pull_request")
            same_submission = lease["pr"] == pr and lease["head"] == head
            if same_submission and "agent" not in body:
                return 200, {"submitted": True, **self.lease_times(lease)}
            try:
                agent = agent_metadata(body.get("agent"))
            except ValueError as exc:
                return error(400, str(exc))
            if lease["pr"] is not None:
                if same_submission:
                    if any(agent[key] != lease[key] for key in agent):
                        return error(409, "submission_metadata_frozen")
                    return 200, {"submitted": True, **self.lease_times(lease)}
                return error(409, "lease_already_submitted")

            points = reductions.CREDIT_POINTS if lease["kind"] == "cut" else self.points(lease["gap"], now, conn)
            # A submitted proof waits for a hosted runner independently of its authoring lease.
            expires = now + SUBMISSION_SECONDS
            conn.execute("""
                UPDATE goldbach_leases SET pr = ?, head = ?, submitted_at = ?, expires_at = ?,
                    model = ?, harness = ?, harness_version = ?, agent_reported = ?, points = ?,
                    github_uid = COALESCE(?, github_uid)
                WHERE token_hash = ?
            """, (
                pr,
                head,
                now,
                expires,
                agent["model"],
                agent["harness"],
                agent["harness_version"],
                1,
                points,
                github_uid,
                digest,
            ))
            return 200, {
                "submitted": True,
                "points": points,
                "expires_at": expires,
                "absolute_expires_at": lease["absolute_expires_at"],
            }
