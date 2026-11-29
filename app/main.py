"""FastAPI surface for the git merge queue."""
from __future__ import annotations

import os
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse

from .models import ReportRequest, SubmitRequest
from .queue import MergeConflict, MergeQueue, QueueError


_STATE_DISABLE_VALUES = {"", "off", "none", "false", "disabled"}


def _resolve_state_path(param: str | None) -> str | None:
    if param is not None:
        return None if param.strip().lower() in _STATE_DISABLE_VALUES else param
    env = os.environ.get("STATE_PATH")
    if env is None:
        return "AUTO"  # <git-dir>/merge-queue-state.json
    return None if env.strip().lower() in _STATE_DISABLE_VALUES else env


def create_app(
    repo: str | None = None,
    main_branch: str | None = None,
    state_path: str | None = None,
    wait_seconds: float | None = None,
) -> FastAPI:
    repo = repo or os.environ.get("REPO_PATH", ".")
    main_branch = main_branch or os.environ.get("MAIN_BRANCH", "main")
    if wait_seconds is None:
        wait_seconds = float(os.environ.get("STARTUP_WAIT_SECONDS", "30"))

    mq = MergeQueue(repo=repo, main_branch=main_branch, state_path=_resolve_state_path(state_path))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await mq.start(wait_seconds=wait_seconds)
        yield

    app = FastAPI(title="git-merge-queue", version="1.0.0", lifespan=lifespan)
    app.state.mq = mq

    @app.exception_handler(QueueError)
    async def queue_error_handler(request, exc: QueueError):
        # The state machine guarantees these failures are atomic: either the
        # request had no effect (4xx) or every effect was rolled back (5xx).
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": str(exc)},
        )

    @app.exception_handler(MergeConflict)
    async def merge_conflict_handler(request, exc: MergeConflict):
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": {
                    "error": "merge_conflict",
                    "conflicts": exc.files,
                    "message": str(exc),
                }
            },
        )

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    @app.get("/")
    async def index():
        return {
            "service": "git-merge-queue",
            "repo": mq.repo,
            "main_branch": mq.main_branch,
            "endpoints": {
                "submit": "POST /queue",
                "queue": "GET /queue",
                "ci_jobs": "GET /ci/jobs",
                "ci_report": "POST /ci/report",
                "cancel": "DELETE /queue/{item_id}",
                "rebuild": "POST /admin/rebuild",
            },
        }

    @app.post("/queue", status_code=201)
    async def submit(req: SubmitRequest):
        """Enqueue a commit SHA from a developer branch."""
        item = await mq.submit(req.sha)
        return mq._view(item, position=len(mq.items))

    @app.get("/queue")
    async def get_queue():
        """Current main, active items (in order) and recent terminal history."""
        return await mq.queue_view()

    @app.get("/ci/jobs")
    async def ci_jobs():
        """Pending queue items and the candidate SHA to test for each."""
        return await mq.jobs_view()

    @app.post("/ci/report")
    async def ci_report(req: ReportRequest):
        """Report the test result for one (item, candidate) pair."""
        return await mq.report(req.item_id, req.candidate, req.success, req.detail)

    @app.delete("/queue/{item_id}")
    async def cancel(item_id: int):
        result = await mq.cancel(item_id)
        if result is None:
            raise HTTPException(status_code=404, detail=f"item {item_id} not found or not active")
        return result

    @app.post("/admin/rebuild")
    async def rebuild():
        return await mq.rebuild_all()

    return app


app = create_app()
