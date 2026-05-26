"""
Forge — CI/CD Platform with Integrated Artifact Registry.
Main FastAPI application.
"""

import asyncio
import hashlib
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import AsyncGenerator, Optional

import yaml
from fastapi import (
    BackgroundTasks, Depends, FastAPI, File, Header,
    HTTPException, Query, Request, UploadFile,
)
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from .database import Base, engine, get_db, AsyncSessionLocal
from .models import Artifact, PipelineRun, RunLog
from .pipeline_validator import validate_pipeline
from .registry import ArtifactRegistry
from .runner import PipelineRunner

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("forge.api")


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Forge starting up...")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    logger.info("Database ready.")
    yield
    logger.info("Forge shutting down.")
    await engine.dispose()


app = FastAPI(
    title="Forge CI/CD Platform",
    version="1.0.0",
    lifespan=lifespan,
)

registry = ArtifactRegistry()


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {
        "status": "ok",
        "service": "forge",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# ── Registry: Upload ──────────────────────────────────────────────────────────

@app.put("/registry/{name}/{version}")
async def upload_artifact(
    name: str,
    version: str,
    file: UploadFile = File(...),
    x_checksum_sha256: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """
    Upload an artifact.
    - 409 if name@version already exists (immutability)
    - 400 if provided checksum does not match computed SHA-256
    """
    _validate_package_name(name)
    _validate_semver(version)

    existing = await registry.get_artifact(db, name, version)
    if existing:
        raise HTTPException(
            status_code=409,
            detail=f"Artifact {name}@{version} already exists. Artifact registry is immutable.",
        )

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file uploaded.")

    computed_sha256 = hashlib.sha256(content).hexdigest()

    if x_checksum_sha256:
        provided = x_checksum_sha256.lower().strip()
        if provided != computed_sha256:
            raise HTTPException(
                status_code=400,
                detail=f"Checksum mismatch. Provided: {provided}, Computed: {computed_sha256}",
            )

    artifact = await registry.store_artifact(
        db=db,
        name=name,
        version=version,
        content=content,
        sha256=computed_sha256,
        filename=file.filename or f"{name}-{version}.tar.gz",
    )

    logger.info(f"Uploaded: {name}@{version} ({len(content)} bytes)")
    return {
        "name": name,
        "version": version,
        "sha256": computed_sha256,
        "size": len(content),
        "created_at": artifact.created_at.isoformat(),
    }


# ── Registry: Download ────────────────────────────────────────────────────────

@app.get("/registry/{name}/{version}/download")
async def download_artifact(
    name: str,
    version: str,
    db: AsyncSession = Depends(get_db),
):
    _validate_package_name(name)
    artifact = await registry.get_artifact(db, name, version)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"{name}@{version} not found.")

    file_path = registry.artifact_path(name, version)
    if not file_path.exists():
        raise HTTPException(status_code=500, detail="Artifact file missing from storage.")

    return FileResponse(
        path=str(file_path),
        filename=artifact.filename,
        media_type="application/octet-stream",
        headers={"X-Checksum-SHA256": artifact.sha256},
    )


# ── Registry: Info & Resolve ──────────────────────────────────────────────────

@app.post("/registry/resolve")
async def resolve_dependencies(
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    body = await request.json()
    deps = body.get("dependencies", [])
    resolved = await registry.resolve_dependencies(db, deps)
    return {"resolved": resolved}


@app.get("/registry/{name}")
async def list_versions(name: str, db: AsyncSession = Depends(get_db)):
    _validate_package_name(name)
    versions = await registry.list_versions(db, name)
    return {"name": name, "versions": versions}


@app.get("/registry/{name}/{version}")
async def get_artifact_info(name: str, version: str, db: AsyncSession = Depends(get_db)):
    _validate_package_name(name)
    artifact = await registry.get_artifact(db, name, version)
    if not artifact:
        raise HTTPException(status_code=404, detail=f"{name}@{version} not found.")
    return {
        "name": artifact.name,
        "version": artifact.version,
        "sha256": artifact.sha256,
        "size": artifact.size,
        "filename": artifact.filename,
        "created_at": artifact.created_at.isoformat(),
    }


# ── CI Engine: Submit Pipeline ────────────────────────────────────────────────

class PipelineSubmitRequest(BaseModel):
    pipeline_yaml: str = Field(..., description="YAML pipeline definition")
    workspace_files: dict[str, str] = Field(
        default_factory=dict,
        description="filename -> base64-encoded content",
    )


@app.post("/pipelines/run", status_code=202)
async def submit_pipeline(
    body: PipelineSubmitRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """
    Submit a pipeline.
    1. Validates YAML (rejects unknown fields, invalid runtimes, etc.)
    2. Resolves all dependencies synchronously — fails with 409 if impossible
    3. Queues job execution in background
    Returns run_id immediately.
    """
    try:
        pipeline_def = yaml.safe_load(body.pipeline_yaml)
    except yaml.YAMLError as e:
        raise HTTPException(status_code=400, detail=f"Invalid YAML: {e}")

    if not isinstance(pipeline_def, dict):
        raise HTTPException(status_code=400, detail="Pipeline YAML must be a mapping.")

    errors = validate_pipeline(pipeline_def)
    if errors:
        raise HTTPException(status_code=400, detail={"validation_errors": errors})

    # Resolve deps BEFORE queuing — fail fast, waste no compute
    deps = pipeline_def.get("dependencies", [])
    if deps:
        try:
            resolved = await registry.resolve_dependencies(db, deps)
        except HTTPException as e:
            raise HTTPException(
                status_code=409,
                detail=f"Dependency resolution failed (aborting before build): {e.detail}",
            )
    else:
        resolved = []

    run_id = str(uuid.uuid4())
    run = PipelineRun(
        id=run_id,
        pipeline_name=pipeline_def.get("name", "unnamed"),
        pipeline_version=str(pipeline_def.get("version", "0.0.0")),
        status="queued",
        pipeline_yaml=body.pipeline_yaml,
        resolved_deps=json.dumps(resolved),
        created_at=datetime.now(timezone.utc),
    )
    db.add(run)
    await db.commit()

    logger.info(f"Queued run: {run_id} ({pipeline_def.get('name')})")

    background_tasks.add_task(
        _execute_pipeline_task,
        run_id=run_id,
        pipeline_def=pipeline_def,
        resolved_deps=resolved,
        workspace_files=body.workspace_files,
    )

    return {
        "run_id": run_id,
        "status": "queued",
        "pipeline_name": pipeline_def.get("name"),
        "log_stream_url": f"/pipelines/{run_id}/logs/stream",
    }


async def _execute_pipeline_task(run_id, pipeline_def, resolved_deps, workspace_files):
    async with AsyncSessionLocal() as db:
        runner = PipelineRunner(
            run_id=run_id,
            pipeline_def=pipeline_def,
            resolved_deps=resolved_deps,
            workspace_files=workspace_files,
            registry=registry,
            db=db,
        )
        await runner.execute()


# ── CI Engine: Status & Logs ──────────────────────────────────────────────────

@app.get("/pipelines/{run_id}")
async def get_run_status(run_id: str, db: AsyncSession = Depends(get_db)):
    run = await db.get(PipelineRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
    return {
        "run_id": run.id,
        "pipeline_name": run.pipeline_name,
        "pipeline_version": run.pipeline_version,
        "status": run.status,
        "created_at": run.created_at.isoformat(),
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "error": run.error_message,
        "resolved_deps": json.loads(run.resolved_deps) if run.resolved_deps else [],
    }


@app.get("/pipelines/{run_id}/logs")
async def get_run_logs(run_id: str, db: AsyncSession = Depends(get_db)):
    run = await db.get(PipelineRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")
    from sqlalchemy import select
    result = await db.execute(
        select(RunLog).where(RunLog.run_id == run_id).order_by(RunLog.seq)
    )
    logs = result.scalars().all()
    return {
        "run_id": run_id,
        "status": run.status,
        "logs": [
            {"seq": l.seq, "stream": l.stream, "line": l.line, "ts": l.ts.isoformat()}
            for l in logs
        ],
    }


@app.get("/pipelines/{run_id}/logs/stream")
async def stream_run_logs(run_id: str, db: AsyncSession = Depends(get_db)):
    """
    Live log streaming via Server-Sent Events.
    Works for both in-progress and already-finished runs.
    Handles 50MB+ output without buffering.
    """
    run = await db.get(PipelineRun, run_id)
    if not run:
        raise HTTPException(status_code=404, detail=f"Run {run_id} not found.")

    async def event_generator() -> AsyncGenerator[str, None]:
        from sqlalchemy import select
        seq = 0
        TERMINAL = {"success", "failed", "error"}

        async with AsyncSessionLocal() as stream_db:
            while True:
                result = await stream_db.execute(
                    select(RunLog)
                    .where(RunLog.run_id == run_id, RunLog.seq >= seq)
                    .order_by(RunLog.seq)
                    .limit(500)
                )
                new_logs = result.scalars().all()
                for log in new_logs:
                    data = json.dumps({
                        "seq": log.seq,
                        "stream": log.stream,
                        "line": log.line,
                    })
                    yield f"data: {data}\n\n"
                    seq = log.seq + 1

                current_run = await stream_db.get(PipelineRun, run_id)
                if current_run and current_run.status in TERMINAL:
                    # Final drain — get any last lines
                    result2 = await stream_db.execute(
                        select(RunLog)
                        .where(RunLog.run_id == run_id, RunLog.seq >= seq)
                        .order_by(RunLog.seq)
                    )
                    for log in result2.scalars().all():
                        data = json.dumps({
                            "seq": log.seq,
                            "stream": log.stream,
                            "line": log.line,
                        })
                        yield f"data: {data}\n\n"
                    yield f"data: {json.dumps({'event': 'done', 'status': current_run.status})}\n\n"
                    break

                await asyncio.sleep(0.1)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/pipelines")
async def list_runs(
    limit: int = Query(default=20, le=100),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy import select
    result = await db.execute(
        select(PipelineRun).order_by(PipelineRun.created_at.desc()).limit(limit)
    )
    runs = result.scalars().all()
    return {
        "runs": [
            {
                "run_id": r.id,
                "pipeline_name": r.pipeline_name,
                "pipeline_version": r.pipeline_version,
                "status": r.status,
                "created_at": r.created_at.isoformat(),
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in runs
        ]
    }


# ── Helpers ───────────────────────────────────────────────────────────────────

def _validate_package_name(name: str):
    if not re.match(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,213}$", name):
        raise HTTPException(status_code=400, detail=f"Invalid package name: {name!r}")


def _validate_semver(version: str):
    if not re.match(r"^\d+\.\d+\.\d+([.-][a-zA-Z0-9.]+)?$", version):
        raise HTTPException(status_code=400, detail=f"Invalid semver: {version!r}")
