"""Transactional queue, download history, and followed shows."""

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


ACTIVE = ("queued", "running", "uploading", "retry_wait", "paused")
FINISHED = ("done", "error", "cancelled")
# Jobs that hold a place in the queue, and the order the workers take them in.
WAITING = ("queued", "retry_wait", "paused")
QUEUE_ORDER = "priority, queued_at, id"


_RUNNING = "status='running'"
_PROGRESS = "(CASE WHEN status='done' THEN 100 ELSE COALESCE(json_extract(data, '$.percent'), 0) END)"
_ETA = f"(CASE WHEN {_RUNNING} THEN json_extract(data, '$.eta_seconds') END)"
_SPEED = f"(CASE WHEN {_RUNNING} THEN json_extract(data, '$.speed_bps') END)"
_SIZE = "COALESCE(NULLIF(json_extract(data, '$.total_bytes'), 0), json_extract(data, '$.upload_total_bytes'), delivered_bytes, 0)"
_STATUS = ("(CASE status WHEN 'running' THEN 0 WHEN 'uploading' THEN 1 WHEN 'retry_wait' THEN 2 "
           "WHEN 'queued' THEN 3 WHEN 'paused' THEN 4 WHEN 'error' THEN 5 WHEN 'cancelled' THEN 6 ELSE 7 END)")
_TIE = "queued_at DESC, id DESC"
_IS_WAITING = "status IN ('queued','retry_wait','paused')"
# The waiting line from #1, then what is downloading now, then finished jobs.
_QUEUE = (f"(CASE WHEN {_IS_WAITING} THEN 0 WHEN status IN ('running','uploading') THEN 1 ELSE 2 END), "
          f"(CASE WHEN {_IS_WAITING} THEN priority END), (CASE WHEN {_IS_WAITING} THEN queued_at END), {_TIE}")
# Whitelisted ORDER BY clauses for the transfer list; never interpolate user input.
JOB_SORTS = {
    "queue": _QUEUE,
    "newest": _TIE,
    "oldest": "queued_at, id",
    "progress_desc": f"{_PROGRESS} DESC, {_TIE}",
    "progress_asc": f"{_PROGRESS}, {_TIE}",
    "eta": f"{_ETA} IS NULL, {_ETA}, {_TIE}",
    "speed": f"{_SPEED} IS NULL, {_SPEED} DESC, {_TIE}",
    "size": f"{_SIZE} DESC, {_TIE}",
    "title": f"lower(COALESCE(NULLIF(json_extract(data, '$.title'), ''), json_extract(data, '$.url'))), {_TIE}",
    "status": f"{_STATUS}, {_TIE}",
}


# A job whose episode was already downloaded to its destination before (it is in
# completed history, which the library scan also fills). Finished jobs are excluded.
_HAS_HISTORY = ("EXISTS (SELECT 1 FROM job_keys k JOIN completed c ON c.destination=k.destination "
                "AND c.key=k.key WHERE k.job_id=jobs.id)")
_SHOW = "COALESCE(json_extract(data, '$.show'), '')"
_SEASON = "json_extract(data, '$.season')"


def job_filter(q="", status="", show=None, season=None, have=None):
    """WHERE clause and arguments shared by the transfer list, facets, and bulk actions.

    status "waiting" means queued, paused, or waiting to retry. show "" means
    jobs without a show. have True/False keeps only unfinished jobs that were,
    or were not, downloaded before.
    """
    clauses, arguments = [], []
    if status == "waiting":
        clauses.append(_IS_WAITING)
    elif status:
        clauses.append("status=?")
        arguments.append(status)
    if q:
        clauses.append("instr(search_text, ?) > 0")
        arguments.append(q.casefold())
    if show is not None:
        clauses.append(_SHOW + "=?")
        arguments.append(show)
    if season is not None:
        clauses.append(_SEASON + "=?")
        arguments.append(season)
    if have is not None:
        clauses.append(("status<>'done' AND " if have else "") + ("" if have else "NOT ") + _HAS_HISTORY)
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), arguments


def archive_keys(entry):
    extractor, separator, video_id = entry.partition(" ")
    if not separator:
        return []
    if extractor.lower() == "youtube":
        return ["youtube:" + video_id, "ia:youtube-" + video_id]
    if extractor.lower() in ("archive.org", "archiveorg"):
        keys = ["ia:" + video_id]
        if video_id.startswith("youtube-"):
            keys.append("youtube:" + video_id.removeprefix("youtube-"))
        return keys
    return []


class JobStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(str(path), check_same_thread=False, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, status TEXT NOT NULL, queued_at REAL NOT NULL,
                next_attempt_at REAL NOT NULL DEFAULT 0, data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS queue_order ON jobs(status, next_attempt_at, queued_at);
            CREATE TABLE IF NOT EXISTS job_keys (
                job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
                destination TEXT NOT NULL, key TEXT NOT NULL,
                PRIMARY KEY(job_id, key)
            );
            CREATE INDEX IF NOT EXISTS identity_lookup ON job_keys(destination, key);
            CREATE TABLE IF NOT EXISTS completed (
                destination TEXT NOT NULL, key TEXT NOT NULL, finished REAL NOT NULL,
                PRIMARY KEY(destination, key)
            );
            CREATE TABLE IF NOT EXISTS archive_entries (
                destination TEXT NOT NULL, entry TEXT NOT NULL,
                PRIMARY KEY(destination, entry)
            );
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS subscriptions (id TEXT PRIMARY KEY, data TEXT NOT NULL);
        """)
        # Index compact queue fields so page and summary queries can avoid
        # decoding the JSON payload and logs for every historical job.
        with self.transaction():
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(jobs)")}
            for name, definition in (
                ("batch_id", "TEXT NOT NULL DEFAULT ''"),
                ("search_text", "TEXT NOT NULL DEFAULT ''"),
                ("delivered_bytes", "INTEGER NOT NULL DEFAULT 0"),
                # Queue order. Starts as queued_at; "move" renumbers waiting jobs.
                ("priority", "REAL"),
            ):
                if name not in columns:
                    self.db.execute(f"ALTER TABLE jobs ADD COLUMN {name} {definition}")
            for row in self.db.execute("SELECT data FROM jobs WHERE batch_id=''").fetchall():
                self._write(json.loads(row[0]))
            self.db.execute("UPDATE jobs SET priority=queued_at WHERE priority IS NULL")
            self.db.execute("CREATE INDEX IF NOT EXISTS queue_priority ON jobs(status, priority, queued_at, id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS job_page_order ON jobs(queued_at DESC, id DESC)")
            self.db.execute("CREATE INDEX IF NOT EXISTS batch_summary ON jobs(batch_id, status, delivered_bytes, queued_at)")
            self.db.execute("CREATE INDEX IF NOT EXISTS job_search ON jobs(search_text, status, queued_at, id)")
            self.db.execute("CREATE INDEX IF NOT EXISTS job_status_summary ON jobs(status, delivered_bytes)")

    @contextmanager
    def transaction(self):
        with self.lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.commit()
            except BaseException:
                self.db.rollback()
                raise

    def _write(self, job):
        search_text = " ".join(str(job.get(key) or "") for key in ("title", "show", "url", "error")).casefold()
        self.db.execute(
            "INSERT INTO jobs (id,status,queued_at,next_attempt_at,data,batch_id,search_text,delivered_bytes,priority) "
            "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
            # A new queued_at (a retry) sends the job to the back of the queue;
            # any other update keeps its place.
            "priority=CASE WHEN excluded.queued_at<>jobs.queued_at THEN excluded.queued_at ELSE jobs.priority END, "
            "status=excluded.status, queued_at=excluded.queued_at, "
            "next_attempt_at=excluded.next_attempt_at, data=excluded.data, "
            "batch_id=excluded.batch_id, search_text=excluded.search_text, delivered_bytes=excluded.delivered_bytes",
            (job["id"], job["status"], job["queued_at"], job.get("next_attempt_at", 0), json.dumps(job),
             job["batch_id"], search_text, job.get("delivered_bytes", 0), job["queued_at"]),
        )

    def get(self, job_id):
        with self.lock:
            row = self.db.execute("SELECT data FROM jobs WHERE id=?", (job_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def jobs(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT data FROM jobs ORDER BY queued_at DESC, id DESC"
            )]

    def jobs_by_status(self, statuses):
        if not statuses:
            return []
        with self.lock:
            placeholders = ",".join("?" for _ in statuses)
            return [json.loads(row[0]) for row in self.db.execute(
                f"SELECT data FROM jobs WHERE status IN ({placeholders}) ORDER BY queued_at DESC, id DESC",
                statuses,
            )]

    def job_page(self, q="", status="", offset=0, limit=None, sort="newest", show=None, season=None, have=None):
        where, arguments = job_filter(q, status, show, season, have)
        order = JOB_SORTS.get(sort, JOB_SORTS["newest"])
        # Substring searches scan the compact search index, then fetch JSON
        # only for IDs that belong to the requested page.
        source = "jobs INDEXED BY job_search" if q else "jobs"
        with self.lock:
            total = self.db.execute("SELECT COUNT(*) FROM " + source + where, arguments).fetchone()[0]
            selection = "SELECT id FROM " + source + where + " ORDER BY " + order + " LIMIT ? OFFSET ?"
            rows = self.db.execute(
                "SELECT data FROM jobs WHERE id IN (" + selection + ") ORDER BY " + order,
                (*arguments, limit if limit is not None else -1, offset),
            )
            return [json.loads(row[0]) for row in rows], total

    def job_ids(self, q="", status="", show=None, season=None, have=None):
        """IDs of every job matching the filters, in queue order."""
        where, arguments = job_filter(q, status, show, season, have)
        with self.lock:
            return [row[0] for row in self.db.execute("SELECT id FROM jobs" + where + " ORDER BY " + _QUEUE, arguments)]

    def downloaded_before(self, job_ids):
        """The unfinished jobs among these whose episode was already downloaded."""
        if not job_ids:
            return set()
        placeholders = ",".join("?" for _ in job_ids)
        with self.lock:
            return {row[0] for row in self.db.execute(
                f"SELECT id FROM jobs WHERE id IN ({placeholders}) AND status<>'done' AND " + _HAS_HISTORY, job_ids)}

    def facets(self, show=None):
        """Show and season choices with counts, and quick-select counts for the current show."""
        where, arguments = job_filter(show=show)
        joiner = " AND " if where else " WHERE "
        with self.lock:
            shows = [{"show": row[0], "count": row[1], "waiting": row[2]} for row in self.db.execute(
                f"SELECT {_SHOW} AS name, COUNT(*), SUM({_IS_WAITING}) FROM jobs GROUP BY name ORDER BY lower(name)")]
            seasons = [{"season": row[0], "count": row[1]} for row in self.db.execute(
                f"SELECT {_SEASON} AS season, COUNT(*) FROM jobs{where}{joiner}{_SEASON} IS NOT NULL "
                "GROUP BY season ORDER BY season", arguments)] if show is not None else []
            row = self.db.execute(
                f"SELECT SUM(status<>'done' AND {_HAS_HISTORY}), SUM({_IS_WAITING}), SUM(status='error') FROM jobs{where}",
                arguments).fetchone()
        return {"shows": shows, "seasons": seasons,
                "counts": {"have": row[0] or 0, "waiting": row[1] or 0, "error": row[2] or 0}}

    def move_to_top(self, job_ids):
        """Put these waiting jobs at the front of the queue, keeping their order. Returns how many moved."""
        wanted = set(job_ids)
        with self.transaction():
            line = [row[0] for row in self.db.execute(
                "SELECT id FROM jobs WHERE status IN ('queued','retry_wait','paused') ORDER BY " + QUEUE_ORDER)]
            front = [job_id for job_id in line if job_id in wanted]
            rest = [job_id for job_id in line if job_id not in wanted]
            self.db.executemany("UPDATE jobs SET priority=? WHERE id=?",
                                [(index, job_id) for index, job_id in enumerate(front + rest, 1)])
            return len(front)

    def queue_positions(self, job_ids):
        """1-based queue position for each of these jobs that is waiting."""
        if not job_ids:
            return {}
        placeholders = ",".join("?" for _ in job_ids)
        with self.lock:
            return dict(self.db.execute(
                "SELECT id, position FROM (SELECT id, ROW_NUMBER() OVER (ORDER BY " + QUEUE_ORDER + ") AS position "
                "FROM jobs WHERE status IN ('queued','retry_wait','paused')) WHERE id IN (" + placeholders + ")",
                job_ids,
            ).fetchall())

    def move(self, job_id, position):
        """Put a waiting job at a 1-based queue position. Returns its new position."""
        with self.transaction():
            row = self.db.execute("SELECT status FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return None
            if row[0] not in WAITING:
                raise ValueError("Only queued, paused, or retry-waiting downloads can be moved")
            others = [row[0] for row in self.db.execute(
                "SELECT id FROM jobs WHERE status IN ('queued','retry_wait','paused') AND id<>? ORDER BY " + QUEUE_ORDER,
                (job_id,),
            )]
            position = max(1, min(int(position), len(others) + 1))
            others.insert(position - 1, job_id)
            # Renumber the queue 1..n. Jobs queued later keep their timestamp
            # priority, so they still line up behind everything here.
            self.db.executemany("UPDATE jobs SET priority=? WHERE id=?",
                                [(index, queued) for index, queued in enumerate(others, 1)])
            return position

    def transfer_rate(self):
        """Combined download speed of running jobs, in bytes per second."""
        with self.lock:
            return self.db.execute(
                "SELECT COALESCE(SUM(json_extract(data, '$.speed_bps')), 0) FROM jobs WHERE status='running'"
            ).fetchone()[0]

    def summary(self):
        with self.lock:
            counts = {state: 0 for state in (*ACTIVE, *FINISHED)}
            completed_bytes = 0
            for row in self.db.execute("SELECT status,COUNT(*),SUM(delivered_bytes) FROM jobs GROUP BY status"):
                counts[row[0]] = row[1]
                if row[0] == "done":
                    completed_bytes = row[2] or 0
            return counts, completed_bytes

    def batches(self, batch_id=None, limit=None):
        where = " WHERE batch_id=?" if batch_id is not None else ""
        arguments = (batch_id,) if batch_id is not None else ()
        with self.lock:
            rows = self.db.execute(
                "SELECT batch_id AS id,COUNT(*) AS total,"
                "SUM(status='done') AS done,SUM(status='error') AS error,"
                "SUM(status='cancelled') AS cancelled,"
                "SUM(status NOT IN ('done','error','cancelled')) AS active,"
                "SUM(delivered_bytes) AS bytes,MAX(queued_at) AS queued_at FROM jobs"
                + where + " GROUP BY batch_id ORDER BY queued_at DESC,id DESC LIMIT ?",
                (*arguments, limit if limit is not None else -1),
            )
            return [dict(row) for row in rows]

    def update(self, job_id, **fields):
        with self.transaction():
            job = self.get(job_id)
            if job is None:
                return None
            job.update(fields)
            self._write(job)
            return job

    def transition(self, job_id, allowed, status, **fields):
        with self.transaction():
            job = self.get(job_id)
            if job is None or job["status"] not in allowed:
                return False
            interrupted = job["status"] in ("running", "uploading") and status in WAITING
            job.update(status=status, **fields)
            self._write(job)
            if interrupted and "queued_at" not in fields:
                # A started download that is paused or waits to retry keeps its
                # turn: it goes ahead of downloads that have not started yet.
                self._to_front(job_id)
            return True

    def setting(self, key, default=None):
        with self.lock:
            row = self.db.execute("SELECT data FROM settings WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row else default

    def set_setting(self, key, value):
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def enqueue(self, items, redownload=False):
        created, skipped = [], 0
        batch_id = uuid.uuid4().hex
        with self.transaction():
            for item in items:
                destination, keys = item["destination"], item["keys"]
                placeholders = ",".join("?" for _ in keys)
                found = self.db.execute(
                    f"SELECT 1 FROM completed WHERE destination=? AND key IN ({placeholders}) LIMIT 1",
                    (destination, *keys),
                ).fetchone()
                pending = self.db.execute(
                    f"SELECT 1 FROM job_keys k JOIN jobs j ON j.id=k.job_id "
                    f"WHERE k.destination=? AND k.key IN ({placeholders}) "
                    "AND j.status NOT IN ('cancelled','done') LIMIT 1",
                    (destination, *keys),
                ).fetchone()
                if pending or (found and not redownload):
                    skipped += 1
                    continue
                job = dict(item, id=uuid.uuid4().hex, batch_id=batch_id, status="queued", redownload=redownload,
                           queued_at=time.time(), next_attempt_at=0, attempts=0,
                           percent=0, percent_str="", speed="", eta="", error="",
                           thumbnail_url="", current=None, total=None, downloaded_bytes=0,
                           total_bytes=0, log=[], phase="download")
                self._write(job)
                self.db.executemany("INSERT INTO job_keys VALUES (?,?,?)",
                                    [(job["id"], destination, key) for key in keys])
                created.append(job["id"])
        return {"created": created, "skipped": skipped, "batch_id": batch_id}

    def claim(self, max_workers):
        with self.transaction():
            if self.setting("paused", False):
                return None
            running = self.db.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running','uploading')").fetchone()[0]
            if running >= max_workers:
                return None
            row = self.db.execute(
                "SELECT data FROM jobs WHERE status IN ('queued','retry_wait') AND next_attempt_at<=? "
                "ORDER BY " + QUEUE_ORDER + " LIMIT 1", (time.time(),),
            ).fetchone()
            if row is None:
                return None
            job = json.loads(row[0])
            job.update(status="running", attempts=job["attempts"] + 1, started=time.time(), error="")
            self._write(job)
            return job

    def recover(self):
        with self.transaction():
            # Back to front in reverse, so interrupted jobs keep their relative order.
            for row in self.db.execute("SELECT data FROM jobs WHERE status IN ('running','uploading') "
                                       "ORDER BY priority DESC, queued_at DESC, id DESC").fetchall():
                job = json.loads(row[0])
                job.update(status="queued", next_attempt_at=0, error="Recovered after restart")
                self._write(job)
                self._to_front(job["id"])

    def _to_front(self, job_id):
        """Put a job ahead of every other waiting job (call inside a transaction)."""
        self.db.execute(
            "UPDATE jobs SET priority=(SELECT COALESCE(MIN(priority), 1) - 1 FROM jobs "
            "WHERE status IN ('queued','retry_wait','paused') AND id<>?) WHERE id=?", (job_id, job_id))

    def finish(self, job_id, archive_entries, **fields):
        with self.transaction():
            job = self.get(job_id)
            if job["status"] == "cancelled":
                return False
            job.update(status="done", percent=100, percent_str="100%", error="", finished=time.time(), **fields)
            self._write(job)
            self.db.executemany("INSERT OR REPLACE INTO completed VALUES (?,?,?)",
                                [(job["destination"], key, job["finished"]) for key in job["keys"]])
            self.db.executemany("INSERT OR IGNORE INTO archive_entries VALUES (?,?)",
                                [(job["destination"], entry) for entry in archive_entries])
            self.db.executemany("INSERT OR IGNORE INTO completed VALUES (?,?,?)",
                                [(job["destination"], key, job["finished"])
                                 for entry in archive_entries for key in archive_keys(entry)])
            return True

    def archive(self, destination):
        with self.lock:
            return [row[0] for row in self.db.execute("SELECT entry FROM archive_entries WHERE destination=?", (destination,))]

    def import_archive(self, path, destination):
        if not path.is_file():
            return
        entries = [line.strip() for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        with self.transaction():
            self.db.executemany("INSERT OR IGNORE INTO archive_entries VALUES (?,?)",
                                [(destination, entry) for entry in entries])
            for entry in entries:
                for key in archive_keys(entry):
                    self.db.execute("INSERT OR IGNORE INTO completed VALUES (?,?,?)",
                                    (destination, key, time.time()))

    def history(self, destination):
        with self.lock:
            done = {row[0] for row in self.db.execute("SELECT key FROM completed WHERE destination=?", (destination,))}
            pending = {row[0] for row in self.db.execute(
                "SELECT k.key FROM job_keys k JOIN jobs j ON j.id=k.job_id WHERE k.destination=? "
                "AND j.status NOT IN ('done','cancelled')", (destination,))}
            return done, pending

    def finished_since(self, destination, since):
        """Completed jobs for a destination that finished after a timestamp."""
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute(
                "SELECT data FROM jobs WHERE status='done' AND json_extract(data, '$.destination')=? "
                "AND COALESCE(json_extract(data, '$.finished'), 0)>? ORDER BY queued_at",
                (destination, since or 0),
            )]

    def record_existing(self, destination, keys):
        with self.transaction():
            self.db.executemany("INSERT OR IGNORE INTO completed VALUES (?,?,?)",
                                [(destination, key, time.time()) for key in keys])

    def remove(self, job_id):
        with self.transaction():
            self.db.execute("DELETE FROM jobs WHERE id=?", (job_id,))

    def subscriptions(self):
        with self.lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM subscriptions ORDER BY id")]

    def save_subscription(self, subscription):
        with self.transaction():
            self.db.execute("INSERT OR REPLACE INTO subscriptions VALUES (?,?)",
                            (subscription["id"], json.dumps(subscription)))

    def remove_subscription(self, show_id):
        with self.transaction():
            self.db.execute("DELETE FROM subscriptions WHERE id=?", (show_id,))

    def close(self):
        with self.lock:
            self.db.close()
