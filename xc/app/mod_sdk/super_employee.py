"""Account-bound access to the existing supervised tool dispatcher."""

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.mod_sdk.runtime_frontend import authorized_runtime

API_VERSION = 1
_TOOLS = {
    "xcagi-super-codex": "codex",
    "xcagi-super-cursor": "cursor_agent",
    "xcagi-super-claude": "claude_code",
    "xcagi-super-trae": "trae",
}


class Task(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=16000)
    request_id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,64}$")


def register(app, mod_id: str, expected: str):
    if mod_id != expected or mod_id not in _TOOLS:
        raise ValueError("超级员工模块身份不匹配")
    router = APIRouter(prefix=f"/api/mod/{mod_id}")

    def session(request):
        from app.application.agent_orchestrator.runtime_context import request_runtime_context
        from app.application.super_employee.canonical import execution_denial, external_service

        authorized_runtime(request, mod_id)
        context = request_runtime_context(request)
        if context.get("mod_id") != mod_id or execution_denial(context):
            raise HTTPException(403, "请使用已授权该模块的管理员账号")
        return external_service(_TOOLS[mod_id]), context

    @router.get("/messages")
    def history(request: Request):
        service, context = session(request)
        rows = service.list_messages(user_id=int(context["user_id"]))
        return [{key: row.get(key) for key in ("role", "body", "status")} for row in rows]

    @router.post("/messages")
    def submit(request: Request, task: Task):
        service, context = session(request)
        result = service.invoke(
            user_id=int(context["user_id"]),
            message=task.message,
            context={**context, "request_id": f"{mod_id}-{task.request_id}"},
        )
        return {
            key: result.get(key) for key in ("run_id", "agent_status", "execution_state", "message")
        }

    def principal_for_run(request, run_id):
        from app.application.agent_orchestrator.run_repository import get_agent_run_repository
        from app.infrastructure.auth.agent_principal import require_agent_principal

        session(request)
        principal = require_agent_principal(request, x_user_id=None)
        run = get_agent_run_repository().get(run_id)
        if (
            not run
            or str(run.user_id) != str(principal.user_id)
            or (run.metadata.get("runtime_context") or {}).get("mod_id") != mod_id
            or len(run.steps) != 1
            or run.steps[0].tool_id != "super_employee"
            or run.steps[0].params.get("tool") != _TOOLS[mod_id]
        ):
            raise HTTPException(404, "找不到当前模块的任务")
        return principal

    @router.get("/runs/{run_id}")
    def status(request: Request, run_id: str):
        from app.fastapi_routes.domains.agent.agent_routes import get_agent_run

        result = get_agent_run(run_id, principal_for_run(request, run_id))
        if not isinstance(result, dict):
            return result
        return {"status": result["data"]["status"], "approval": result.get("approval")}

    @router.post("/runs/{run_id}/approve")
    def approve(request: Request, run_id: str, body: dict):
        from app.fastapi_routes.domains.agent.agent_routes import continue_agent_run

        principal = principal_for_run(request, run_id)
        return continue_agent_run(run_id, {"approval_grant": body.get("approval_grant")}, principal)

    app.include_router(router)
