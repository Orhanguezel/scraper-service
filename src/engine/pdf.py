"""PDF worker boundary with finite concurrency, wall time and process memory/CPU limits."""
import asyncio
import json
import sys
from pathlib import Path

_slots = asyncio.Semaphore(2)


async def extract_pdf_url(url: str) -> dict:
    try:
        await asyncio.wait_for(_slots.acquire(), timeout=2)
    except TimeoutError:
        return {"state": "failed", "error": "pdf_capacity_busy", "source_url": url}
    process = None
    try:
        process = await asyncio.create_subprocess_exec(sys.executable, "-m", "src.engine.pdf_worker", cwd=str(Path(__file__).resolve().parents[2]), stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        stdout, _ = await asyncio.wait_for(process.communicate(json.dumps({"url": url}).encode()), timeout=25)
        if process.returncode != 0:
            return {"state": "failed", "error": "pdf_worker_resource_limit", "source_url": url}
        return json.loads(stdout)
    except TimeoutError:
        return {"state": "failed", "error": "pdf_timeout", "source_url": url}
    except Exception:
        return {"state": "failed", "error": "pdf_worker_failed", "source_url": url}
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        _slots.release()
