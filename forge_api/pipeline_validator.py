"""
Strict pipeline YAML validator.
Returns list of error strings; empty list means valid.
Rejects any unknown fields — no silent ignoring.
"""

import re
from typing import Any

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+([.-][a-zA-Z0-9.]+)?$")
SEMVER_RANGE_RE = re.compile(
    r"^(\^|~|>=|<=|>|<|=)?\d+\.\d+\.\d+([.-][a-zA-Z0-9.]+)?$"
)
NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,213}$")
MEMORY_RE = re.compile(r"^\d+(Mi|Gi|M|G)$")

KNOWN_PIPELINE_KEYS = {"name", "version", "dependencies", "jobs", "artifacts"}
KNOWN_DEP_KEYS = {"name", "version"}
KNOWN_JOB_KEYS = {"runtime", "resources", "steps", "env", "timeout"}
KNOWN_RESOURCE_KEYS = {"cpu", "memory"}
KNOWN_STEP_KEYS = {"name", "run", "env", "timeout"}
KNOWN_ARTIFACT_KEYS = {"name", "version", "path"}

VALID_RUNTIMES = {
    "alpine:3.18", "alpine:3.19", "alpine:3.20",
    "ubuntu:22.04", "ubuntu:24.04",
    "python:3.11-alpine", "python:3.12-alpine",
    "node:20-alpine", "node:18-alpine",
    "golang:1.22-alpine",
}


def validate_pipeline(p: Any) -> list[str]:
    errors = []

    if not isinstance(p, dict):
        return ["Pipeline must be a YAML mapping."]

    unknown = set(p.keys()) - KNOWN_PIPELINE_KEYS
    for k in unknown:
        errors.append(f"Unknown top-level field: '{k}'")

    name = p.get("name")
    if not name:
        errors.append("Missing required field: 'name'")
    elif not isinstance(name, str) or not NAME_RE.match(name):
        errors.append(f"'name' must be a valid identifier, got: {name!r}")

    version = p.get("version")
    if version is None:
        errors.append("Missing required field: 'version'")
    else:
        v = str(version)
        if not SEMVER_RE.match(v):
            errors.append(f"'version' must be semver (e.g. 1.0.0), got: {v!r}")

    deps = p.get("dependencies", [])
    if deps is not None:
        if not isinstance(deps, list):
            errors.append("'dependencies' must be a list.")
        else:
            for i, dep in enumerate(deps):
                errors.extend(_validate_dependency(dep, i))

    jobs = p.get("jobs")
    if not jobs:
        errors.append("Missing required field: 'jobs' (must have at least one job).")
    elif not isinstance(jobs, dict):
        errors.append("'jobs' must be a mapping of job_name -> job_definition.")
    else:
        for job_name, job_def in jobs.items():
            errors.extend(_validate_job(job_name, job_def))

    artifacts = p.get("artifacts", [])
    if artifacts is not None:
        if not isinstance(artifacts, list):
            errors.append("'artifacts' must be a list.")
        else:
            for i, art in enumerate(artifacts):
                errors.extend(_validate_artifact_decl(art, i))

    return errors


def _validate_dependency(dep: Any, idx: int) -> list[str]:
    errors = []
    prefix = f"dependencies[{idx}]"

    if not isinstance(dep, dict):
        return [f"{prefix}: must be a mapping with 'name' and 'version'."]

    unknown = set(dep.keys()) - KNOWN_DEP_KEYS
    for k in unknown:
        errors.append(f"{prefix}: unknown field '{k}'")

    name = dep.get("name")
    if not name:
        errors.append(f"{prefix}: missing 'name'")
    elif not NAME_RE.match(str(name)):
        errors.append(f"{prefix}: invalid name {name!r}")

    version = dep.get("version")
    if version is None:
        errors.append(f"{prefix}: missing 'version'")
    else:
        v = str(version)
        if not SEMVER_RANGE_RE.match(v):
            errors.append(f"{prefix}: invalid version range {v!r} (use semver, e.g. ^1.0.0)")

    return errors


def _validate_job(job_name: str, job_def: Any) -> list[str]:
    errors = []
    prefix = f"jobs.{job_name}"

    if not NAME_RE.match(job_name):
        errors.append(f"Job name {job_name!r} is invalid.")

    if not isinstance(job_def, dict):
        return [f"{prefix}: must be a mapping."]

    unknown = set(job_def.keys()) - KNOWN_JOB_KEYS
    for k in unknown:
        errors.append(f"{prefix}: unknown field '{k}'")

    runtime = job_def.get("runtime")
    if not runtime:
        errors.append(f"{prefix}: missing 'runtime'")
    elif runtime not in VALID_RUNTIMES:
        errors.append(
            f"{prefix}: unsupported runtime {runtime!r}. "
            f"Allowed: {sorted(VALID_RUNTIMES)}"
        )

    resources = job_def.get("resources", {})
    if resources:
        if not isinstance(resources, dict):
            errors.append(f"{prefix}.resources: must be a mapping.")
        else:
            unknown_res = set(resources.keys()) - KNOWN_RESOURCE_KEYS
            for k in unknown_res:
                errors.append(f"{prefix}.resources: unknown field '{k}'")

            cpu = resources.get("cpu")
            if cpu is not None:
                try:
                    c = float(cpu)
                    if c <= 0 or c > 8:
                        errors.append(f"{prefix}.resources.cpu: must be 0 < cpu <= 8, got {cpu}")
                except (TypeError, ValueError):
                    errors.append(f"{prefix}.resources.cpu: must be a number, got {cpu!r}")

            memory = resources.get("memory")
            if memory is not None:
                if not MEMORY_RE.match(str(memory)):
                    errors.append(
                        f"{prefix}.resources.memory: invalid format {memory!r} (e.g. 512Mi)"
                    )

    steps = job_def.get("steps")
    if not steps:
        errors.append(f"{prefix}: 'steps' must be a non-empty list.")
    elif not isinstance(steps, list):
        errors.append(f"{prefix}: 'steps' must be a list.")
    else:
        for i, step in enumerate(steps):
            errors.extend(_validate_step(step, prefix, i))

    return errors


def _validate_step(step: Any, job_prefix: str, idx: int) -> list[str]:
    errors = []
    prefix = f"{job_prefix}.steps[{idx}]"

    if not isinstance(step, dict):
        return [f"{prefix}: must be a mapping."]

    unknown = set(step.keys()) - KNOWN_STEP_KEYS
    for k in unknown:
        errors.append(f"{prefix}: unknown field '{k}'")

    if not step.get("name"):
        errors.append(f"{prefix}: missing 'name'")

    if not step.get("run"):
        errors.append(f"{prefix}: missing 'run' command")

    return errors


def _validate_artifact_decl(art: Any, idx: int) -> list[str]:
    errors = []
    prefix = f"artifacts[{idx}]"

    if not isinstance(art, dict):
        return [f"{prefix}: must be a mapping."]

    unknown = set(art.keys()) - KNOWN_ARTIFACT_KEYS
    for k in unknown:
        errors.append(f"{prefix}: unknown field '{k}'")

    name = art.get("name")
    if not name:
        errors.append(f"{prefix}: missing 'name'")
    elif not NAME_RE.match(str(name)):
        errors.append(f"{prefix}: invalid name {name!r}")

    version = art.get("version")
    if version is None:
        errors.append(f"{prefix}: missing 'version'")
    else:
        if not SEMVER_RE.match(str(version)):
            errors.append(f"{prefix}: invalid version {version!r}")

    if not art.get("path"):
        errors.append(f"{prefix}: missing 'path'")

    return errors
