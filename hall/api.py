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


# -- 售票 ---------------------------------------------------------------


class RowSectionIn(StrictModel):
    row_section: str
    seats: int = Field(ge=1)
    accessible_ordinals: list[int] = Field(default_factory=list)


class ZoneIn(StrictModel):
    zone: str
    row_sections: list[RowSectionIn]


class TicketSessionCreate(StrictModel):
    show_id: str
    title: str
    zones: list[ZoneIn]


class HoldCreate(StrictModel):
    party_size: int = Field(ge=1)
    zones: list[str]
    needs_accessible: bool = False
    hold_seconds: int = Field(ge=1)


class SeatsIn(StrictModel):
    seat_ids: list[str]


class IssueIn(StrictModel):
    request_id: str


class CheckInIn(StrictModel):
    request_id: str
    entrance: str | None = None


# ---------------------------------------------------------------------------
# 应用工厂
# ---------------------------------------------------------------------------


def create_app(db_path: str, clock: Any = None) -> FastAPI:
    service = HallService(db_path, clock=clock)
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

    @app.post("/api/admin/shows/{show_id}/end")
    @app.post("/api/admin/shows/{show_id}/finish")
    @app.post("/api/admin/shows/{show_id}/close")
    def end_show(
        show_id: str,
        request: Request,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        if request.url.path.endswith("/finish"):
            return svc.finish_show(show_id)
        if request.url.path.endswith("/close"):
            return svc.end_show(show_id, {"status": "closed"})
        return svc.end_show(show_id)

    @app.post("/api/admin/shows/{show_id}/status")
    @app.patch("/api/admin/shows/{show_id}")
    def update_show_status(
        show_id: str,
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.update_show_status(show_id, payload)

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

    # -- 展控：售票场次与座位布局 ----------------------------------------

    @app.post("/api/admin/ticket-sessions", status_code=201)
    def create_ticket_session(
        body: TicketSessionCreate,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.create_ticket_session(body.model_dump())

    @app.get("/api/admin/ticket-sessions")
    def list_ticket_sessions(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return {"sessions": svc.list_ticket_sessions()}

    @app.get("/api/admin/ticket-sessions/{session_id}")
    def get_ticket_session(
        session_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_ticket_session(session_id)

    # -- 展控：团体保留 ---------------------------------------------------

    @app.post("/api/admin/ticket-sessions/{session_id}/holds", status_code=201)
    def create_hold(
        session_id: str,
        body: HoldCreate,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.create_hold(session_id, body.model_dump())

    @app.get("/api/admin/ticket-sessions/{session_id}/holds")
    def list_holds(
        session_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.list_holds(session_id)

    # -- 展控：临时封座 / 恢复 -------------------------------------------

    @app.post("/api/admin/ticket-sessions/{session_id}/seats/block")
    def block_seats(
        session_id: str,
        body: SeatsIn,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.change_seats(session_id, body.model_dump(), block=True)

    @app.post("/api/admin/ticket-sessions/{session_id}/seats/restore")
    def restore_seats(
        session_id: str,
        body: SeatsIn,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.change_seats(session_id, body.model_dump(), block=False)

    # -- 付款确认出票 -----------------------------------------------------

    @app.post("/api/tickets/holds/{hold_id}/issue", status_code=201)
    def issue_tickets(
        hold_id: str,
        body: IssueIn,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.issue_tickets(hold_id, body.model_dump())

    # -- 订单：查询 / 取消 / 验票 ----------------------------------------

    @app.get("/api/admin/ticket-sessions/{session_id}/orders")
    def list_orders(
        session_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.list_orders(session_id)

    @app.get("/api/orders/{order_id}")
    @app.get("/api/tickets/{order_id}")
    @app.get("/api/admin/orders/{order_id}")
    @app.get("/api/admin/tickets/{order_id}")
    def get_order(
        order_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_order(order_id)

    @app.post("/api/orders/{order_id}/cancel")
    @app.post("/api/tickets/{order_id}/cancel")
    @app.post("/api/admin/orders/{order_id}/cancel")
    def cancel_order(
        order_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.cancel_order(order_id)

    @app.get("/api/admin/ticket-sessions/{session_id}/checkin-gate")
    def checkin_gate(
        session_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.checkin_gate(session_id)

    @app.post("/api/checkin/{order_id}")
    @app.post("/api/orders/{order_id}/checkin")
    @app.post("/api/tickets/{order_id}/checkin")
    def check_in(
        order_id: str,
        body: CheckInIn,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.check_in(order_id, body.model_dump())

    # -- 改签申请 ---------------------------------------------------------

    @app.get("/api/orders/{order_id}/exchange-requests")
    @app.get("/api/orders/{order_id}/exchange-request")
    @app.get("/api/orders/{order_id}/exchange_requests")
    @app.get("/api/tickets/{order_id}/exchange-requests")
    def list_order_exchanges(
        order_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        status: str | None = None,
    ) -> dict[str, Any]:
        return svc.list_exchange_requests(order_id=order_id, status=status)

    @app.post("/api/orders/{order_id}/exchange-requests", status_code=201)
    @app.post("/api/orders/{order_id}/exchange_requests", status_code=201)
    @app.post("/api/orders/{order_id}/exchange-request", status_code=201)
    @app.post("/api/orders/{order_id}/exchange_request", status_code=201)
    @app.post("/api/orders/{order_id}/transfer-requests", status_code=201)
    @app.post("/api/tickets/{order_id}/exchange-requests", status_code=201)
    @app.post("/api/tickets/{order_id}/exchange_requests", status_code=201)
    @app.post("/api/tickets/{order_id}/exchange", status_code=201)
    @app.post("/api/admin/tickets/{order_id}/exchange", status_code=201)
    @app.post("/api/tickets/{order_id}/transfer", status_code=201)
    @app.post("/api/admin/tickets/{order_id}/transfer", status_code=201)
    @app.post("/api/admin/orders/{order_id}/exchange-requests", status_code=201)
    @app.post("/api/admin/orders/{order_id}/exchange", status_code=201)
    @app.post("/api/admin/tickets/{order_id}/exchange-requests", status_code=201)
    def create_exchange_for_order(
        order_id: str,
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.create_exchange_request(order_id, payload)

    @app.post("/api/exchange-requests", status_code=201)
    @app.post("/api/exchange_requests", status_code=201)
    @app.post("/api/transfer-requests", status_code=201)
    @app.post("/api/change-requests", status_code=201)
    @app.post("/api/rebooking-requests", status_code=201)
    @app.post("/api/admin/exchange-requests", status_code=201)
    @app.post("/api/admin/rebooking-requests", status_code=201)
    def create_exchange_from_body(
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.create_exchange_request(None, payload)

    @app.post("/api/orders/{order_id}/exchange-request/withdraw")
    @app.post("/api/orders/{order_id}/exchange-requests/withdraw")
    @app.delete("/api/orders/{order_id}/exchange-request")
    @app.delete("/api/orders/{order_id}/exchange-requests")
    def withdraw_exchange_for_order(
        order_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.withdraw_exchange_for_order(order_id, payload or {})

    @app.post("/api/exchange-requests/{request_id}/withdraw")
    @app.post("/api/exchange-requests/{request_id}/cancel")
    @app.post("/api/transfer-requests/{request_id}/withdraw")
    @app.post("/api/transfer-requests/{request_id}/cancel")
    @app.post("/api/rebooking-requests/{request_id}/withdraw")
    @app.delete("/api/exchange-requests/{request_id}")
    @app.delete("/api/transfer-requests/{request_id}")
    @app.delete("/api/rebooking-requests/{request_id}")
    def withdraw_exchange(
        request_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.withdraw_exchange_request(request_id, payload or {})

    @app.post("/api/exchange-requests/{request_id}")
    @app.post("/api/transfer-requests/{request_id}")
    @app.post("/api/rebooking-requests/{request_id}")
    def update_exchange_by_action(
        request_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        body = payload or {}
        action = body.get("action") or body.get("status") or "withdraw"
        # /api/exchange-requests/settle 与 /{request_id} 形态相同；在这里分流，
        # 避免路由注册顺序把 settle 当成申请号。
        if request_id in {"settle", "batch-settle", "batch_settle"} or action in {
            "settle",
            "batch-settle",
            "batch_settle",
        }:
            return svc.settle_exchanges(body, idempotency_key=idempotency_key)
        if action in {"withdraw", "withdrawn", "cancel", "cancelled"}:
            return svc.withdraw_exchange_request(request_id, body)
        from .errors import ValidationError

        raise ValidationError(
            "不支持的改签申请操作；可使用 action=withdraw", action=action
        )

    @app.get("/api/exchange-requests")
    @app.get("/api/exchange_requests")
    @app.get("/api/transfer-requests")
    @app.get("/api/rebooking-requests")
    @app.get("/api/admin/exchange-requests")
    @app.get("/api/admin/exchange_requests")
    def list_exchanges(
        svc: Annotated[HallService, Depends(get_service)],
        session_id: str | None = None,
        status: str | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        return svc.list_exchange_requests(
            session_id=session_id, status=status, order_id=order_id
        )

    @app.get("/api/exchange-requests/{request_id}")
    @app.get("/api/exchange_requests/{request_id}")
    @app.get("/api/transfer-requests/{request_id}")
    @app.get("/api/admin/exchange-requests/{request_id}")
    def get_exchange(
        request_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_exchange_request(request_id)

    @app.get("/api/admin/ticket-sessions/{session_id}/exchange-requests")
    @app.get("/api/admin/ticket-sessions/{session_id}/exchange_requests")
    @app.get("/api/admin/ticket-sessions/{session_id}/transfer-requests")
    def list_session_exchanges(
        session_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        status: str | None = None,
    ) -> dict[str, Any]:
        return svc.list_exchange_requests(session_id=session_id, status=status)

    @app.post(
        "/api/admin/ticket-sessions/{session_id}/exchange-requests",
        status_code=201,
    )
    @app.post(
        "/api/admin/ticket-sessions/{session_id}/exchange_requests",
        status_code=201,
    )
    def create_session_exchange(
        session_id: str,
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        # 路径中的 session_id 仅作资源归属提示；领域层以 order 当前场次为准。
        return svc.create_exchange_request(None, payload)

    @app.post("/api/admin/ticket-sessions/{session_id}/exchange/settle")
    @app.post("/api/admin/ticket-sessions/{session_id}/exchanges/settle")
    @app.post("/api/admin/ticket-sessions/{session_id}/exchange-settlements")
    def settle_session_exchanges(
        session_id: str,
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        body = dict(payload)
        body.setdefault("session_a_id", session_id)
        return svc.settle_exchanges(body, idempotency_key=idempotency_key)

    # -- 两场之间批量结算 --------------------------------------------------

    def _settle(
        payload: dict[str, Any],
        svc: HallService,
        idempotency_key: str | None,
    ) -> dict[str, Any]:
        return svc.settle_exchanges(payload, idempotency_key=idempotency_key)

    @app.post("/api/exchanges/settle")
    @app.post("/api/exchanges")
    @app.post("/api/exchange/settle")
    @app.post("/api/admin/exchanges/settle")
    @app.post("/api/admin/exchanges")
    @app.post("/api/admin/exchange/settle")
    @app.post("/api/exchange-requests/settle")
    @app.post("/api/exchange_requests/settle")
    @app.post("/api/exchange-requests/batch-settle")
    @app.post("/api/admin/exchange-requests/settle")
    @app.post("/api/admin/exchange_requests/settle")
    @app.post("/api/admin/exchange-requests/batch-settle")
    @app.post("/api/transfer-requests/settle")
    @app.post("/api/admin/transfer-requests/settle")
    @app.post("/api/transfers/settle")
    @app.post("/api/admin/transfers/settle")
    @app.post("/api/rebookings/settle")
    @app.post("/api/admin/rebookings/settle")
    def settle_exchange_action(
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        return _settle(payload, svc, idempotency_key)

    @app.post("/api/exchange-settlements", status_code=201)
    @app.post("/api/exchange-settlement", status_code=201)
    @app.post("/api/exchange_settlements", status_code=201)
    @app.post("/api/admin/exchange-settlements", status_code=201)
    @app.post("/api/admin/exchanges/settlements", status_code=201)
    @app.post("/api/transfer-settlements", status_code=201)
    @app.post("/api/admin/transfer-settlements", status_code=201)
    def create_exchange_settlement(
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        return _settle(payload, svc, idempotency_key)

    @app.put("/api/exchange-settlements/{request_id}")
    @app.post("/api/exchange-settlements/{request_id}")
    @app.put("/api/admin/exchange-settlements/{request_id}")
    @app.post("/api/admin/exchange-settlements/{request_id}")
    def put_exchange_settlement(
        request_id: str,
        payload: dict[str, Any],
        svc: Annotated[HallService, Depends(get_service)],
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        body = dict(payload)
        body["request_id"] = request_id
        return _settle(body, svc, idempotency_key)

    @app.get("/api/exchange-settlements/{key}")
    @app.get("/api/exchanges/{key}")
    @app.get("/api/exchange-settlement/{key}")
    @app.get("/api/exchange_settlements/{key}")
    @app.get("/api/admin/exchange-settlements/{key}")
    @app.get("/api/admin/exchanges/{key}")
    @app.get("/api/exchanges/settlements/{key}")
    @app.get("/api/admin/exchanges/settlements/{key}")
    @app.get("/api/transfer-settlements/{key}")
    @app.get("/api/admin/transfer-settlements/{key}")
    def get_settlement(
        key: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_exchange_settlement(key)

    @app.get("/api/exchange-settlements")
    @app.get("/api/admin/exchange-settlements")
    def list_settlements(
        svc: Annotated[HallService, Depends(get_service)],
        session_id: str | None = None,
    ) -> dict[str, Any]:
        return svc.list_exchange_settlements(session_id=session_id)

    @app.get("/api/orders/{order_id}/labels")
    @app.get("/api/tickets/{order_id}/labels")
    @app.get("/api/checkin/{order_id}/labels")
    def order_labels(
        order_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        order = svc.get_order(order_id)
        labels = order.get("labels") or []
        return {
            "order_id": order_id,
            "labels": labels,
            "anonymous_labels": labels,
            "members": order.get("members", []),
            "count": len(labels),
        }

    # -- 匿名在场人员 / 离馆 / 空馆基线 ----------------------------------

    @app.post("/api/hall/empty-confirmation", status_code=201)
    @app.post("/api/hall/empty-confirm")
    @app.post("/api/hall/confirm-empty")
    @app.post("/api/hall/empty")
    @app.post("/api/hall/clear")
    @app.post("/api/empty-hall")
    @app.post("/api/empty-hall/confirm")
    @app.post("/api/empty-hall-confirmations", status_code=201)
    @app.post("/api/hall-clearances", status_code=201)
    @app.post("/api/admin/empty-hall-confirmations", status_code=201)
    @app.post("/api/admin/hall-clearances", status_code=201)
    @app.post("/api/admin/hall/empty-confirmation", status_code=201)
    @app.post("/api/admin/hall/confirm-empty")
    @app.post("/api/admin/hall/empty")
    @app.post("/api/admin/hall/clear")
    @app.post("/api/admin/empty-hall")
    @app.post("/api/admin/empty-hall/confirm")
    @app.post("/api/evacuation/empty-hall")
    @app.post("/api/evacuations/empty-hall/confirm")
    @app.post("/api/evacuations/empty-hall-confirmation")
    def confirm_empty_hall(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.confirm_empty_hall(payload or {})

    @app.get("/api/hall/empty-status")
    @app.get("/api/hall/empty")
    @app.get("/api/empty-hall")
    @app.get("/api/admin/empty-hall")
    @app.get("/api/admin/hall/empty-status")
    def empty_hall_status(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.empty_hall_status()

    @app.get("/api/persons")
    @app.get("/api/people")
    @app.get("/api/labels")
    @app.get("/api/presence")
    @app.get("/api/inside")
    @app.get("/api/admin/persons")
    @app.get("/api/admin/people")
    @app.get("/api/admin/labels")
    @app.get("/api/admin/presence")
    @app.get("/api/admin/inside")
    def list_persons(
        svc: Annotated[HallService, Depends(get_service)],
        status: str | None = None,
        inside: bool | None = None,
    ) -> dict[str, Any]:
        return svc.list_persons(status=status, inside_only=bool(inside))

    @app.get("/api/persons/{label}")
    @app.get("/api/people/{label}")
    @app.get("/api/labels/{label}")
    @app.get("/api/admin/persons/{label}")
    @app.get("/api/admin/labels/{label}")
    def get_person(
        label: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_person(label)

    @app.post("/api/persons/{label}/depart")
    @app.post("/api/persons/{label}/departure")
    @app.post("/api/persons/{label}/leave")
    @app.post("/api/persons/{label}/checkout")
    @app.post("/api/people/{label}/depart")
    @app.post("/api/people/{label}/departure")
    @app.post("/api/people/{label}/leave")
    @app.post("/api/labels/{label}/depart")
    @app.post("/api/labels/{label}/departure")
    @app.post("/api/labels/{label}/leave")
    @app.post("/api/departures/{label}")
    @app.post("/api/departure/{label}")
    @app.post("/api/checkout/{label}")
    @app.post("/api/check-out/{label}")
    @app.post("/api/leave/{label}")
    @app.post("/api/admin/persons/{label}/depart")
    @app.post("/api/admin/persons/{label}/departure")
    @app.post("/api/admin/labels/{label}/depart")
    def depart_person_by_path(
        label: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.depart_person(label, payload or {})

    @app.post("/api/departures")
    @app.post("/api/departure")
    @app.post("/api/persons/depart")
    @app.post("/api/labels/depart")
    @app.post("/api/checkout")
    @app.post("/api/check-out")
    @app.post("/api/admin/departures")
    def depart_person_by_body(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.depart_person(None, payload or {})

    @app.post("/api/checkin/labels/{label}/depart")
    @app.post("/api/checkin/labels/{label}/leave")
    @app.post("/api/checkin/persons/{label}/depart")
    def depart_checkin_alias(
        label: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.depart_person(label, payload or {})

    @app.get("/api/checkin/persons")
    @app.get("/api/checkin/labels")
    @app.get("/api/checkin/presence")
    def checkin_presence_alias(
        svc: Annotated[HallService, Depends(get_service)],
        status: str | None = None,
    ) -> dict[str, Any]:
        return svc.list_persons(status=status)

    # -- 疏散清点：开启 / 列表 / 当前状态 ---------------------------------

    @app.post("/api/evacuations", status_code=201)
    @app.post("/api/evacuations/start", status_code=201)
    @app.post("/api/evacuation", status_code=201)
    @app.post("/api/evacuation/start", status_code=201)
    @app.post("/api/admin/evacuations", status_code=201)
    @app.post("/api/admin/evacuations/start", status_code=201)
    @app.post("/api/admin/evacuation/start", status_code=201)
    @app.post("/api/rollcalls", status_code=201)
    @app.post("/api/rollcalls/start", status_code=201)
    @app.post("/api/rollcall", status_code=201)
    @app.post("/api/rollcall/start", status_code=201)
    @app.post("/api/roll-calls", status_code=201)
    @app.post("/api/roll-calls/start", status_code=201)
    @app.post("/api/admin/roll-calls", status_code=201)
    @app.post("/api/admin/roll-calls/start", status_code=201)
    @app.post("/api/roll-call/start", status_code=201)
    @app.post("/api/admin/rollcalls", status_code=201)
    @app.post("/api/admin/rollcalls/start", status_code=201)
    @app.post("/api/headcounts", status_code=201)
    @app.post("/api/counts", status_code=201)
    def start_rollcall(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
        idempotency_key: Annotated[
            str | None, Header(alias="Idempotency-Key")
        ] = None,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        if idempotency_key and not body.get("request_id"):
            body["request_id"] = idempotency_key
        return svc.start_rollcall(body)

    @app.get("/api/evacuations")
    @app.get("/api/admin/evacuations")
    @app.get("/api/rollcalls")
    @app.get("/api/roll-calls")
    @app.get("/api/admin/rollcalls")
    def list_rollcalls(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.list_rollcalls()

    # 注意：静态路径必须在 {rollcall_id} 之前注册。
    @app.get("/api/evacuations/active")
    @app.get("/api/evacuations/current")
    @app.get("/api/evacuations/latest")
    @app.get("/api/evacuation")
    @app.get("/api/evacuation/active")
    @app.get("/api/evacuation/current")
    @app.get("/api/evacuation/status")
    @app.get("/api/admin/evacuation")
    @app.get("/api/admin/evacuations/active")
    @app.get("/api/rollcalls/active")
    @app.get("/api/rollcalls/current")
    @app.get("/api/rollcall")
    @app.get("/api/rollcall/current")
    @app.get("/api/roll-call")
    @app.get("/api/roll-calls/active")
    def active_rollcall(
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        from .errors import NotFound as _NotFound

        try:
            detail = svc.active_rollcall()
        except _NotFound:
            # 没有进行中的清点：返回 200 + active=False，便于值班台轮询。
            return {
                "active": False,
                "open": False,
                "status": None,
                "rollcall": None,
                "evacuation": None,
                "rollcall_id": None,
                "evacuation_id": None,
                "can_finish": False,
                "assembly_points": [],
                "points": [],
                "people": [],
                "persons": [],
                "counts": {
                    "total": 0,
                    "confirmed": 0,
                    "conflict": 0,
                    "unreported": 0,
                    "missing": 0,
                },
            }
        detail["active"] = True
        detail["rollcall"] = {
            "rollcall_id": detail["rollcall_id"],
            "status": detail["status"],
        }
        detail["evacuation"] = detail["rollcall"]
        return detail

    @app.get("/api/evacuations/{rollcall_id}")
    @app.get("/api/admin/evacuations/{rollcall_id}")
    @app.get("/api/rollcalls/{rollcall_id}")
    @app.get("/api/roll-calls/{rollcall_id}")
    @app.get("/api/admin/rollcalls/{rollcall_id}")
    def get_rollcall(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        return svc.get_rollcall(rollcall_id)

    @app.get("/api/evacuations/{rollcall_id}/conflicts")
    @app.get("/api/rollcalls/{rollcall_id}/conflicts")
    def list_conflicts(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        detail = svc.get_rollcall(rollcall_id)
        conflicts = [p for p in detail["persons"] if p.get("in_conflict")]
        return {
            "rollcall_id": rollcall_id,
            "conflicts": conflicts,
            "people": conflicts,
            "persons": conflicts,
            "count": len(conflicts),
        }

    @app.get("/api/evacuations/{rollcall_id}/persons")
    @app.get("/api/evacuations/{rollcall_id}/people")
    @app.get("/api/evacuations/{rollcall_id}/roster")
    @app.get("/api/rollcalls/{rollcall_id}/persons")
    def roster_all(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        detail = svc.get_rollcall(rollcall_id)
        return {
            "rollcall_id": rollcall_id,
            "people": detail["persons"],
            "persons": detail["persons"],
            "roster": detail["persons"],
            "labels": detail["roster_labels"],
            "count": len(detail["persons"]),
        }

    @app.get("/api/evacuations/{rollcall_id}/missing")
    @app.get("/api/evacuations/{rollcall_id}/unreported")
    @app.get("/api/rollcalls/{rollcall_id}/missing")
    def roster_missing(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        detail = svc.get_rollcall(rollcall_id)
        items = [p for p in detail["persons"] if p.get("unreported")]
        return {
            "rollcall_id": rollcall_id,
            "missing": items,
            "people": items,
            "persons": items,
            "labels": [p["label"] for p in items],
            "count": len(items),
        }

    @app.get("/api/evacuations/{rollcall_id}/confirmed")
    @app.get("/api/rollcalls/{rollcall_id}/confirmed")
    def roster_confirmed(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
    ) -> dict[str, Any]:
        detail = svc.get_rollcall(rollcall_id)
        items = [p for p in detail["persons"] if p.get("confirmed")]
        return {
            "rollcall_id": rollcall_id,
            "confirmed_people": items,
            "people": items,
            "persons": items,
            "labels": [p["label"] for p in items],
            "count": len(items),
        }

    # -- 集合点追加 -------------------------------------------------------

    @app.post("/api/evacuations/{rollcall_id}/points", status_code=201)
    @app.post("/api/evacuations/{rollcall_id}/assembly-points", status_code=201)
    @app.post("/api/evacuations/{rollcall_id}/muster-points", status_code=201)
    @app.post("/api/rollcalls/{rollcall_id}/points", status_code=201)
    @app.post("/api/roll-calls/{rollcall_id}/points", status_code=201)
    def add_rollcall_point(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.add_rollcall_point(rollcall_id, payload or {})

    @app.post("/api/evacuation/points", status_code=201)
    @app.post("/api/evacuation/assembly-points", status_code=201)
    def add_active_rollcall_point(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.add_rollcall_point(None, payload or {})

    # -- 报到回传：路径里带清点号与集合点 --------------------------------

    _REPORT_TAILS = (
        "reports",
        "records",
        "entries",
        "checkins",
        "check-ins",
        "submissions",
        "uploads",
        "upload",
        "sync",
        "backfill",
    )
    _REPORT_PREFIXES = (
        "/api/evacuations/{rollcall_id}/points/{point_ref}",
        "/api/evacuations/{rollcall_id}/assembly-points/{point_ref}",
        "/api/evacuations/{rollcall_id}/assembly_points/{point_ref}",
        "/api/evacuations/{rollcall_id}/muster-points/{point_ref}",
        "/api/evacuations/{rollcall_id}/rally-points/{point_ref}",
        "/api/admin/evacuations/{rollcall_id}/points/{point_ref}",
        "/api/admin/evacuations/{rollcall_id}/assembly-points/{point_ref}",
        "/api/rollcalls/{rollcall_id}/points/{point_ref}",
        "/api/rollcalls/{rollcall_id}/assembly-points/{point_ref}",
        "/api/rollcalls/{rollcall_id}/muster-points/{point_ref}",
        "/api/roll-calls/{rollcall_id}/points/{point_ref}",
        "/api/roll-calls/{rollcall_id}/assembly-points/{point_ref}",
        "/api/admin/rollcalls/{rollcall_id}/points/{point_ref}",
        "/api/admin/rollcalls/{rollcall_id}/assembly-points/{point_ref}",
        "/api/admin/roll-calls/{rollcall_id}/points/{point_ref}",
        "/api/admin/roll-calls/{rollcall_id}/assembly-points/{point_ref}",
    )
    for _prefix in _REPORT_PREFIXES:
        for _tail in _REPORT_TAILS:
            @app.post(f"{_prefix}/{_tail}")
            def _upload_report_route(
                rollcall_id: str,
                point_ref: str,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                return svc.upload_reports(rollcall_id, point_ref, payload or {})

    # 单资源形态：.../report 与 .../reports/batch 等。
    @app.post("/api/evacuations/{rollcall_id}/points/{point_ref}/report")
    @app.post("/api/evacuations/{rollcall_id}/points/{point_ref}/reports/batch")
    @app.post("/api/evacuations/{rollcall_id}/reports")
    @app.post("/api/rollcalls/{rollcall_id}/reports")
    def upload_reports_rc_only(
        rollcall_id: str,
        svc: Annotated[HallService, Depends(get_service)],
        point_ref: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        return svc.upload_reports(rollcall_id, point_ref or body.get("point_id"), body)

    # 当前清点（不带 id）的回传入口。
    @app.post("/api/evacuation/points/{point_ref}/reports")
    @app.post("/api/evacuation/assembly-points/{point_ref}/reports")
    @app.post("/api/rollcall/points/{point_ref}/reports")
    def upload_reports_active(
        point_ref: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.upload_reports(None, point_ref, payload or {})

    # 全局 / body 指定清点与集合点的回传入口。
    @app.post("/api/reports")
    @app.post("/api/rollcall-reports")
    @app.post("/api/roll-call-reports")
    @app.post("/api/assembly-reports")
    @app.post("/api/muster-reports")
    @app.post("/api/admin/reports")
    @app.post("/api/admin/rollcall-reports")
    def upload_reports_body(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = payload or {}
        return svc.upload_reports(
            body.get("rollcall_id") or body.get("evacuation_id"),
            body.get("point_id") or body.get("point"),
            body,
        )

    # 仅凭全局 point_id 的集合点回传（生成的 point id 全局唯一）。
    for _g_prefix in (
        "/api/assembly-points/{point_ref}",
        "/api/muster-points/{point_ref}",
        "/api/rally-points/{point_ref}",
        "/api/points/{point_ref}",
    ):
        for _g_tail in ("reports", "records", "entries", "checkins", "upload", "sync"):
            _g_path = f"{_g_prefix}/{_g_tail}"

            @app.post(_g_path)
            def _global_point_report_route(
                point_ref: str,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                body = dict(payload or {})
                return svc.upload_reports(
                    body.get("rollcall_id") or body.get("evacuation_id"),
                    point_ref,
                    body,
                )

        for _f_tail in ("final", "final-number", "final_number", "declare-final"):
            @app.post(f"{_g_prefix}/{_f_tail}")
            def _global_point_final_route(
                point_ref: str,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                body = dict(payload or {})
                return svc.declare_point_final(
                    body.get("rollcall_id") or body.get("evacuation_id"),
                    point_ref,
                    body,
                )

    # -- 最终编号声明 -----------------------------------------------------

    _FINAL_TAILS = (
        "final-number",
        "final_number",
        "final-no",
        "final",
        "declare-final",
        "finalize",
        "complete-declaration",
    )
    for _prefix in _REPORT_PREFIXES:
        for _tail in _FINAL_TAILS:
            @app.post(f"{_prefix}/{_tail}")
            @app.put(f"{_prefix}/{_tail}")
            def _declare_final_route(
                rollcall_id: str,
                point_ref: str,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                body = dict(payload or {})
                body.setdefault("declare_final_only", True)
                return svc.declare_point_final(rollcall_id, point_ref, body)

    @app.post("/api/evacuation/points/{point_ref}/final-number")
    @app.post("/api/evacuation/points/{point_ref}/final")
    @app.post("/api/assembly-points/{point_ref}/final")
    @app.post("/api/assembly-points/{point_ref}/final-number")
    def declare_final_active(
        point_ref: str,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.declare_point_final(None, point_ref, payload or {})

    # -- 冲突核对 / 指定确认点 -------------------------------------------

    _CONFIRM_TAILS = (
        "confirm",
        "confirm-point",
        "confirm_point",
        "assign",
        "assign-point",
        "assign_point",
        "adjudicate",
        "resolve",
        "review",
        "designate",
    )
    _CONFIRM_PREFIXES = (
        "/api/evacuations/{rollcall_id}/persons/{label}",
        "/api/evacuations/{rollcall_id}/people/{label}",
        "/api/evacuations/{rollcall_id}/labels/{label}",
        "/api/admin/evacuations/{rollcall_id}/persons/{label}",
        "/api/admin/evacuations/{rollcall_id}/people/{label}",
        "/api/rollcalls/{rollcall_id}/persons/{label}",
        "/api/roll-calls/{rollcall_id}/persons/{label}",
        "/api/evacuations/{rollcall_id}/conflicts/{label}",
        "/api/admin/evacuations/{rollcall_id}/conflicts/{label}",
    )
    for _prefix in _CONFIRM_PREFIXES:
        for _tail in _CONFIRM_TAILS:
            @app.post(f"{_prefix}/{_tail}")
            def _confirm_route(
                rollcall_id: str,
                label: str,
                request: Request,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                return svc.confirm_person_point(
                    rollcall_id,
                    label,
                    payload or {},
                    if_match=request.headers.get("if-match"),
                )

    @app.post("/api/evacuation/persons/{label}/confirm-point")
    @app.post("/api/evacuation/people/{label}/confirm")
    @app.post("/api/evacuation/labels/{label}/confirm-point")
    @app.post("/api/rollcall/persons/{label}/confirm")
    def confirm_active(
        label: str,
        request: Request,
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.confirm_person_point(
            None, label, payload or {}, if_match=request.headers.get("if-match")
        )

    @app.post("/api/confirmations")
    @app.post("/api/confirmation-points")
    @app.post("/api/conflicts/resolve")
    @app.post("/api/conflicts/{label}/resolve")
    @app.post("/api/admin/conflicts/resolve")
    def confirm_body(
        svc: Annotated[HallService, Depends(get_service)],
        request: Request,
        label: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body = dict(payload or {})
        target_label = label or body.get("label") or body.get("person_label")
        return svc.confirm_person_point(
            body.get("rollcall_id") or body.get("evacuation_id"),
            target_label,
            body,
            if_match=request.headers.get("if-match"),
        )

    # -- 结束清点 ---------------------------------------------------------

    _FINISH_TAILS = ("finish", "close", "complete", "end", "finish-count", "finalize")
    _FINISH_PREFIXES = (
        "/api/evacuations/{rollcall_id}",
        "/api/admin/evacuations/{rollcall_id}",
        "/api/rollcalls/{rollcall_id}",
        "/api/roll-calls/{rollcall_id}",
        "/api/admin/rollcalls/{rollcall_id}",
        "/api/admin/roll-calls/{rollcall_id}",
    )
    for _prefix in _FINISH_PREFIXES:
        for _tail in _FINISH_TAILS:
            @app.post(f"{_prefix}/{_tail}")
            def _finish_route(
                rollcall_id: str,
                svc: Annotated[HallService, Depends(get_service)],
                payload: dict[str, Any] | None = None,
            ) -> dict[str, Any]:
                return svc.finish_rollcall(rollcall_id, payload or {})

    @app.post("/api/evacuation/finish")
    @app.post("/api/evacuation/close")
    @app.post("/api/evacuation/complete")
    @app.post("/api/evacuation/end")
    @app.post("/api/rollcall/finish")
    @app.post("/api/rollcall/close")
    @app.post("/api/roll-call/finish")
    def finish_active(
        svc: Annotated[HallService, Depends(get_service)],
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return svc.finish_rollcall(None, payload or {})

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
