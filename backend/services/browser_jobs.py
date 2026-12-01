"""Hàng đợi SQLite cho companion, với pool xử lý và pool R2 độc lập."""

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import partial
from threading import Lock, Thread
from uuid import NAMESPACE_URL, uuid5

from backend.local_processing import run_video
from backend.services.job_progress import JobProgress

logger = logging.getLogger(__name__)


def browser_job_id(video_id):
    return str(uuid5(NAMESPACE_URL, f"hls-cloud/companion/jobs/{video_id}"))


class BrowserJobs:
    def __init__(self, service, client):
        self.service = service
        self.client = client
        self.path = service.settings.database_path
        self.active = {}
        self.lock = Lock()
        self.worker = Thread(target=self.run, name="browser-companion")

    def start(self):
        self.worker.start()

    def close(self):
        self.service.stop.set()
        self.service.wakeup.set()
        self.worker.join()

    def inspect_leftovers(self):
        settings = self.service.settings
        with closing(sqlite3.connect(self.path)) as db, db:
            known = {row[0]: row[1:] for row in db.execute(
                "SELECT id,status,cleanup_pending FROM videos"
            )}
            for directory in (settings.uploads_dir, settings.processing_dir):
                for entry in directory.iterdir():
                    if entry.name == ".gitkeep":
                        continue
                    video_id = entry.name.lstrip(".").split(".", 1)[0]
                    row = known.get(video_id)
                    if not row or row[0] == "ready":
                        logger.warning("Phát hiện tệp tạm còn lại: %s/%s (video=%s).",
                                       directory.name, entry.name, row or "unknown")
            db.execute(
                "UPDATE browser_jobs SET state='queued' WHERE state='ready' AND video_id IN "
                "(SELECT id FROM videos WHERE cleanup_pending<>0 AND online_synced=1)"
            )

    def run(self):
        slots = self.service.settings.processing_concurrency
        config = self.service.storage.config
        with (ThreadPoolExecutor(config.upload_concurrency, thread_name_prefix="companion-r2") as uploads,
              ThreadPoolExecutor(slots, thread_name_prefix="companion-video") as processors):
            while not self.service.stop.is_set():
                try:
                    with self.lock:
                        if len(self.active) < slots:
                            queued = self.next_job(config)
                            if queued:
                                video_id, previous = queued
                                progress = JobProgress(self.service.settings.processing_mode,
                                                       json.loads(previous) if previous else None,
                                                       partial(self.checkpoint, video_id))
                                self.active[video_id] = progress
                                processors.submit(self.process, video_id, progress, uploads)
                                continue
                except (sqlite3.Error, OSError):
                    logger.exception("Không thể truy cập hàng đợi trình duyệt hoặc kiểm tra đĩa.")
                self.service.wakeup.wait(0.5)
                self.service.wakeup.clear()

    def next_job(self, config):
        placeholders = ",".join("?" for _ in self.active)
        excluded = f"AND id NOT IN ({placeholders}) " if placeholders else ""
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute(
                "SELECT video_id, snapshot FROM browser_jobs JOIN videos ON id=video_id "
                "WHERE state='queued' AND storage_bucket=? AND storage_endpoint=? "
                "AND (? OR videos.status='ready') " + excluded + "ORDER BY created_at, video_id LIMIT 1",
                (config.bucket_name, config.endpoint_url, self.service.temporary_storage.can_process(), *self.active),
            ).fetchone()

    def checkpoint(self, video_id, snapshot):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE browser_jobs SET snapshot=? WHERE video_id=?",
                       (json.dumps(snapshot), video_id))

    def process(self, video_id, progress, uploads):
        try:
            try:
                run_video(self.service, self.client, video_id, progress, uploads=uploads)
                state = "ready"
            except Exception:
                if self.service.stop.is_set():
                    return
                logger.exception("Tác vụ trình duyệt chưa hoàn tất cho %s.", video_id)
                state = "failed"
                previous = progress.snapshot()
                progress.update(
                    phase="FAILED",
                    verification="verified" if previous["verification"] == "verified" else "incomplete",
                    error="Tác vụ chưa hoàn tất. Xem log companion và thử lại.",
                )
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE browser_jobs SET state=?, snapshot=? WHERE video_id=?",
                           (state, json.dumps(progress.snapshot()), video_id))
        except sqlite3.Error:
            logger.exception("Không ghi được trạng thái tác vụ %s.", video_id)
        finally:
            with self.lock:
                self.active.pop(video_id)
            self.service.wakeup.set()

    def list(self, owner):
        storage = self.service.storage.config
        with self.lock:
            active = self.active.copy()
        with closing(sqlite3.connect(self.path)) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT id, title, created_at, original_size, state, snapshot, error "
                "FROM browser_jobs JOIN videos ON id=video_id "
                "WHERE owner=? AND storage_bucket=? AND storage_endpoint=? "
                "AND (state='queued' OR id IN (SELECT video_id FROM browser_jobs JOIN videos ON id=video_id "
                "WHERE owner=? AND state<>'queued' AND storage_bucket=? AND storage_endpoint=? "
                "ORDER BY created_at DESC,id DESC LIMIT 30)) "
                "ORDER BY (state='queued') DESC, created_at DESC, id DESC",
                (owner, storage.bucket_name, storage.endpoint_url, owner, storage.bucket_name, storage.endpoint_url),
            ).fetchall()
        result = []
        for row in rows:
            progress = {"phase": row["state"].upper(), "cleanup": "CLEANUP_PENDING"}
            if row["id"] in active and row["state"] == "queued":
                progress = active[row["id"]].snapshot()
            elif row["snapshot"] and row["state"] not in {"queued", "cancelled"}:
                progress = json.loads(row["snapshot"])
            result.append({
                "id": row["id"], "job_id": browser_job_id(row["id"]), "title": row["title"],
                "created_at": row["created_at"], "original_size": row["original_size"],
                "input_received_bytes": row["original_size"], **progress,
                "error": (row["error"] or progress.get("error")) if progress["phase"] == "FAILED" else None,
            })
        return result

    def change_queue(self, owner, video_id, *, cancel=False):
        storage = self.service.storage.config
        with self.lock, closing(sqlite3.connect(self.path)) as db, db:
            if video_id in self.active:
                return False
            condition = ("browser_jobs.state='queued'" if cancel else
                         "(browser_jobs.state IN ('failed','cancelled') OR "
                         "(browser_jobs.state='ready' AND cleanup_pending<>0))")
            result = db.execute(
                "UPDATE browser_jobs SET state=? WHERE owner=? AND video_id=? "
                "AND EXISTS(SELECT 1 FROM videos WHERE id=video_id AND storage_bucket=? AND storage_endpoint=? "
                "AND " + condition + ")",
                ("cancelled" if cancel else "queued", owner, video_id, storage.bucket_name, storage.endpoint_url),
            )
        if result.rowcount:
            self.service.wakeup.set()
        return bool(result.rowcount)
