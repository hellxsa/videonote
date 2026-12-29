"""RQ task entry points.

Worker command: rq worker videonote
Tasks are enqueued by dotted path from backend.app.queue.enqueue().
"""
from __future__ import annotations


def process_job(job_id: str) -> None:
    """Run one job through the engine pipeline stages.

    Placeholder until WP-3: claim the job, move PENDING -> DOWNLOADING,
    then download / transcribe / frames / note / ppt via engine facades,
    registering artifacts as each stage lands.
    """
    raise NotImplementedError(f"process_job({job_id}) lands in WP-3")
