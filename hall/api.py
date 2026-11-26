"""FastAPI 接口层：把 HTTP 请求翻译成 HallService 调用。

两组接口：

- ``/api/admin/...``：展控（工作人员）接口。演示环境只绑定 127.0.0.1。
- ``/api/agent/...``：屏幕代理接口，使用 ``Authorization: Bearer <token>``。
"""
# 注意：本模块不能启用 ``from __future__ import annotations``。
# FastAPI 需要在此模块的全局命名空间里解析依赖注解；一旦延迟求值，
# 闭包里的 ``get_service`` 无法解析，Depends 会退化成普通查询参数。
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

from .errors import HallError
from .service import HallService


# ---------------------------------------------------------------------------
# 请求模型
# ---------------------------------------------------------------------------


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AgentRegister(StrictModel):
    agent_id: str
    label: str


class ScreenRegister(StrictModel):
    screen_id: str
    label: str
    agent_id: str


class Rebind(StrictModel):
    agent_id: str


class SelectionIn(StrictModel):
    screen_id: str
    asset_id: str


class ShowCreate(StrictModel):
    title: str
    selections: list[SelectionIn] | None = None


class SelectionUpdate(StrictModel):
    asset_id: str


class CutoverIn(StrictModel):
    show_id: str
    actor: str = "operator"


class PrepAckIn(StrictModel):
    show_id: str
    screen_id: str
    asset_id: str
    binding_gen: int = Field(ge=1)
    selection_version: int = Field(ge=1)


class AppliedAckIn(StrictModel):
    screen_id: str
    asset_id: str
    config_version: int = Field(ge=1)
    binding_gen: int = Field(ge=1)


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(db_path: str) -> FastAPI:
    service = HallService(db_path)
    app = FastAPI(
        title="展馆多屏控台",
        version="1.0.0",
        description="预载草稿与正式切场分离；已发布配置与已证实现场状态分离。",
    )
    app.state.service = service

    def get_service() -> HallService:
        return app.state.service

    def bearer_token(
        authorization: Annotated[str | None, Header()] = None,
    ) -> str:
        if not authorization:
            raise HallError("缺少 Authorization 头")
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HallError("Authorization 需为 Bearer <token>")
        return token.strip()

    def current_agent(
        token: Annotated[str, Depends(bearer_token)],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> str:
        return svc.authenticate(token)

    # -- 错误处理 --------------------------------------------------------

    @app.exception_handler(HallError)
    async def hall_error_handler(_: Request, exc: HallError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status,
            content={"error": {"code": exc.code, "message": exc.message, **exc.extra}},
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(
        _: Request, exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "validation_error",
                    "message": "请求体格式不正确",
                    "details": _jsonable(exc.errors()),
                }
            },
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": "http_error", "message": str(exc.detail)}},
        )

    # -- 展控：代理 ------------------------------------------------------

    @app.post("/api/admin/agents", status_code=201)
    def register_agent(
        body: AgentRegister,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.register_agent(body.model_dump())

    @app.get("/api/admin/agents")
    def list_agents(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"agents": svc.list_agents()}

    # -- 展控：屏位 ------------------------------------------------------

    @app.get("/api/admin/screens")
    def list_screens(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"screens": svc.list_screens()}

    @app.post("/api/admin/screens", status_code=201)
    def register_screen(
        body: ScreenRegister,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.register_screen(body.model_dump())

    @app.post("/api/admin/screens/{screen_id}/rebind")
    def rebind_screen(
        screen_id: str,
        body: Rebind,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.rebind_screen(screen_id, body.model_dump())

    # -- 展控：幕 --------------------------------------------------------

    @app.get("/api/admin/shows")
    def list_shows(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"shows": svc.list_shows()}

    @app.post("/api/admin/shows", status_code=201)
    def create_show(
        body: ShowCreate,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.create_draft(
            {
                "title": body.title,
                "selections": None
                if body.selections is None
                else [s.model_dump() for s in body.selections],
            }
        )

    @app.get("/api/admin/shows/current")
    def current_draft(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        board = svc.current_draft_board()
        return {"draft": board}

    @app.get("/api/admin/shows/{show_id}")
    def show_detail(
        show_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.draft_board(show_id)

    @app.patch("/api/admin/shows/{show_id}/screens/{screen_id}")
    def update_selection(
        show_id: str,
        screen_id: str,
        body: SelectionUpdate,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.update_selection(show_id, screen_id, body.model_dump())

    @app.post("/api/admin/shows/{show_id}/cancel")
    def cancel_show(
        show_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.cancel_draft(show_id)

    # -- 展控：切场与总览 ------------------------------------------------

    @app.post("/api/admin/cutovers", status_code=201)
    def cutover(
        body: CutoverIn,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.cutover(body.model_dump())

    @app.get("/api/admin/cutovers/latest")
    def latest_cutover(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"cutover": svc.latest_cutover()}

    @app.get("/api/admin/cutovers/{cutover_id}")
    def get_cutover(
        cutover_id: int,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_cutover(cutover_id)

    @app.get("/api/admin/state")
    def state(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.operator_view()

    @app.get("/api/admin/stale-acks")
    def stale_acks(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"stale_acks": svc.list_stale_acks()}

    # -- 代理 ------------------------------------------------------------

    @app.get("/api/agent/mission")
    def mission(
        agent_id: Annotated[str, Depends(current_agent)],
        svc: Annotated[HallService, Depends(get_service)],
        show_id: str | None = None,
    ) -> dict[str, Any]:
        return svc.agent_mission(agent_id, show_id=show_id)

    @app.get("/api/agent/display")
    def display(
        agent_id: Annotated[str, Depends(current_agent)],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        """重连入口：只有最新已发布配置，没有草稿。"""
        return svc.agent_mission(agent_id)

    @app.post("/api/agent/prep-acks")
    def prep_ack(
        body: PrepAckIn,
        agent_id: Annotated[str, Depends(current_agent)],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.record_prep(agent_id, body.model_dump())

    @app.post("/api/agent/applied-acks")
    def applied_ack(
        body: AppliedAckIn,
        agent_id: Annotated[str, Depends(current_agent)],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.record_applied(agent_id, body.model_dump())

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app


def _jsonable(value: Any) -> Any:
    """RequestValidationError 里可能含不可 JSON 序列化的对象。"""
    if isinstance(value, list):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return repr(value)


def create_app_from_env() -> FastAPI:
    import os

    return create_app(os.environ.get("HALL_DB", "hall.db"))
