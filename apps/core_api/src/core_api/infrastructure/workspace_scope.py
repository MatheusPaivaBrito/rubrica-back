from collections.abc import AsyncIterator
from contextvars import ContextVar
from uuid import UUID


dashboard_workspace: ContextVar[UUID | None] = ContextVar("dashboard_workspace", default=None)


async def bind_dashboard_workspace(workspace_id: UUID | None = None) -> AsyncIterator[None]:
    token = dashboard_workspace.set(workspace_id)
    try:
        yield
    finally:
        dashboard_workspace.reset(token)
