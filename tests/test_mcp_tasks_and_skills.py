import asyncio
import hashlib
from pathlib import Path

from src.core.mcp_skills import CORE_LISTED_SKILLS, scan_skills_directory
from src.core.mcp_tasks import AsyncTaskStore
from src.server import mcp, registered_skills, task_store


def test_omnipress_skills_sha256_and_progressive_disclosure():
    skills_dir = Path(__file__).resolve().parent.parent / ".agents" / "skills"
    scanned = scan_skills_directory(skills_dir)
    assert len(scanned) >= 10
    assert len(registered_skills) == len(scanned)

    listed_names = {s.name for s in scanned if s.listed}
    unlisted_names = {s.name for s in scanned if not s.listed}

    # Core skills devem estar listadas; sub-skills especializadas devem estar ocultas do prompt inicial
    assert "omnipress" in listed_names
    assert "remotion-render" in listed_names
    assert len(listed_names) <= len(CORE_LISTED_SKILLS) + 2
    assert len(unlisted_names) > 0

    for s in scanned:
        expected_sha = hashlib.sha256(s.content.encode("utf-8")).hexdigest()
        assert s.sha256 == expected_sha
        assert s.uri == f"skill://omnipress/{s.name}"


def test_async_task_store_lifecycle_and_cancellation():
    async def _run():
        store = AsyncTaskStore(max_tasks=5, ttl_seconds=60.0)

        async def _quick_job():
            await asyncio.sleep(0.02)
            return {"rendered": True, "path": "/tmp/out.mp4"}

        rec = store.create_task("omnipress_render_video", _quick_job, metadata={"intent": "render"})
        assert rec.status in {"pending", "running"}

        for _ in range(40):
            current = store.get_task(rec.task_id)
            if current and current.status == "completed":
                break
            await asyncio.sleep(0.01)

        done = store.get_task(rec.task_id)
        assert done is not None
        assert done.status == "completed"
        assert done.progress == 1.0
        assert done.result == {"rendered": True, "path": "/tmp/out.mp4"}
        assert done.metadata["intent"] == "render"

        async def _slow_job():
            await asyncio.sleep(5.0)
            return {"ok": True}

        to_cancel = store.create_task("omnipress_render_video", _slow_job)
        await asyncio.sleep(0.01)
        cancelled = store.cancel_task(to_cancel.task_id)
        assert cancelled is not None
        assert cancelled.status == "cancelled"

    asyncio.run(_run())


def test_lowlevel_server_registers_tasks_and_skills_handlers():
    lowlevel = getattr(mcp, "_lowlevel_server", None)
    assert lowlevel is not None
    handlers = getattr(lowlevel, "_request_handlers", {})
    for method in ("tasks/create", "tasks/get", "tasks/cancel", "skills/list", "skills/get"):
        assert method in handlers
    assert task_store is not None
