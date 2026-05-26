"""
Artifact Registry — storage, versioning, checksum verification, semver resolution.
"""

import hashlib
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from packaging.version import Version, InvalidVersion
from packaging.specifiers import SpecifierSet, InvalidSpecifier
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import HTTPException

from .models import Artifact

logger = logging.getLogger("forge.registry")

STORAGE_ROOT = Path(os.environ.get("REGISTRY_STORAGE_PATH", "/data/registry"))


class ArtifactRegistry:

    def __init__(self, storage_root: Path = STORAGE_ROOT):
        self.storage_root = storage_root
        self.storage_root.mkdir(parents=True, exist_ok=True)

    def artifact_path(self, name: str, version: str) -> Path:
        return self.storage_root / name / version / "artifact"

    async def store_artifact(
        self,
        db: AsyncSession,
        name: str,
        version: str,
        content: bytes,
        sha256: str,
        filename: str,
    ) -> Artifact:
        path = self.artifact_path(name, version)
        path.parent.mkdir(parents=True, exist_ok=True)

        tmp_path = path.parent / f".tmp_{sha256[:16]}"
        try:
            tmp_path.write_bytes(content)
            tmp_path.rename(path)
        except Exception as e:
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Failed to store artifact: {e}") from e

        artifact = Artifact(
            name=name,
            version=version,
            sha256=sha256,
            size=len(content),
            filename=filename,
            created_at=datetime.now(timezone.utc),
        )
        db.add(artifact)
        await db.commit()
        await db.refresh(artifact)
        return artifact

    async def get_artifact(
        self, db: AsyncSession, name: str, version: str
    ) -> Optional[Artifact]:
        result = await db.execute(
            select(Artifact).where(Artifact.name == name, Artifact.version == version)
        )
        return result.scalar_one_or_none()

    async def list_versions(self, db: AsyncSession, name: str) -> list[dict]:
        result = await db.execute(
            select(Artifact).where(Artifact.name == name).order_by(Artifact.created_at.desc())
        )
        artifacts = result.scalars().all()
        return [
            {
                "version": a.version,
                "sha256": a.sha256,
                "size": a.size,
                "created_at": a.created_at.isoformat(),
            }
            for a in artifacts
        ]

    async def resolve_dependencies(
        self, db: AsyncSession, deps: list[dict]
    ) -> list[dict]:
        resolved = []
        for dep in deps:
            name = dep["name"]
            version_spec = str(dep["version"])

            result = await db.execute(
                select(Artifact).where(Artifact.name == name)
            )
            candidates = result.scalars().all()

            if not candidates:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"No versions of '{name}' found in registry. "
                        f"Cannot resolve '{name}@{version_spec}'."
                    ),
                )

            specifier = _normalize_constraint(version_spec)
            best = _select_best_version(candidates, specifier)

            if best is None:
                available = sorted([c.version for c in candidates])
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"No version of '{name}' satisfies '{version_spec}'. "
                        f"Available: {available}"
                    ),
                )

            resolved.append({
                "name": name,
                "requested": version_spec,
                "resolved": best.version,
                "sha256": best.sha256,
            })
            logger.info(f"Resolved {name}@{version_spec} -> {best.version}")

        return resolved


def _normalize_constraint(spec: str) -> SpecifierSet:
    spec = spec.strip()

    if re.match(r"^\d+\.\d+\.\d+", spec) and not re.match(r"^[^0-9]", spec):
        return SpecifierSet(f"=={spec}")

    if spec.startswith("^"):
        v = spec[1:]
        try:
            parsed = Version(v)
            major = parsed.major
            if major == 0:
                minor = parsed.minor
                if minor == 0:
                    return SpecifierSet(f"=={v}")
                return SpecifierSet(f">={v},<0.{minor + 1}.0")
            return SpecifierSet(f">={v},<{major + 1}.0.0")
        except InvalidVersion:
            raise HTTPException(status_code=400, detail=f"Invalid version: {spec!r}")

    if spec.startswith("~"):
        v = spec[1:]
        try:
            parsed = Version(v)
            return SpecifierSet(f">={v},<{parsed.major}.{parsed.minor + 1}.0")
        except InvalidVersion:
            raise HTTPException(status_code=400, detail=f"Invalid version: {spec!r}")

    try:
        if spec.startswith("=") and not spec.startswith("=="):
            spec = "=" + spec
        return SpecifierSet(
            spec.replace("=", "==", 1) if spec.startswith("=") and "==" not in spec else spec
        )
    except InvalidSpecifier:
        try:
            return SpecifierSet(f"=={spec}")
        except InvalidSpecifier:
            raise HTTPException(status_code=400, detail=f"Cannot parse constraint: {spec!r}")


def _select_best_version(
    candidates: list[Artifact], specifier: SpecifierSet
) -> Optional[Artifact]:
    matching = []
    for c in candidates:
        try:
            v = Version(c.version)
            if v in specifier:
                matching.append((v, c))
        except InvalidVersion:
            continue

    if not matching:
        return None

    matching.sort(key=lambda x: x[0], reverse=True)
    return matching[0][1]
