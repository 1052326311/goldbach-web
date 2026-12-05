"""Reconcile moderated SQLite logo revisions with their project-owned public objects."""
from contextlib import closing
import logging
import os
import sqlite3
from threading import Thread
from urllib.error import HTTPError
import time

from . import image_cdn, oss_cdn

LOG = logging.getLogger(__name__)
BATCH = 12
ACTIVE = """s.id=p.logo_id AND s.revision=p.revision AND s.state='approved'
            AND s.participant_duplicate=0 AND s.png IS NOT NULL"""
PUBLISHED = """EXISTS (SELECT 1 FROM logo_publications p WHERE p.logo_id=sponsor_logos.id
                       AND p.revision=sponsor_logos.revision AND p.phase IN ('published','adopted'))"""


def enabled():
    return os.getenv("WEB_ENV") == "production" and os.getenv("GOLDBACH_UPLOADS_CDN") == "1"


def published_column():
    return PUBLISHED if enabled() else "0"


def display_url(ident, revision, prefix, published):
    if not enabled():
        return image_cdn.logo_url(ident, revision, prefix)
    if published and image_cdn.enabled():
        return f"{image_cdn.ORIGIN}/uploads/sponsors/{ident}-{revision}.png"
    return f"{prefix}sponsors/logo/{ident}-{revision}.png"


def setup(db):
    db.execute("""CREATE TABLE IF NOT EXISTS logo_publications (
        logo_id INTEGER NOT NULL, revision INTEGER NOT NULL, phase TEXT NOT NULL,
        retry_at INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (logo_id, revision))""")
    db.execute("CREATE TABLE IF NOT EXISTS logo_publication_imports (name TEXT PRIMARY KEY)")


def adopt_migrated(db):
    if db.execute("SELECT 1 FROM logo_publication_imports WHERE name='original-receipt'").fetchone():
        return
    # Adopt only known production records. A fresh/partial DB must never revoke an entire bucket.
    if not db.execute("SELECT 1 FROM sponsor_logos LIMIT 1").fetchone():
        return
    with db:
        for filename in image_cdn.publication()[2]:
            ident, revision = map(int, filename.removesuffix(".png").split("-"))
            db.execute("""INSERT OR IGNORE INTO logo_publications(logo_id, revision, phase)
                          SELECT id, ?, 'adopted' FROM sponsor_logos WHERE id=?
                          AND (revision>? OR (revision=? AND state='approved'))""", (revision, ident, revision, revision))
        db.execute("INSERT INTO logo_publication_imports VALUES ('original-receipt')")


def retire(db, ident, revision, phase, key):
    # Persist the next operation before relinquishing ownership. A crash can retry either API.
    if phase != "purge":
        with db:
            db.execute("UPDATE logo_publications SET phase='delete' WHERE logo_id=? AND revision=?", (ident, revision))
        oss_cdn.delete_logo(key)
        with db:
            db.execute("UPDATE logo_publications SET phase='purge' WHERE logo_id=? AND revision=?", (ident, revision))
    oss_cdn.refresh_logo(key)
    with db:
        db.execute("DELETE FROM logo_publications WHERE logo_id=? AND revision=?", (ident, revision))


def sync_one(db, ident, revision, render):
    phase, png, name = db.execute(f"""SELECT p.phase, s.png, s.name FROM logo_publications p
        LEFT JOIN sponsor_logos s ON {ACTIVE} WHERE p.logo_id=? AND p.revision=?""", (ident, revision)).fetchone()
    key = f"uploads/sponsors/{ident}-{revision}.png"
    if png is None or phase in ("delete", "purge"):
        retire(db, ident, revision, phase, key)
        return
    body, mime = render(png, hd=name == "知乎科学")
    if phase == "pending":
        oss_cdn.put(key, body, mime, immutable=False)
        with db:
            db.execute("UPDATE logo_publications SET phase='uploaded' WHERE logo_id=? AND revision=?", (ident, revision))
    try:
        oss_cdn.verify(key, body, mime)
    except (OSError, ValueError) as exc:
        if phase == "adopted" or isinstance(exc, HTTPError) and exc.code in (403, 404, 410):
            with db:
                db.execute("UPDATE logo_publications SET phase='pending' WHERE logo_id=? AND revision=?", (ident, revision))
        raise
    with db:
        saved = db.execute(f"""UPDATE logo_publications AS p SET phase='published', retry_at=0
            WHERE logo_id=? AND revision=? AND EXISTS (SELECT 1 FROM sponsor_logos s WHERE {ACTIVE})""",
                           (ident, revision)).rowcount
    if not saved:
        retire(db, ident, revision, "uploaded", key)


def sync_batch(path, render):
    if not enabled():
        return 0
    # Blue and green share state. Lock a separate file so uploads never block moderation writes.
    with closing(sqlite3.connect(f"{path}.logo-sync", timeout=0)) as lease:
        try:
            lease.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc):
                return 0
            raise
        with closing(sqlite3.connect(path)) as db:
            adopt_migrated(db)
            new = db.execute("""SELECT s.id,s.revision FROM sponsor_logos s WHERE s.state='approved'
                AND s.participant_duplicate=0 AND s.png IS NOT NULL AND NOT EXISTS
                (SELECT 1 FROM logo_publications p WHERE p.logo_id=s.id AND p.revision=s.revision) LIMIT ?""",
                             (BATCH,)).fetchall()
            if new:
                with db:
                    db.executemany("INSERT OR IGNORE INTO logo_publications(logo_id,revision,phase) VALUES(?,?,'pending')",
                                   new)
            due = db.execute(f"""SELECT p.logo_id,p.revision FROM logo_publications p
                LEFT JOIN sponsor_logos s ON {ACTIVE} WHERE (s.id IS NULL OR p.phase<>'published')
                AND (p.retry_at<=? OR (s.id IS NULL AND p.phase NOT IN ('delete','purge')))
                ORDER BY s.id IS NOT NULL, p.logo_id, p.revision LIMIT ?""", (int(time.time()), BATCH)).fetchall()
            for ident, revision in due:
                try:
                    sync_one(db, ident, revision, render)
                except Exception as exc:
                    # Signed SDK requests must not appear in logs.
                    LOG.warning("Logo %s-%s will retry (%s)", ident, revision, type(exc).__name__)
                    with db:
                        db.execute("UPDATE logo_publications SET retry_at=? WHERE logo_id=? AND revision=?",
                                   (int(time.time()) + 60, ident, revision))
            return len(due)


def start(path, render, stop):
    if not enabled():
        return None

    def run():
        while not stop.is_set():
            try:
                if sync_batch(path, render) == BATCH:
                    continue
            except Exception as exc:
                LOG.warning("Logo publisher will retry (%s)", type(exc).__name__)
            stop.wait(5)

    worker = Thread(target=run, name="sponsor-cdn", daemon=True)
    worker.start()
    return worker
