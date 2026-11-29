"""
Clean up work that a restart cut off.

Background jobs run in threads inside the app process (when Redis is not
used), and trip albums are created inside the HTTP request.  If the
container restarts mid-way, those rows would otherwise stay "running"
forever with nothing behind them.  Called once at startup.
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Dict

from sqlalchemy.orm import Session

from ..models.job_run import JobRun
from ..models.trip import Trip

logger = logging.getLogger(__name__)

# Everything that is not finished and not deliberately paused.
RUNNING_JOB_STATES = (
    "queued", "starting", "syncing_assets", "preparing_image", "classifying_ai",
    "validating_result", "saving_suggestion", "writing_results",
)

INTERRUPTED_MESSAGE = "Interrupted by an app restart. Start it again; finished work was kept."


def recover_interrupted_work(db: Session, redis_enabled: bool) -> Dict[str, int]:
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    jobs = 0
    if not redis_enabled:
        # With Redis, queued jobs live in Redis and may be run by a separate
        # worker process, so they are left alone.
        for job in db.query(JobRun).filter(JobRun.status.in_(RUNNING_JOB_STATES)):
            job.status = "failed"
            job.message = INTERRUPTED_MESSAGE
            job.completed_at = now
            lines = list(job.log_lines_json or [])
            lines.append(f"[{now:%H:%M:%S}] {INTERRUPTED_MESSAGE}")
            job.log_lines_json = lines
            jobs += 1

    # Album creation always runs inside the (now dead) request.
    trips = 0
    for trip in db.query(Trip).filter(Trip.status == "applying"):
        # "failed" shows the Create album button again.  A retry reuses the
        # album if it was already created (saved id or the trip marker).
        trip.status = "failed"
        trip.error_message = "Album creation was interrupted by an app restart. Click Create album to finish it."
        trips += 1

    if jobs or trips:
        db.commit()
        logger.warning("Marked %d interrupted job(s) and %d trip album(s) as failed after restart", jobs, trips)
    return {"jobs": jobs, "trips": trips}
