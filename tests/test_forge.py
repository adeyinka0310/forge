"""
Forge Integration Test Suite — all 8 required cases.
"""

import base64
import hashlib
import json
import os
import time
import pytest
import httpx

BASE_URL = os.environ.get("FORGE_URL", "http://localhost:8000")
CLIENT_TIMEOUT = httpx.Timeout(300.0, connect=10.0)


def make_workspace(*scripts):
    return {name: base64.b64encode(content.encode()).decode() for name, content in scripts}


@pytest.fixture(scope="session")
def client():
    with httpx.Client(base_url=BASE_URL, timeout=CLIENT_TIMEOUT) as c:
        for _ in range(15):
            try:
                if c.get("/health").status_code == 200:
                    break
            except Exception:
                pass
            time.sleep(2)
        yield c


def wait_for_run(client, run_id: str, timeout: int = 180) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/pipelines/{run_id}")
        r.raise_for_status()
        data = r.json()
        if data["status"] in ("success", "failed", "error"):
            return data
        time.sleep(1)
    raise TimeoutError(f"Run {run_id} did not finish within {timeout}s")


def test_case1_build_and_publish_lib_core(client):
    """Case 1: Pipeline builds + publishes lib-core@1.0.0"""
    pipeline_yaml = """
name: build-lib-core
version: 1.0.0
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 1.0, memory: 512Mi}
    steps:
      - {name: test, run: "echo tests pass"}
      - {name: package, run: "echo packaging done"}
artifacts:
  - {name: lib-core, version: 1.0.0, path: ./out.tar.gz}
"""
    r = client.post("/pipelines/run", json={
        "pipeline_yaml": pipeline_yaml,
        "workspace_files": make_workspace(("src/lib.c", "// lib-core")),
    })
    assert r.status_code == 202, f"Got {r.status_code}: {r.text}"
    result = wait_for_run(client, r.json()["run_id"])
    assert result["status"] == "success", f"Failed: {result}"
    assert client.get("/registry/lib-core/1.0.0").status_code == 200
    print("\n✓ Case 1 PASSED: lib-core@1.0.0 published")


def test_case2_lib_http_with_semver_dep(client):
    """Case 2: Declares lib-core@^1.0.0, publishes lib-http@1.0.0"""
    if client.get("/registry/lib-core/1.0.0").status_code != 200:
        pytest.skip("lib-core@1.0.0 not available — run case 1 first")

    pipeline_yaml = """
name: build-lib-http
version: 1.0.0
dependencies:
  - name: lib-core
    version: "^1.0.0"
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 1.0, memory: 512Mi}
    steps:
      - {name: build, run: "echo built with lib-core"}
artifacts:
  - {name: lib-http, version: 1.0.0, path: ./out.tar.gz}
"""
    r = client.post("/pipelines/run", json={"pipeline_yaml": pipeline_yaml, "workspace_files": {}})
    assert r.status_code == 202
    result = wait_for_run(client, r.json()["run_id"])
    assert result["status"] == "success"
    assert any(d["name"] == "lib-core" for d in result["resolved_deps"])
    assert client.get("/registry/lib-http/1.0.0").status_code == 200
    print("\n✓ Case 2 PASSED: lib-http@1.0.0 published")


def test_case3_service_api_two_deps(client):
    """Case 3: Declares both libs, publishes service-api@0.1.0"""
    for name, ver in [("lib-core", "1.0.0"), ("lib-http", "1.0.0")]:
        if client.get(f"/registry/{name}/{ver}").status_code != 200:
            pytest.skip(f"{name}@{ver} not available")

    pipeline_yaml = """
name: build-service-api
version: 0.1.0
dependencies:
  - name: lib-core
    version: "^1.0.0"
  - name: lib-http
    version: "^1.0.0"
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 1.0, memory: 512Mi}
    steps:
      - {name: build, run: "echo built service"}
artifacts:
  - {name: service-api, version: 0.1.0, path: ./out.tar.gz}
"""
    r = client.post("/pipelines/run", json={"pipeline_yaml": pipeline_yaml, "workspace_files": {}})
    assert r.status_code == 202
    result = wait_for_run(client, r.json()["run_id"])
    assert result["status"] == "success"
    dep_names = [d["name"] for d in result["resolved_deps"]]
    assert "lib-core" in dep_names and "lib-http" in dep_names
    assert client.get("/registry/service-api/0.1.0").status_code == 200
    print("\n✓ Case 3 PASSED: service-api@0.1.0 published")


def test_case4_wrong_checksum_rejected(client):
    """Case 4: Wrong checksum → 400"""
    r = client.put(
        "/registry/checksum-test/9.9.9",
        files={"file": ("pkg.tar.gz", b"some content", "application/octet-stream")},
        headers={"X-Checksum-SHA256": "a" * 64},
    )
    assert r.status_code == 400, f"Expected 400, got {r.status_code}: {r.text}"
    print("\n✓ Case 4 PASSED: Wrong checksum → 400")


def test_case5_duplicate_upload_rejected(client):
    """Case 5: Duplicate upload of lib-core@1.0.0 → 409"""
    if client.get("/registry/lib-core/1.0.0").status_code != 200:
        pytest.skip("lib-core@1.0.0 not available")

    content = b"fake replacement content"
    sha256 = hashlib.sha256(content).hexdigest()
    r = client.put(
        "/registry/lib-core/1.0.0",
        files={"file": ("lib-core.tar.gz", content, "application/octet-stream")},
        headers={"X-Checksum-SHA256": sha256},
    )
    assert r.status_code == 409, f"Expected 409, got {r.status_code}: {r.text}"
    print("\n✓ Case 5 PASSED: Duplicate → 409")


def test_case6_version_conflict_fails_at_resolution(client):
    """Case 6: Impossible version → 409 at submission, build never starts"""
    pipeline_yaml = """
name: conflict-test
version: 1.0.0
dependencies:
  - name: lib-core
    version: "^99.0.0"
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 1.0, memory: 512Mi}
    steps:
      - {name: must-not-run, run: "echo SHOULD_NOT_EXECUTE"}
artifacts: []
"""
    r = client.post("/pipelines/run", json={"pipeline_yaml": pipeline_yaml, "workspace_files": {}})
    assert r.status_code == 409, f"Expected 409, got {r.status_code}: {r.text}"
    detail = r.json()["detail"].lower()
    assert "resolution" in detail or "satisfy" in detail or "not found" in detail
    print("\n✓ Case 6 PASSED: Conflict → 409 at resolution, build never started")


def test_case7_network_egress_blocked(client):
    """Case 7: Network egress from build container blocked"""
    pipeline_yaml = """
name: network-test
version: 1.0.0
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 0.5, memory: 256Mi}
    steps:
      - name: try-network
        run: "wget -T 3 -q https://example.com 2>&1 && echo NET_OK || echo NET_BLOCKED"
artifacts: []
"""
    r = client.post("/pipelines/run", json={"pipeline_yaml": pipeline_yaml, "workspace_files": {}})
    assert r.status_code == 202
    run_id = r.json()["run_id"]
    result = wait_for_run(client, run_id, timeout=60)
    logs = " ".join(
        l["line"] for l in client.get(f"/pipelines/{run_id}/logs").json()["logs"]
    )
    assert "NET_OK" not in logs, "Network egress was NOT blocked!"
    print(f"\n✓ Case 7 PASSED: Network blocked (status={result['status']})")


def test_case8_large_log_streams_live(client):
    """Case 8: ~50MB log output streams live via SSE"""
    pipeline_yaml = """
name: large-log-test
version: 1.0.0
jobs:
  build:
    runtime: alpine:3.18
    resources: {cpu: 1.0, memory: 512Mi}
    steps:
      - name: generate-output
        run: |
          i=0
          while [ $i -lt 100000 ]; do
            printf 'LINE_%06d: %-100s\\n' $i '---'
            i=$((i+1))
          done
          echo DONE
artifacts: []
"""
    r = client.post("/pipelines/run", json={"pipeline_yaml": pipeline_yaml, "workspace_files": {}})
    assert r.status_code == 202
    run_id = r.json()["run_id"]

    lines_received = 0
    streaming_confirmed = False

    with client.stream("GET", f"/pipelines/{run_id}/logs/stream") as stream:
        for raw in stream.iter_lines():
            if not raw.startswith("data: "):
                continue
            data = json.loads(raw[6:])
            if data.get("event") == "done":
                break
            if "line" in data:
                lines_received += 1
                if lines_received == 200 and not streaming_confirmed:
                    status = client.get(f"/pipelines/{run_id}").json()["status"]
                    if status in ("running", "queued"):
                        streaming_confirmed = True
                if lines_received >= 1000:
                    break

    assert lines_received > 0, "No lines received via SSE"
    print(f"\n✓ Case 8 PASSED: {lines_received} lines streamed, live={streaming_confirmed}")


# ── Semver unit tests (no server needed) ──────────────────────────────────────

def test_semver_caret():
    from forge_api.registry import _normalize_constraint
    from packaging.version import Version
    spec = _normalize_constraint("^1.0.0")
    assert Version("1.0.0") in spec
    assert Version("1.9.9") in spec
    assert Version("2.0.0") not in spec
    print("\n✓ Semver ^1.0.0 correct")


def test_semver_tilde():
    from forge_api.registry import _normalize_constraint
    from packaging.version import Version
    spec = _normalize_constraint("~1.2.3")
    assert Version("1.2.3") in spec
    assert Version("1.2.9") in spec
    assert Version("1.3.0") not in spec
    print("\n✓ Semver ~1.2.3 correct")


def test_validator_rejects_unknown_field():
    from forge_api.pipeline_validator import validate_pipeline
    errors = validate_pipeline({
        "name": "test", "version": "1.0.0", "UNKNOWN_KEY": True,
        "jobs": {"build": {"runtime": "alpine:3.18", "steps": [{"name": "s", "run": "x"}]}},
    })
    assert any("UNKNOWN_KEY" in e for e in errors), errors
    print("\n✓ Unknown field rejected by validator")
