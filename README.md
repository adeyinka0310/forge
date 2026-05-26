Forge — CI/CD Platform with Integrated Artifact Registry

> A production-grade CI/CD platform built from scratch. Not a wrapper around shell scripts.
> A system you can trust with real builds.

[![Status](https://img.shields.io/badge/status-live-brightgreen)]()
[![Python](https://img.shields.io/badge/python-3.12-blue)]()
[![Docker](https://img.shields.io/badge/docker-27.x-blue)]()
[![Tests](https://img.shields.io/badge/tests-11%2F11%20passing-brightgreen)]()

---

## What Is This?

Forge is a self-hosted CI/CD platform with two cooperating systems built into one HTTP API:

1. **A CI Engine** — reads pipeline YAML files, spins up genuinely isolated Docker
   containers for each build, streams logs live as they happen, and reports run status.
   Think of it as a mini GitHub Actions runner that you own completely.

2. **An Artifact Registry** — stores build outputs (libraries, binaries, packages) with
   version pinning, SHA-256 checksum verification, semver resolution, and immutability.
   Think of it as a mini npm registry or Artifactory that lives on your own server.

### Why Was This Built?

A real problem was identified at HNG:

- Internal libraries were being built ad-hoc on developer laptops with no consistency
- Dependencies were pulled straight from public registries with zero verification
- Versioning was inconsistent across teams — nobody knew which version was "the one"
- A junior developer pulled a typosquatted package (a malicious package with a name
  similar to a real one), which is a serious supply chain security incident

Forge solves all of this. Every dependency is verified. Every artifact is immutable.
Every build runs in an isolated container that cannot touch the internet, cannot
escape to the host filesystem, and cannot exhaust system memory.

---

## Live Demo
API Base URL : http://18.208.197.99:8000
Interactive Docs : http://18.208.197.99:8000/docs
Health Check : http://18.208.197.99:8000/health

---

## All 8 Required Capabilities — All Passing

| # | Capability | Result |
|---|---|---|
| 1 | Pipeline builds and publishes `lib-core@1.0.0` | ✅ Pass |
| 2 | Pipeline declares `lib-core@^1.0.0`, publishes `lib-http@1.0.0` | ✅ Pass |
| 3 | Pipeline declares both above, publishes `service-api@0.1.0` | ✅ Pass |
| 4 | Direct upload with wrong checksum → rejected with `400` | ✅ Pass |
| 5 | Duplicate upload of `lib-core@1.0.0` → rejected with `409` | ✅ Pass |
| 6 | Pipeline with impossible version constraint → fails at resolution, build never starts | ✅ Pass |
| 7 | Build step attempts network egress → blocked at container level | ✅ Pass |
| 8 | Pipeline producing ~50MB log output → streams live, never buffered | ✅ Pass |

---

## Architecture
                ┌─────────────────────────────────────────────┐
                │              Forge API (Python)              │
                │                                              │
Client ──── Nginx ─►  ┌─────────────────┐  ┌──────────────────┐ │
HTTP / SSE         │  │   CI Engine      │  │ Artifact Registry │ │
│  │                  │  │                   │ │
│  │ • YAML parsing   │  │ • Semver resolve  │ │
│  │ • Dep resolution │  │ • SHA-256 verify  │ │
│  │ • Job execution  │  │ • Immutable store │ │
│  │ • Log streaming  │  │ • Version index   │ │
│  └────────┬─────────┘  └────────┬──────────┘ │
│           │                      │            │
│      Docker API           /data/registry      │
│           │               (filesystem blobs)  │
└───────────┼────────────────────────────────────┘
│
┌─────────────────▼──────────────────────────┐
│        Isolated Build Container             │
│        e.g. alpine:3.18                     │
│                                             │
│  --network=none    no internet access       │
│  --read-only       cannot write to host     │
│  --cap-drop=ALL    no Linux capabilities    │
│  --memory=512m     hard OOM kill limit      │
│  --pids-limit=256  no fork bombs            │
│  --tmpfs=/workspace  isolated scratch space │
└─────────────────────────────────────────────┘

### Data Flow for a Pipeline Run

Client POSTs pipeline YAML
│
▼
YAML validated (strict — unknown fields rejected)
│
▼
Dependencies resolved against registry (semver matching)
── if impossible → 409 returned, nothing else happens ──►  STOP
│
▼
PipelineRun record created in SQLite (status: queued)
│
▼
Docker container launched with full isolation flags
│
▼
Workspace files injected via stdin tar stream
│
▼
Steps executed inside container (set -e, exit on failure)
stdout/stderr streamed → SQLite log table (50-line batches)
│
▼
Artifacts published to registry with SHA-256 recorded
│
▼
PipelineRun status updated → success or failed
│
▼
SSE stream sends final { event: done } to any listeners


---

## Tech Stack

| Layer | Technology | Why |
|---|---|---|
| Language | Python 3.12 | Async-native, readable, fast enough |
| Web framework | FastAPI | Async, automatic OpenAPI docs, excellent for SSE |
| Database | SQLite (via SQLAlchemy async) | Zero-config, sufficient for CI workloads, ACID |
| Container runtime | Docker (via CLI subprocess) | Industry standard, proven isolation primitives |
| Reverse proxy | Nginx | Handles SSE buffering correctly, large uploads |
| Deployment | Docker Compose | Reproducible, simple, single-command deploy |
| Semver | `packaging` library | Correct PEP 440 / npm-compatible resolution |
| Testing | pytest + httpx | Async-compatible, clean integration test style |

Part 2 of 3 — API Reference + Pipeline YAML + Security
Paste this directly after Part 1:
markdown---

## Project Structure
forge/
├── forge_api/
│   ├── init.py          # Package marker
│   ├── main.py              # FastAPI app — all HTTP endpoints
│   ├── database.py          # SQLAlchemy async engine and session factory
│   ├── models.py            # ORM models: Artifact, PipelineRun, RunLog
│   ├── pipeline_validator.py # Strict YAML schema validator (no unknown fields)
│   ├── registry.py          # Artifact storage, checksum, semver resolution
│   ├── runner.py            # Docker-based isolated job execution + log streaming
│   ├── log_streamer.py      # Batched DB log writes, SSE tail logic
│   └── security.py          # Container flag builder, escape pattern detection
├── tests/
│   └── test_forge.py        # Full integration test suite (all 8 cases + unit tests)
├── docker/
│   └── Dockerfile           # Production image with Docker CLI embedded
├── nginx/
│   ├── nginx.conf           # Global config (buffering off for SSE)
│   └── conf.d/forge.conf    # Upstream routing + SSE-specific location blocks
├── docker-compose.yml       # forge-api + nginx services
└── requirements.txt         # Python dependencies

---

## API Reference

### Health

| Method | Path | Description |
|--------|------|-------------|
| GET | `/health` | Service health check |

---

### Artifact Registry

| Method | Path | Description |
|--------|------|-------------|
| PUT | `/registry/{name}/{version}` | Upload an artifact |
| GET | `/registry/{name}/{version}` | Get artifact metadata |
| GET | `/registry/{name}/{version}/download` | Download artifact blob |
| GET | `/registry/{name}` | List all versions of a package |
| POST | `/registry/resolve` | Resolve semver dependency list |

#### Upload an artifact

```bash
curl -X PUT http://localhost:8000/registry/lib-core/1.0.0 \
  -F "file=@./lib-core-1.0.0.tar.gz" \
  -H "X-Checksum-SHA256: $(sha256sum lib-core-1.0.0.tar.gz | cut -d' ' -f1)"
```

Response `200`:
```json
{
  "name": "lib-core",
  "version": "1.0.0",
  "sha256": "a3f5c2...",
  "size": 48210,
  "created_at": "2026-05-26T07:36:34Z"
}
```

Error `400` — wrong checksum:
```json
{ "detail": "Checksum mismatch. Provided: aaa..., Computed: a3f5c2..." }
```

Error `409` — already exists:
```json
{ "detail": "Artifact lib-core@1.0.0 already exists. Artifact registry is immutable." }
```

#### Resolve dependencies

```bash
curl -X POST http://localhost:8000/registry/resolve \
  -H "Content-Type: application/json" \
  -d '{"dependencies": [{"name": "lib-core", "version": "^1.0.0"}]}'
```

Response:
```json
{
  "resolved": [
    {
      "name": "lib-core",
      "requested": "^1.0.0",
      "resolved": "1.0.0",
      "sha256": "a3f5c2..."
    }
  ]
}
```

---

### CI Engine

| Method | Path | Description |
|--------|------|-------------|
| POST | `/pipelines/run` | Submit a pipeline for execution |
| GET | `/pipelines/{run_id}` | Get run status |
| GET | `/pipelines/{run_id}/logs` | Get all logs (buffered, for completed runs) |
| GET | `/pipelines/{run_id}/logs/stream` | Stream logs live via Server-Sent Events |
| GET | `/pipelines` | List recent runs |

#### Submit a pipeline

```bash
curl -X POST http://localhost:8000/pipelines/run \
  -H "Content-Type: application/json" \
  -d '{
    "pipeline_yaml": "name: my-build\nversion: 1.0.0\njobs:\n  build:\n    runtime: alpine:3.18\n    resources: {cpu: 1.0, memory: 512Mi}\n    steps:\n      - {name: test, run: \"echo hello\"}\nartifacts: []",
    "workspace_files": {}
  }'
```

Response `202`:
```json
{
  "run_id": "abc123-...",
  "status": "queued",
  "pipeline_name": "my-build",
  "log_stream_url": "/pipelines/abc123-.../logs/stream"
}
```

#### Stream logs live

```bash
curl -N http://localhost:8000/pipelines/abc123-.../logs/stream
```

Output (Server-Sent Events):
data: {"seq": 0, "stream": "system", "line": "=== Forge Pipeline: my-build@1.0.0 ==="}
data: {"seq": 1, "stream": "stdout", "line": "hello"}
data: {"seq": 2, "stream": "system", "line": "[OK] Pipeline succeeded."}
data: {"event": "done", "status": "success"}

---

## Pipeline YAML Format

```yaml
# Required: pipeline name (alphanumeric, dots, dashes, underscores)
name: build-lib-http

# Required: pipeline version (strict semver x.y.z)
version: 1.0.0

# Optional: dependencies resolved from internal registry before build starts
dependencies:
  - name: lib-core
    version: "^1.0.0"   # supports ^, ~, >=, <=, >, <, exact

# Required: one or more named jobs
jobs:
  build:
    # Required: one of the supported runtimes
    runtime: alpine:3.18

    # Optional: resource limits enforced at container level
    resources:
      cpu: 1.0        # cores (0 < cpu <= 8)
      memory: 512Mi   # Mi or Gi

    # Required: list of steps, executed in order, exit on first failure
    steps:
      - name: test
        run: "sh ./test.sh"
      - name: package
        run: "tar czf out.tar.gz src/"

# Optional: artifacts to publish to registry after successful build
artifacts:
  - name: lib-http
    version: 1.0.0
    path: ./out.tar.gz
```

### Supported Runtimes
alpine:3.18      alpine:3.19      alpine:3.20
ubuntu:22.04     ubuntu:24.04
python:3.11-alpine   python:3.12-alpine
node:18-alpine   node:20-alpine
golang:1.22-alpine

### Semver Constraint Reference

| Constraint | Meaning | Example matches |
|---|---|---|
| `^1.2.3` | Same major, >= current | 1.2.3, 1.9.9 — not 2.0.0 |
| `~1.2.3` | Same major+minor, >= current | 1.2.3, 1.2.9 — not 1.3.0 |
| `>=1.2.0` | Greater than or equal | 1.2.0, 2.0.0 |
| `1.2.3` | Exact version only | 1.2.3 only |

### Strict Validation Rules

The validator rejects pipelines with:
- Unknown fields at any level (top-level, job, step, artifact, dependency)
- Invalid or unsupported runtime images
- Missing required fields (`name`, `version`, `jobs`, step `run` commands)
- Invalid semver strings
- CPU outside range `0 < cpu <= 8`
- Memory in wrong format (must be `512Mi`, `1Gi`, etc.)

---

## Security Model

Build containers are locked down with six independent Docker mechanisms:

### 1. No Network Access
--network=none
The container has no network interface at all. `wget`, `curl`, `pip install`,
`npm install` — all fail immediately. The only way to get dependencies into a
build is through the Forge registry, which is the entire point.

### 2. Read-Only Root Filesystem
--read-only
--tmpfs=/workspace:rw,size=2g,exec
--tmpfs=/tmp:rw,size=256m
The container cannot write anywhere on the host. The only writable surfaces are
in-memory tmpfs volumes that vanish when the container exits.

### 3. No Linux Capabilities
--cap-drop=ALL
--security-opt=no-new-privileges
Capabilities are what allow processes to do privileged things — mount filesystems,
change file ownership, load kernel modules, etc. Dropping all of them means a
build step cannot escalate privileges even if it finds a vulnerability.

### 4. Memory Hard Limit
--memory=512m
--memory-swap=512m
Setting swap equal to memory disables swap entirely. When a process hits the
limit it is OOM-killed immediately. The host is protected from memory exhaustion.

### 5. Process Limit
--pids-limit=256
Prevents fork bombs — a malicious script that spawns thousands of child processes
to exhaust the OS process table.

### 6. Immutable Artifacts
Once `lib-core@1.0.0` is published, it cannot be overwritten. Ever. This means:
- You always know exactly what you deployed
- A compromised developer account cannot silently replace a dependency
- The typosquatting incident that prompted this project cannot happen internally

Part 3 of 3 — Deployment, Testing, GitHub Guide, Plain English Explanation
markdown---

## Deployment

### Requirements

- Ubuntu 22.04 or 24.04 VPS
- 4 vCPU / 4 GB RAM / 40 GB disk
- Ports 80 and 8000 open in firewall / security group

### Step-by-step

```bash
# 1. Install Docker
curl -fsSL https://get.docker.com | sh

# 2. Install Docker Compose
mkdir -p /usr/local/lib/docker/cli-plugins
curl -SL https://github.com/docker/compose/releases/download/v2.27.0/docker-compose-linux-x86_64 \
  -o /usr/local/lib/docker/cli-plugins/docker-compose
chmod +x /usr/local/lib/docker/cli-plugins/docker-compose

# 3. Clone the repo
git clone https://github.com/YOUR_USERNAME/forge.git /opt/forge
cd /opt/forge

# 4. Build and start
docker compose build
docker compose up -d

# 5. Verify
curl http://localhost:8000/health
```

### Reset to clean state (wipes all data)

```bash
docker compose down -v
docker compose up -d
```

---

## Running Tests

```bash
# Install test dependencies on the host
pip3 install --break-system-packages pytest httpx packaging sqlalchemy

# Run all 11 tests against the live server
cd /opt/forge
FORGE_URL=http://localhost:8000 PYTHONPATH=/opt/forge python3 -m pytest tests/test_forge.py -v -s
```

Expected output:
tests/test_forge.py::test_case1_build_and_publish_lib_core    PASSED
tests/test_forge.py::test_case2_lib_http_with_semver_dep      PASSED
tests/test_forge.py::test_case3_service_api_two_deps          PASSED
tests/test_forge.py::test_case4_wrong_checksum_rejected       PASSED
tests/test_forge.py::test_case5_duplicate_upload_rejected     PASSED
tests/test_forge.py::test_case6_version_conflict_fails_at_resolution  PASSED
tests/test_forge.py::test_case7_network_egress_blocked        PASSED
tests/test_forge.py::test_case8_large_log_streams_live        PASSED
tests/test_forge.py::test_semver_caret                        PASSED
tests/test_forge.py::test_semver_tilde                        PASSED
tests/test_forge.py::test_validator_rejects_unknown_field     PASSED
11 passed in 72.3s

> Note: Run `docker compose down -v && docker compose up -d` before each full
> test run to start from a clean state. Cases 1–3 are sequential and depend
> on artifacts published by earlier cases.

---

## GitHub Setup Guide

### First time — initialize and push

```bash
# On your server, in /opt/forge
cd /opt/forge

# Initialize git
git init
git branch -M main

# Create a .gitignore so you don't commit database files or secrets
cat > .gitignore << 'EOF'
__pycache__/
*.pyc
*.pyo
.pytest_cache/
*.db
*.db-shm
*.db-wal
/data/
.env
*.env
forge-data/
EOF

# Stage all files
git add .

# First commit
git commit -m "feat: initial Forge CI/CD platform implementation

- CI engine: YAML pipeline execution in isolated Docker containers
- Artifact registry: semver resolution, checksum verification, immutability
- Live log streaming via Server-Sent Events
- Full container isolation: no network, read-only fs, no capabilities
- All 8 required test cases passing"

# Add your GitHub remote (create an empty repo on GitHub first)
git remote add origin https://github.com/YOUR_USERNAME/forge.git

# Push
git push -u origin main
```

### Creating the repo on GitHub

1. Go to github.com and log in
2. Click the **+** icon top right → **New repository**
3. Name it `forge`
4. Set it to **Public**
5. Do NOT check "Initialize with README" (you already have files)
6. Click **Create repository**
7. Copy the HTTPS URL it shows you
8. Use that URL in the `git remote add` command above

### After making changes

```bash
git add .
git commit -m "fix: describe what you changed"
git push
```

---

## Plain English Explanation

### What problem does this solve?

Imagine a software company where every developer builds their own version of shared
libraries on their own laptop. When someone deploys to production, nobody is sure
which version they're using. One day someone installs a package called `reqeusts`
instead of `requests` — a typo — and that fake package steals credentials. This
actually happens. It happened here.

Forge is the answer. It gives the team a single controlled place where:
- Libraries are built, tested, and stored with a proper version number
- No one can overwrite a published version — ever
- All dependencies are verified with a checksum before use
- All builds happen in identical, controlled environments

### What is a CI/CD platform?

**CI** stands for Continuous Integration. It means every time code changes, it gets
built and tested automatically. You don't do it manually.

**CD** stands for Continuous Delivery. It means the tested, built output gets
packaged up and made available to deploy automatically.

Forge handles the CI part: you give it a recipe (the pipeline YAML), it runs
your build and tests in a clean environment, and if everything passes, it
packages your output and saves it to the registry.

### What is an artifact registry?

When you build a library — say `lib-core` — the output is a file. That file
needs to be stored somewhere with a version number so other projects can
depend on it reliably.

An artifact registry is that storage. Like npm for JavaScript or PyPI for
Python, but private and internal. Forge's registry adds checksum verification
(so you know the file hasn't been tampered with) and immutability (so old
versions can never be replaced).

### What is container isolation and why does it matter?

When a build runs, the code being built can do anything a normal program can
do — read files, make network requests, use memory. Without isolation, a
malicious or buggy build script could steal secrets from the server, download
malware, or crash the machine by using all the RAM.

Docker containers let you put a wall around a process. Forge uses every
available wall:

- **No network** — the build cannot phone home or download anything
- **Read-only filesystem** — the build cannot write to the server's disk
- **No capabilities** — the build cannot become root or change system settings
- **Memory limit** — the build cannot crash the server by using all RAM
- **Process limit** — the build cannot spawn thousands of processes

A build either succeeds within those walls, or fails. It cannot cause damage.

### What is semver and why does resolution matter?

Semver (semantic versioning) is a numbering system: `1.2.3` where:
- `1` = major version (breaking changes)
- `2` = minor version (new features, backwards compatible)
- `3` = patch version (bug fixes)

When a project says it needs `lib-core@^1.0.0`, the `^` means "version 1.x.x,
any patch or minor, but not version 2". Forge looks at everything in the
registry and picks the highest version that fits.

The critical design decision is that this resolution happens **before the build
starts**. If no version fits — say you need `^99.0.0` and only `1.0.0` exists
— Forge tells you immediately with a `409` error. It does not start the build,
waste compute time, and then fail twenty minutes later. This is called failing
fast.

### What is live log streaming and why is it hard?

When a build runs for ten minutes, you want to see output as it happens, not
wait for it all to arrive at the end. This is what your terminal shows when
you run a command — you see each line as it's printed.

Over HTTP this is called Server-Sent Events (SSE). The server keeps the
connection open and sends new data as it arrives, like a one-way chat.

The hard part is scale. A build generating 50MB of logs (hundreds of thousands
of lines) cannot be held in memory until the build finishes. Forge writes logs
to the database in batches of 50 lines as they arrive, and the SSE endpoint
reads from the database every 100ms and pushes new lines to whoever is watching.
Nothing is buffered in memory. The nginx proxy is configured specifically to
not buffer these responses.

### What is the pipeline YAML?

It is a recipe file. You write it and hand it to Forge. It says:

- What this pipeline is called and what version it produces
- What libraries it needs (dependencies)
- What environment to build in (alpine Linux, Ubuntu, Python, etc.)
- How much CPU and memory the build is allowed to use
- What commands to run, in order
- What file to publish when done

Forge reads the recipe, validates every field strictly (no typos allowed, no
unknown fields, no unsupported runtimes), and then executes it exactly.

---

## License

MIT — use it, modify it, deploy it.

---

## Author

Built for the HNG Platform Engineering track.  
The goal: replace ad-hoc laptop builds and unverified public dependencies
with a trustworthy internal platform.
