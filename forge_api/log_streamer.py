"""
Log streaming — batched DB writes and SSE tail logic.
Handles 50MB+ output without buffering in memory.
"""

import asyncio
import logging
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession
from .models import RunLog

logger = logging.getLogger("forge.log_streamer")

BATCH_SIZE = 100
FLUSH_INTERVAL = 0.2


class LogBuffer:
    def __init__(self, run_id: str, db: AsyncSession, initial_seq: int = 0):
        self.run_id = run_id
        self.db = db
        self._seq = initial_seq
        self._buffer: list[RunLog] = []
        self._total_bytes = 0

    async def write(self, stream: str, line: str):
        log = RunLog(
            run_id=self.run_id,
            seq=self._seq,
            stream=stream,
            line=line,
            ts=datetime.now(timezone.utc),
        )
        self.db.add(log)
        self._buffer.append(log)
        self._seq += 1
        self._total_bytes += len(line.encode("utf-8"))

        if len(self._buffer) >= BATCH_SIZE:
            await self.flush()

    async def flush(self):
        if self._buffer:
            await self.db.commit()
            self._buffer.clear()

    @property
    def seq(self) -> int:
        return self._seq

    @property
    def total_bytes(self) -> int:
        return self._total_bytes


async def stream_process_output(
    proc: asyncio.subprocess.Process,
    log_buffer: LogBuffer,
    timeout_seconds: int = 3600,
) -> int:
    async def read_stream(stream, stream_name: str):
        while True:
            try:
                line = await asyncio.wait_for(stream.readline(), timeout=60)
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip("\n\r")
                await log_buffer.write(stream_name, decoded)
            except asyncio.TimeoutError:
                await log_buffer.write(
                    "system", f"[{stream_name}] No output for 60s"
                )
                break
            except Exception as e:
                logger.warning(f"Error reading {stream_name}: {e}")
                break

    try:
        await asyncio.wait_for(
            asyncio.gather(
                read_stream(proc.stdout, "stdout"),
                read_stream(proc.stderr, "stderr"),
            ),
            timeout=timeout_seconds,
        )
    except asyncio.TimeoutError:
        await log_buffer.write("system", f"Build timed out after {timeout_seconds}s")
        try:
            proc.kill()
        except Exception:
            pass

    await log_buffer.flush()
    return await proc.wait()
