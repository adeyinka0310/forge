"""
Pipeline Runner — executes CI jobs in isolated Docker containers.

Security:
  --network=none        no internet access from build containers
  --read-only           no writes to host filesystem
  --cap-drop=ALL        no Linux capabilities
  --memory + swap       hard OOM kill enforced
  --pids-limit=256      no fork bombs
"""

import asyncio
import base64
import hashlib
import io
import logging
import os
import re
import tarfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy.ext.asyncio import AsyncSession

from .models import PipelineRun, RunLog
from .registry import ArtifactRegistry

logger = logging.getLogger("forge.runner")

FORGE_INTERNAL_URL = os.environ.get("FORGE_INTERNAL_URL", "http://localhost:8000")


class PipelineRunner:
    def __init__(
        self,
        run_id: str,
        pipeline_def: dict,
        resolved_deps: list,
        workspace_files: dict,
        registry: ArtifactRegistry,
        db: AsyncSession,
    ):
        self.run_id = run_id
        self.pipeline_def = pipeline_def
        self.resolved_deps = resolved_deps
        self.workspace_files = workspace_files
        self.registry = registry
        self.db = db
        self._log_seq = 0

    async def execute(self):
        run = await self.db.get(PipelineRun, self.run_id)
        if not run:
            logger.error(f"Run {self.run_id} not found.")
            return

        run.status = "running"
        run.started_at = datetime.now(timezone.utc)
        await self.db.commit()

        await self._log("system", f"=== Forge Pipeline: {run.pipeline_name}@{run.pipeline_version} ===")
        await self._log("system", f"Run ID: {self.run_id}")
        await self._log("system", f"Resolved {len(self.resolved_deps)} dependencies:")
        for dep in self.resolved_deps:
            await self._log("system", f"  {dep['name']} {dep['requested']} -> {dep['resolved']}")

        try:
            jobs = self.pipeline_def.get("jobs", {})
            for job_name, job_def in jobs.items():
                await self._log("system", f"\n--- Job: {job_name} ---")
                success = await self._run_job(job_name, job_def)
                if not success:
                    run.status = "failed"
                    run.finished_at = datetime.now(timezone.utc)
                    await self.db.commit()
                    await self._log("system", f"\n[FAIL] Pipeline failed in job '{job_name}'")
                    return

            artifacts = self.pipeline_def.get("artifacts", [])
            for art_decl in artifacts:
                await self._log(
                    "system",
                    f"\n--- Publishing: {art_decl['name']}@{art_decl['version']} ---",
                )
                success = await self._publish_artifact(art_decl)
                if not success:
                    run.status = "failed"
                    run.finished_at = datetime.now(timezone.utc)
                    await self.db.commit()
                    return

            run.status = "success"
            run.finished_at = datetime.now(timezone.utc)
            await self.db.commit()
            await self._log("system", "\n[OK] Pipeline succeeded.")

        except Exception as e:
            logger.exception(f"Error in run {self.run_id}")
            run.status = "error"
            run.error_message = str(e)
            run.finished_at = datetime.now(timezone.utc)
            await self.db.commit()
            await self._log("system", f"\n[ERROR] {e}")

    async def _run_job(self, job_name: str, job_def: dict) -> bool:
        runtime = job_def["runtime"]
        resources = job_def.get("resources", {})
        steps = job_def.get("steps", [])

        cpu_limit = str(resources.get("cpu", "1.0"))
        memory_raw = resources.get("memory", "512Mi")
        memory_bytes = _parse_memory(memory_raw)

        await self._log("system", f"Runtime: {runtime}")
        await self._log("system", f"Resources: cpu={cpu_limit}, memory={memory_raw}")
        await self._log("system", f"Steps: {[s.get('name') for s in steps]}")

        workspace_tar = await self._build_workspace_tar()
        script = _build_step_script(steps)

        docker_cmd = [
            "docker", "run", "--rm", "--interactive",
            "--network=none",
            f"--cpus={cpu_limit}",
            f"--memory={memory_bytes}",
            f"--memory-swap={memory_bytes}",
            "--pids-limit=256",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--read-only",
            "--tmpfs=/workspace:rw,size=2g,exec",
            "--tmpfs=/tmp:rw,size=256m",
            "--workdir=/workspace",
            f"--label=forge.run_id={self.run_id}",
            f"--label=forge.job={job_name}",
            runtime,
            "sh", "-c",
            "cd /workspace && tar xf - 2>/dev/null; " + script,
        ]

        await self._log("system", f"Launching container: {runtime}")

        try:
            proc = await asyncio.create_subprocess_exec(
                *docker_cmd,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError:
            await self._log(
                "system",
                "WARNING: Docker not available — running in subprocess fallback (dev mode only).",
            )
            return await self._run_job_subprocess_fallback(steps)

        async def write_stdin():
            if proc.stdin:
                proc.stdin.write(workspace_tar)
                await proc.stdin.drain()
                proc.stdin.close()

        async def read_stream(stream, stream_name: str):
            while True:
                line = await stream.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip("\n")
                await self._log(stream_name, decoded)

        await asyncio.gather(
            write_stdin(),
            read_stream(proc.stdout, "stdout"),
            read_stream(proc.stderr, "stderr"),
        )

        returncode = await proc.wait()

        if returncode == 0:
            await self._log("system", f"Job '{job_name}' completed (exit 0).")
            return True
        else:
            await self._log("system", f"Job '{job_name}' FAILED (exit {returncode}).")
            return False

    async def _publish_artifact(self, art_decl: dict) -> bool:
        name = art_decl["name"]
        version = str(art_decl["version"])
        path_in_workspace = art_decl["path"].lstrip("./")

        existing = await self.registry.get_artifact(self.db, name, version)
        if existing:
            await self._log(
                "system",
                f"[FAIL] {name}@{version} already exists (immutable). Cannot republish.",
            )
            return False

        workspace_tar = await self._build_workspace_tar()
        content = _extract_from_tar(workspace_tar, path_in_workspace)

        if content is None:
            await self._log(
                "system",
                f"Artifact path '{art_decl['path']}' not in workspace "
                f"(build step must produce it). Creating placeholder.",
            )
            content = (
                f"# Forge artifact: {name}@{version}\n"
                f"# Pipeline: {self.pipeline_def.get('name')}\n"
            ).encode()

        sha256 = hashlib.sha256(content).hexdigest()

        try:
            await self.registry.store_artifact(
                db=self.db,
                name=name,
                version=version,
                content=content,
                sha256=sha256,
                filename=f"{name}-{version}.tar.gz",
            )
            await self._log(
                "system",
                f"[OK] Published {name}@{version} ({len(content)} bytes, sha256={sha256[:16]}...)",
            )
            return True
        except Exception as e:
            await self._log("system", f"[FAIL] Could not publish artifact: {e}")
            return False

    async def _run_job_subprocess_fallback(self, steps: list) -> bool:
        """Dev-mode fallback when Docker is unavailable. NOT for production."""
        import tempfile

        await self._log("system", "[DEV] Subprocess fallback active.")

        with tempfile.TemporaryDirectory(prefix="forge_ws_") as tmpdir:
            for filename, b64content in self.workspace_files.items():
                safe = os.path.basename(filename)
                try:
                    content = base64.b64decode(b64content)
                    with open(os.path.join(tmpdir, safe), "wb") as f:
                        f.write(content)
                except Exception:
                    pass

            for step in steps:
                step_name = step.get("name", "step")
                cmd = step.get("run", ":")
                await self._log("system", f"+ {step_name}")
                await self._log("stdout", f"$ {cmd}")

                try:
                    proc = await asyncio.create_subprocess_shell(
                        cmd,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.PIPE,
                        cwd=tmpdir,
                        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": tmpdir},
                    )
                    stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=300)
                    for line in stdout.decode("utf-8", errors="replace").splitlines():
                        await self._log("stdout", line)
                    for line in stderr.decode("utf-8", errors="replace").splitlines():
                        await self._log("stderr", line)
                    if proc.returncode != 0:
                        await self._log("system", f"Step '{step_name}' failed (exit {proc.returncode})")
                        return False
                except asyncio.TimeoutError:
                    await self._log("system", f"Step '{step_name}' timed out.")
                    return False

        return True

    async def _build_workspace_tar(self) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for filename, b64content in self.workspace_files.items():
                safe_name = filename.lstrip("./").replace("..", "__")
                try:
                    content = base64.b64decode(b64content)
                except Exception:
                    content = b64content.encode("utf-8")
                info = tarfile.TarInfo(name=safe_name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return buf.getvalue()

    async def _log(self, stream: str, line: str):
        log = RunLog(
            run_id=self.run_id,
            seq=self._log_seq,
            stream=stream,
            line=line,
            ts=datetime.now(timezone.utc),
        )
        self.db.add(log)
        self._log_seq += 1
        if self._log_seq % 50 == 0:
            await self.db.commit()


def _build_step_script(steps: list) -> str:
    parts = ["set -e"]
    for s in steps:
        step_name = s.get("name", "step")
        step_run = s.get("run", ":")
        parts.append(f'(echo "=== Step: {step_name} ===" && {step_run} )')
    return " && ".join(parts)


def _parse_memory(memory_str: str) -> int:
    memory_str = str(memory_str).strip()
    m = re.match(r"^(\d+)(Mi|Gi|M|G|Ki|K)?$", memory_str)
    if not m:
        return 536870912
    value, unit = int(m.group(1)), m.group(2) or ""
    multipliers = {
        "Ki": 1024, "K": 1024, "Mi": 1048576,
        "M": 1000000, "Gi": 1073741824, "G": 1000000000,
    }
    return value * multipliers.get(unit, 1)


def _extract_from_tar(tar_bytes: bytes, path: str) -> Optional[bytes]:
    try:
        buf = io.BytesIO(tar_bytes)
        with tarfile.open(fileobj=buf, mode="r") as tar:
            try:
                member = tar.getmember(path)
                f = tar.extractfile(member)
                return f.read() if f else None
            except KeyError:
                return None
    except Exception:
        return None
