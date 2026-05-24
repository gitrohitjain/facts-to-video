"""In-process job queue for long-running pipeline tasks.

Each job has:
  - id (uuid4)
  - kind ("crawl" | "pipeline" | "regen_image")
  - status ("queued" | "running" | "done" | "failed")
  - log (list[str]) — appended to by the worker; the UI tails this
  - result (dict) — populated on done
  - error (str) — populated on failed
  - article_id (int|None) — for filtering "what's running for this article"

Workers run in a thread-pool executor so the FastAPI event loop stays responsive.
The pipeline modules themselves are sync (httpx, ffmpeg subprocess, sqlite3).
"""
from __future__ import annotations

import io
import sys
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from threading import Lock
from typing import Any, Callable

EXECUTOR = ThreadPoolExecutor(max_workers=2)


@dataclass
class Job:
    id: str
    kind: str
    status: str = "queued"
    log: list[str] = field(default_factory=list)
    result: dict | None = None
    error: str | None = None
    article_id: int | None = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    started_at: str | None = None
    finished_at: str | None = None
    label: str = ""
    # Has the "job finished → refresh page" trigger been consumed yet? Set to
    # True after the first time the job_status endpoint sends HX-Refresh to
    # avoid infinite reload loops on already-completed jobs.
    refresh_consumed: bool = False


class JobStore:
    def __init__(self):
        self._jobs: dict[str, Job] = {}
        self._lock = Lock()

    def create(self, kind: str, label: str = "", article_id: int | None = None) -> Job:
        jid = uuid.uuid4().hex[:12]
        job = Job(id=jid, kind=kind, label=label, article_id=article_id)
        with self._lock:
            self._jobs[jid] = job
        return job

    def get(self, jid: str) -> Job | None:
        return self._jobs.get(jid)

    def all(self, limit: int = 30) -> list[Job]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
        return jobs[:limit]

    def for_article(self, article_id: int) -> list[Job]:
        with self._lock:
            jobs = [j for j in self._jobs.values() if j.article_id == article_id]
        return sorted(jobs, key=lambda j: j.created_at, reverse=True)

    def active(self) -> list[Job]:
        with self._lock:
            return [j for j in self._jobs.values() if j.status in ("queued", "running")]


JOBS = JobStore()


class JobLogger:
    """Tee print() output into the job's log list (so the UI can stream it)."""
    def __init__(self, job: Job, also_stdout: bool = True):
        self.job = job
        self.also_stdout = also_stdout
        self._buf = ""

    def write(self, s: str):
        self._buf += s
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.job.log.append(line)
        if self.also_stdout:
            sys.__stdout__.write(s)

    def flush(self):
        if self._buf:
            self.job.log.append(self._buf)
            self._buf = ""


def submit(kind: str, fn: Callable[[Job], Any], label: str = "",
           article_id: int | None = None) -> Job:
    """Submit a callable that takes the Job as its only argument."""
    job = JOBS.create(kind, label=label, article_id=article_id)

    def runner():
        job.status = "running"
        job.started_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        # Tee stdout into the job log so existing print()s in pipeline modules surface in the UI
        tee = JobLogger(job)
        old_stdout = sys.stdout
        sys.stdout = tee
        try:
            result = fn(job)
            job.result = result if isinstance(result, dict) else {"value": result}
            job.status = "done"
        except Exception as e:
            job.error = f"{e.__class__.__name__}: {e}"
            job.log.append(f"ERROR: {job.error}")
            job.log.append(traceback.format_exc())
            job.status = "failed"
        finally:
            tee.flush()
            sys.stdout = old_stdout
            job.finished_at = datetime.now(timezone.utc).isoformat(timespec="seconds")

    EXECUTOR.submit(runner)
    return job
