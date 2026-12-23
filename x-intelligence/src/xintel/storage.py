from datetime import date
import json
import os
from pathlib import Path
import sqlite3
import time

from .model import Problem, limit, now, query, username


def state_path():
    base = os.getenv("XINTEL_STATE_HOME") or os.getenv("XDG_STATE_HOME")
    if not base:
        base = os.environ["LOCALAPPDATA"] if os.name == "nt" else Path.home() / ".local/state"
    path = Path(base).expanduser().resolve() / "xintel"
    if (path / ".git").exists() or any((p / ".git").exists() for p in path.parents):
        raise Problem("state_directory_inside_repository")
    return path


def private_directory():
    path = state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    if path.is_symlink() or not path.is_dir():
        raise Problem("insecure_state_directory")
    if os.name == "posix":
        if path.stat().st_uid != os.getuid() or path.stat().st_mode & 0o077:
            raise Problem("insecure_state_directory")
    elif os.name == "nt":
        import win32api
        import win32con
        import win32security
        from ntsecuritycon import FILE_ALL_ACCESS
        sd = win32security.GetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
                                                win32security.OWNER_SECURITY_INFORMATION)
        token = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
        if sd.GetSecurityDescriptorOwner() != sid:
            raise Problem("insecure_state_directory")
        acl = win32security.ACL()
        acl.AddAccessAllowedAceEx(win32security.ACL_REVISION, 3, FILE_ALL_ACCESS, sid)
        win32security.SetNamedSecurityInfo(str(path), win32security.SE_FILE_OBJECT,
            win32security.DACL_SECURITY_INFORMATION | win32security.PROTECTED_DACL_SECURITY_INFORMATION,
            None, None, acl, None)
    return path


SCHEMA = """
CREATE TABLE IF NOT EXISTS watch_targets (
    handle TEXT PRIMARY KEY, interval INTEGER NOT NULL, replies INTEGER, reposts INTEGER,
    keywords TEXT NOT NULL, baseline TEXT, next_poll REAL DEFAULT 0, failures INTEGER DEFAULT 0,
    last_ok REAL, problem TEXT, gap INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS watch_jitter (
    handle TEXT PRIMARY KEY REFERENCES watch_targets(handle) ON DELETE CASCADE,
    seconds INTEGER NOT NULL CHECK(seconds > 0)
);
CREATE TABLE IF NOT EXISTS posts (
    id TEXT PRIMARY KEY, author TEXT NOT NULL, created TEXT, body TEXT, protected INTEGER, fetched REAL
);
CREATE VIRTUAL TABLE IF NOT EXISTS post_fts USING fts5(id UNINDEXED, body);
CREATE TRIGGER IF NOT EXISTS post_delete AFTER DELETE ON posts BEGIN
    DELETE FROM post_fts WHERE id=old.id;
END;
CREATE TABLE IF NOT EXISTS seen (
    handle TEXT NOT NULL REFERENCES watch_targets(handle) ON DELETE CASCADE,
    id TEXT NOT NULL, observed REAL NOT NULL, PRIMARY KEY(handle,id)
);
CREATE TABLE IF NOT EXISTS scan_progress (
    handle TEXT PRIMARY KEY REFERENCES watch_targets(handle) ON DELETE CASCADE,
    cursor TEXT NOT NULL, started REAL NOT NULL, baseline_only INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, post_id TEXT NOT NULL, username TEXT NOT NULL, detected_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    event TEXT REFERENCES events(id) ON DELETE CASCADE, sink TEXT NOT NULL,
    attempts INTEGER DEFAULT 0, due REAL DEFAULT 0, done INTEGER DEFAULT 0,
    PRIMARY KEY(event,sink)
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS verification_checks (
    id INTEGER PRIMARY KEY, detected_at TEXT NOT NULL, retry_at REAL NOT NULL, resolved_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_check ON verification_checks((1)) WHERE resolved_at IS NULL;
CREATE TABLE IF NOT EXISTS analysis_targets (
    handle TEXT PRIMARY KEY REFERENCES watch_targets(handle) ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS archive_targets (
    handle TEXT PRIMARY KEY REFERENCES watch_targets(handle) ON DELETE CASCADE,
    watermark TEXT, pending_head TEXT
);
CREATE TABLE IF NOT EXISTS archive_posts (
    id TEXT PRIMARY KEY, handle TEXT NOT NULL, author_id TEXT NOT NULL, posted TEXT,
    observed TEXT NOT NULL, body TEXT NOT NULL, parent TEXT, thread TEXT, quoted INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS archive_by_author ON archive_posts(handle,posted DESC,id DESC);
CREATE TABLE IF NOT EXISTS archive_photos (
    post_id TEXT NOT NULL REFERENCES archive_posts(id) ON DELETE CASCADE, slot INTEGER NOT NULL,
    url TEXT NOT NULL, path TEXT, attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
    PRIMARY KEY(post_id,slot), UNIQUE(post_id,url)
);
CREATE TABLE IF NOT EXISTS analyses (
    post_id TEXT NOT NULL, mode TEXT NOT NULL, handle TEXT NOT NULL, detected TEXT NOT NULL,
    posted TEXT, snapshot BLOB, result TEXT, completed TEXT, error TEXT,
    attempts INTEGER DEFAULT 0, due REAL DEFAULT 0, PRIMARY KEY(post_id,mode)
);
"""


def pending_check(db):
    row = db.execute("""SELECT id,detected_at,retry_at FROM verification_checks
                        WHERE resolved_at IS NULL""").fetchone()
    return dict(row) if row else None


def verification_status(after=None):
    # A notification reader needs neither credentials nor write access to the service directory.
    path = state_path() / "data.sqlite3"
    connection = sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        if after is not None:
            if not 0 <= after <= 2**63-1:
                raise Problem("invalid_verification_cursor")
            rows = connection.execute("""SELECT id,detected_at,resolved_at FROM verification_checks
                                         WHERE id>? ORDER BY id LIMIT 100""", (after,))
            return {"checks": [dict(row) for row in rows]}
        return {"verification": pending_check(connection)}
    finally:
        connection.close()


class Store:
    def __init__(self, directory=None):
        self.directory = directory or private_directory()
        path = self.directory / "data.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        self.db = sqlite3.connect(path, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def setting(self, key, default=None):
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row[0] if row else default

    def set(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, str(value)))

    def require_verification(self, retry_at):
        with self.db:
            self.db.execute("""INSERT INTO verification_checks(detected_at,retry_at) VALUES(?,?)
                ON CONFLICT DO UPDATE SET retry_at=max(retry_at,excluded.retry_at)""",(now(),retry_at))

    def resolve_verification(self, check_id):
        with self.db:
            self.db.execute("UPDATE verification_checks SET resolved_at=? WHERE id=? AND resolved_at IS NULL",
                            (now(),check_id))

    def targets(self):
        return [dict(row) for row in self.db.execute("""
            SELECT w.*, coalesce(j.seconds,0) AS jitter FROM watch_targets w
            LEFT JOIN watch_jitter j USING(handle) ORDER BY w.handle""")]

    def set_jitter(self, handle, jitter):
        # Part of the same transaction as the interval change.
        if jitter:
            self.db.execute("INSERT OR REPLACE INTO watch_jitter VALUES(?,?)", (handle, jitter))
        else:
            self.db.execute("DELETE FROM watch_jitter WHERE handle=?", (handle,))

    def watch(self, handle, interval, replies, reposts, words, codex=False, jitter=0):
        handle = username(handle)
        if (not 0 <= jitter <= min(interval - 60, 604800 - interval)
                or len(words) > 20 or any(not 1 <= len(w.strip()) <= 128 for w in words)):
            raise Problem("invalid_watch_settings")
        with self.db:
            self.db.execute("""INSERT INTO watch_targets(handle,interval,replies,reposts,keywords)
                VALUES(?,?,?,?,?) ON CONFLICT(handle) DO UPDATE SET interval=excluded.interval,
                replies=excluded.replies,reposts=excluded.reposts,keywords=excluded.keywords""",
                (handle, interval, replies, reposts, json.dumps(words)))
            self.set_jitter(handle, jitter)
            if codex:
                self.db.execute("INSERT OR IGNORE INTO analysis_targets VALUES(?)", (handle,))
        return {"watching": handle, "interval_seconds": interval, "jitter_seconds": jitter}

    def save(self, post, private_bodies=False):
        body = post.text if post.is_protected is False or (private_bodies and post.is_protected is True) else None
        self.db.execute("DELETE FROM post_fts WHERE id=?", (post.post_id,))
        self.db.execute("INSERT OR REPLACE INTO posts VALUES (?,?,?,?,?,?)",
                        (post.post_id, post.username, post.created_at, body, post.is_protected, time.time()))
        if body:
            self.db.execute("INSERT INTO post_fts VALUES (?,?)", (post.post_id, body))

    def candidates(self, phrase, handle, since, until, count):
        clauses, args = [], []
        if phrase:
            clauses.append("id IN (SELECT id FROM post_fts WHERE post_fts MATCH ?)")
            args.append('"' + query(phrase).replace('"', '""') + '"')
        if handle:
            clauses.append("author=?")
            args.append(username(handle))
        for value, op in ((since, ">="), (until, "<=")):
            if value:
                try:
                    day = date.fromisoformat(value).isoformat()
                except ValueError:
                    raise Problem("invalid_date") from None
                clauses.append("substr(created,1,10) " + op + " ?")
                args.append(day)
        where = " AND ".join(clauses) or "1"
        return self.db.execute("SELECT id FROM posts WHERE " + where +
                               " ORDER BY created DESC, length(id) DESC,id DESC LIMIT ?",
                               (*args, limit(count))).fetchall()

    def purge(self, handle=None):
        with self.db:
            if handle:
                self.db.execute("DELETE FROM posts WHERE author=?", (username(handle),))
                self.db.execute("DELETE FROM analyses WHERE handle=?", (username(handle),))
            else:
                self.db.execute("DELETE FROM posts")
                self.db.execute("DELETE FROM analyses")
        return {"cache_cleared": True}

    def prune(self, days):
        if not 1 <= days <= 365:
            raise Problem("invalid_retention")
        cutoff = time.time() - days * 86400
        with self.db:
            self.db.execute("DELETE FROM posts WHERE fetched<?", (cutoff,))
            self.db.execute("DELETE FROM analyses WHERE unixepoch(detected)<?", (cutoff,))
            self.db.execute("DELETE FROM events WHERE unixepoch(detected_at)<? AND NOT EXISTS "
                            "(SELECT 1 FROM deliveries WHERE event=events.id AND done=0)", (cutoff,))
            # Keep ID-only deduplication history until the watch is removed.

    def events(self, count=20):
        rows = self.db.execute("SELECT * FROM events ORDER BY detected_at DESC,rowid DESC LIMIT ?", (limit(count),))
        return [event_data(row) for row in rows]

    def status(self):
        return {"watched": self.db.execute("SELECT COUNT(*) FROM watch_targets").fetchone()[0],
                "verification": pending_check(self.db),
                "archived_posts": self.db.execute("SELECT COUNT(*) FROM archive_posts").fetchone()[0],
                "cached_posts": self.db.execute("SELECT COUNT(*) FROM posts").fetchone()[0],
                "pending_deliveries": self.db.execute("SELECT COUNT(*) FROM deliveries WHERE done=0").fetchone()[0],
                "auth_paused": self.setting("paused") == "1",
                "rate_limit_until": float(self.setting("rate_until", "0")),
                "coverage_gaps": [r["handle"] for r in self.db.execute("SELECT handle FROM watch_targets WHERE gap=1")]}


def event_data(row):
    return {"event_type": "x.new_post", "event_id": row["id"], "post_id": row["post_id"],
            "username": row["username"], "url": f"https://x.com/{row['username']}/status/{row['post_id']}",
            "detected_at": row["detected_at"]}


async def local_search(store, provider, phrase="", handle=None, since=None, until=None, count=20, agent=False,
                       private_bodies=False):
    rows = store.candidates(phrase, handle, since, until, count)
    results = []
    for row in rows:
        try:
            post = await provider.get_post(row["id"])
        except Problem as exc:
            if exc.code != "unavailable":
                raise
            with store.db:
                store.db.execute("DELETE FROM posts WHERE id=?", (row["id"],))
            continue
        if post.post_id != row["id"]:
            raise Problem("invalid_upstream_response")
        with store.db:
            store.save(post, private_bodies)
        if phrase:
            # Re-run the same FTS predicate after editing/privacy changes.
            if (agent and post.is_protected is not False) or not any(
                    item["id"] == row["id"] for item in store.candidates(phrase, handle, since, until, count)):
                continue
        if handle and username(handle) != post.username:
            continue
        data = post.output(agent)
        if post.is_protected is not False and not private_bodies:
            data["text"] = None
        results.append(data)
    return results
