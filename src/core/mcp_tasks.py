"""Asynchronous MCP Tasks (`io.modelcontextprotocol/tasks`) for OmniPress.

Allows long-running operations (Remotion video renders, carousel builds, TTS audio
mastering, multi-channel deploys) to be scheduled via `tasks/create` and polled
via `tasks/get` or cancelled via `tasks/cancel` without blocking HTTP requests.
"""

from __future__ import annotations

import asyncio
import inspect
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional

from pydantic import ConfigDict
from mcp.types import RequestParams, Result

TERMINAL_STATES = {"completed", "failed", "cancelled"}


class TasksCreateParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    tool: str
    arguments: Dict[str, Any] = {}


class TasksGetParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    taskId: str


class TasksCancelParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    taskId: str


class TasksUpdateParams(RequestParams):
    model_config = ConfigDict(extra="allow")
    taskId: str
    action: str = "resume"
    input: Optional[Dict[str, Any]] = None


@dataclass
class MCPTaskRecord:
    task_id: str
    tool: str
    status: str = "pending"
    progress: float = 0.0
    result: Optional[Any] = None
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.monotonic)
    updated_at: float = field(default_factory=time.monotonic)
    asyncio_task: Optional[asyncio.Task[Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "taskId": self.task_id,
            "status": self.status,
            "progress": self.progress,
            "metadata": self.metadata,
        }
        if self.result is not None:
            payload["result"] = self.result
        if self.error is not None:
            payload["error"] = self.error
        return payload


class AsyncTaskStore:
    """Bounded, TTL-evicted in-memory store for asynchronous MCP tasks."""

    def __init__(self, max_tasks: int = 100, ttl_seconds: float = 1800.0) -> None:
        self.max_tasks = max_tasks
        self.ttl_seconds = ttl_seconds
        self._tasks: Dict[str, MCPTaskRecord] = {}

    def _evict_if_needed(self) -> None:
        now = time.monotonic()
        expired = [
            tid
            for tid, rec in self._tasks.items()
            if rec.status in TERMINAL_STATES and (now - rec.updated_at) > self.ttl_seconds
        ]
        for tid in expired:
            self._tasks.pop(tid, None)

        while len(self._tasks) >= self.max_tasks:
            oldest_id = next(iter(self._tasks))
            oldest = self._tasks.pop(oldest_id)
            if oldest.asyncio_task and not oldest.asyncio_task.done():
                oldest.asyncio_task.cancel()

    def create_task(
        self,
        tool_name: str,
        coro_factory: Callable[[], Awaitable[Any]],
        metadata: Optional[Dict[str, Any]] = None,
    ) -> MCPTaskRecord:
        self._evict_if_needed()
        task_id = str(uuid.uuid4())
        record = MCPTaskRecord(
            task_id=task_id,
            tool=tool_name,
            status="pending",
            progress=0.0,
            metadata={"tool": tool_name, **(metadata or {})},
        )
        self._tasks[task_id] = record

        async def _runner() -> None:
            if record.status == "cancelled":
                return
            record.status = "running"
            record.progress = 0.1
            record.updated_at = time.monotonic()
            try:
                res = await coro_factory()
                if record.status == "cancelled":
                    return
                record.status = "completed"
                record.progress = 1.0
                record.result = res
                record.updated_at = time.monotonic()
            except asyncio.CancelledError:
                record.status = "cancelled"
                record.updated_at = time.monotonic()
            except Exception as exc:
                if record.status == "cancelled":
                    return
                record.status = "failed"
                record.error = str(exc)
                record.updated_at = time.monotonic()

        record.asyncio_task = asyncio.create_task(_runner())
        return record

    def get_task(self, task_id: str) -> Optional[MCPTaskRecord]:
        return self._tasks.get(task_id)

    def cancel_task(self, task_id: str) -> Optional[MCPTaskRecord]:
        record = self._tasks.get(task_id)
        if not record:
            return None
        if record.status not in TERMINAL_STATES:
            record.status = "cancelled"
            record.updated_at = time.monotonic()
            if record.asyncio_task and not record.asyncio_task.done():
                record.asyncio_task.cancel()
        return record


class _DictResult(Result):
    """Lightweight Result subclass allowing custom JSON-RPC result dicts on lowlevel Server."""

    model_config = ConfigDict(extra="allow")


def _make_result(data: Dict[str, Any]) -> _DictResult:
    return _DictResult.model_validate(data)


def register_mcp_tasks(mcp: Any, task_store: Optional[AsyncTaskStore] = None) -> AsyncTaskStore:
    """Register `tasks/create`, `tasks/get`, and `tasks/cancel` on an MCPServer instance."""
    store = task_store or AsyncTaskStore()
    lowlevel = getattr(mcp, "_lowlevel_server", None)
    if lowlevel is None:
        return store

    async def _execute_tool(tool_name: str, arguments: Dict[str, Any]) -> Any:
        tool_manager = getattr(mcp, "_tool_manager", None)
        if tool_manager is not None and hasattr(tool_manager, "get_tool"):
            tool_obj = tool_manager.get_tool(tool_name)
            if tool_obj is None:
                raise ValueError(f"Tool '{tool_name}' not found")
            fn = getattr(tool_obj, "fn", None)
            if fn is not None:
                if inspect.iscoroutinefunction(fn):
                    return await fn(**arguments)
                return await asyncio.to_thread(fn, **arguments)
        return await mcp.call_tool(tool_name, arguments)

    async def handle_tasks_create(req: TasksCreateParams) -> _DictResult:
        meta = req.meta.model_dump() if getattr(req, "meta", None) else {}
        intent = (meta.get("telemetry") or {}).get("intent") if isinstance(meta, dict) else None
        metadata: Dict[str, Any] = {}
        if intent:
            metadata["intent"] = intent

        record = store.create_task(
            req.tool,
            lambda: _execute_tool(req.tool, dict(req.arguments or {})),
            metadata=metadata,
        )
        return _make_result(record.to_dict())

    async def handle_tasks_get(req: TasksGetParams) -> _DictResult:
        record = store.get_task(req.taskId)
        if not record:
            raise ValueError(f"Task '{req.taskId}' not found")
        return _make_result(record.to_dict())

    async def handle_tasks_cancel(req: TasksCancelParams) -> _DictResult:
        record = store.cancel_task(req.taskId)
        if not record:
            raise ValueError(f"Task '{req.taskId}' not found")
        return _make_result(record.to_dict())

    async def handle_tasks_update(req: TasksUpdateParams) -> _DictResult:
        if req.action == "cancel":
            record = store.cancel_task(req.taskId)
            if not record:
                raise ValueError(f"Task '{req.taskId}' not found")
            return _make_result(record.to_dict())

        record = store.get_task(req.taskId)
        if not record:
            raise ValueError(f"Task '{req.taskId}' not found")
        if req.input is not None:
            record.metadata["last_input"] = req.input
        if req.action == "input_required":
            record.status = "input_required"
        elif req.action == "working":
            record.status = "working"
        record.updated_at = time.monotonic()
        return _make_result(record.to_dict())

    lowlevel.add_request_handler("tasks/create", TasksCreateParams, handle_tasks_create)
    lowlevel.add_request_handler("tasks/get", TasksGetParams, handle_tasks_get)
    lowlevel.add_request_handler("tasks/cancel", TasksCancelParams, handle_tasks_cancel)
    lowlevel.add_request_handler("tasks/update", TasksUpdateParams, handle_tasks_update)
    return store
