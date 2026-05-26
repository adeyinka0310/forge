"""
Security helpers — container flag builder, escape pattern detection.
"""

import logging
import re

logger = logging.getLogger("forge.security")

ESCAPE_PATTERNS = [
    r"\.\./\.\./",
    r"/proc/\d+/root",
    r"nsenter",
    r"docker\.sock",
    r"--privileged",
    r"CAP_SYS_ADMIN",
    r"/sys/fs/cgroup",
]


def check_command_safety(cmd: str) -> list[str]:
    violations = []
    for pattern in ESCAPE_PATTERNS:
        if re.search(pattern, cmd, re.IGNORECASE):
            violations.append(f"Suspicious pattern: {pattern}")
    return violations


def build_docker_security_flags(
    cpu: float,
    memory_bytes: int,
    run_id: str,
    job_name: str,
    allow_network: bool = False,
) -> list[str]:
    flags = [
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--pids-limit=256",
        f"--cpus={cpu}",
        f"--memory={memory_bytes}",
        f"--memory-swap={memory_bytes}",
        "--oom-kill-disable=false",
    ]
    if not allow_network:
        flags.append("--network=none")
    return flags
