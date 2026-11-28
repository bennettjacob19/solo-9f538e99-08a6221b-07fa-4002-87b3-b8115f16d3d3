"""FastAPI service exposing the SIP hunt-drill drill desk."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from .drill import BEHAVIORS, Drill, PhoneSpec
from .media import MediaBatch
from .media_planner import (
    MAX_CALLS,
    CallInput,
    MediaPlanInfeasible,
    PhoneInput,
    plan_media,
)
from .planner import (
    MAX_EXTENSIONS,
    MAX_SECONDS,
    MIN_EXTENSIONS,
    ExtensionRing,
    ScheduleInfeasible,
    make_plan,
)
from .sdp import MODE_MUX, MODE_SEPARATE, PORT_MODES

HOST = "127.0.0.1"

app = FastAPI(
    title="SIP Hunt Drill Desk",
    version="1.1.0",
    description=(
        "值班台打一次电话，让 2～6 台本地样例分机都有机会接听；并提供媒体连通"
        "验收：在端口限额内用真实 SIP 报文交换 SDP，协商收包地址后实发 RTP 测试"
        "包与 RTCP 接收报告。\n\n"
        "先排程/规划：无解或端口不够时返回 422，且**不发出任何 SIP/媒体包**。"
    ),
)


class ExtensionIn(BaseModel):
    extension: str = Field(
        min_length=1,
        max_length=32,
        description="分机号，例如 101。",
    )
    ring_seconds: int = Field(
        gt=0,
        le=MAX_SECONDS,
        description="该分机需要振铃的秒数。",
    )
    behavior: str = Field(
        default="no_answer",
        description=(
            "no_answer（不接）| answer（定时接听）| answer_on_cancel"
            "（收到 CANCEL 时恰好给 INVITE 回 200）。"
        ),
    )
    answer_after_seconds: int | None = Field(
        default=None,
        ge=0,
        le=MAX_SECONDS,
        description=(
            "behavior=answer 时使用：收到 INVITE 后第几秒接听，须小于振铃秒数。"
        ),
    )

    @field_validator("behavior")
    @classmethod
    def _known_behavior(cls, value: str) -> str:
        if value not in BEHAVIORS:
            raise ValueError(f"behavior must be one of {', '.join(BEHAVIORS)}")
        return value

    @model_validator(mode="after")
    def _behavior_options(self) -> "ExtensionIn":
        if self.behavior == "answer":
            if self.answer_after_seconds is None:
                raise ValueError(
                    "answer_after_seconds is required when behavior=answer"
                )
            if self.answer_after_seconds >= self.ring_seconds:
                raise ValueError(
                    "answer_after_seconds must be less than ring_seconds"
                )
        else:
            self.answer_after_seconds = None
        return self


class DrillRequest(BaseModel):
    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "extensions": [
                        {"extension": "101", "ring_seconds": 20,
                         "behavior": "answer", "answer_after_seconds": 8},
                        {"extension": "102", "ring_seconds": 15,
                         "behavior": "no_answer"},
                        {"extension": "103", "ring_seconds": 10,
                         "behavior": "answer_on_cancel"},
                    ],
                    "total_limit_seconds": 60,
                    "max_concurrent": 2,
                }
            ]
        }
    }
    extensions: list[ExtensionIn] = Field(
        min_length=MIN_EXTENSIONS,
        max_length=MAX_EXTENSIONS,
        description="2～6 台本地样例分机。",
    )
    total_limit_seconds: int = Field(
        gt=0,
        le=MAX_SECONDS,
        description="整个演练的总时限（秒）。",
    )
    max_concurrent: int = Field(
        ge=1,
        le=MAX_EXTENSIONS,
        description="最多同时振铃的分机台数。",
    )

    @model_validator(mode="after")
    def _unique(self) -> "DrillRequest":
        seen = [item.extension for item in self.extensions]
        if len(seen) != len(set(seen)):
            raise ValueError("extension numbers must be unique")
        return self

    def to_rings(self) -> list[ExtensionRing]:
        return [
            ExtensionRing(item.extension, item.ring_seconds)
            for item in self.extensions
        ]


class PlanResponse(BaseModel):
    feasible: bool
    reason: str | None = None
    plan: dict | None = None


class DrillCreated(BaseModel):
    drill_id: str
    status: str
    plan: dict
    connected_extension: str | None = None


class Drills:
    """In-memory registry of drills; one process, one desk."""

    def __init__(self) -> None:
        self._items: dict[str, Drill] = {}
        self._lock = asyncio.Lock()

    async def add(self, drill: Drill) -> None:
        async with self._lock:
            self._items[drill.drill_id] = drill

    def get(self, drill_id: str) -> Drill | None:
        return self._items.get(drill_id)

    def all(self) -> list[Drill]:
        return list(self._items.values())


drills = Drills()


# ---------------------------------------------------------------------------
# Media acceptance batch
# ---------------------------------------------------------------------------
MAX_SSRC = 0xFFFFFFFF


class MediaPhoneIn(BaseModel):
    extension: str = Field(min_length=1, max_length=32, description="话机分机号。")
    port_mode: str = Field(
        default=MODE_SEPARATE,
        description=(
            f"{MODE_SEPARATE}（只支持 RTP/RTCP 分口）或 {MODE_MUX}"
            "（也支持 RTP/RTCP 复用，a=rtcp-mux）。"
        ),
    )
    ssrc: int = Field(
        ge=0,
        le=MAX_SSRC,
        description="该话机在本批 RTP 流使用的 32 位 SSRC。",
    )

    @field_validator("port_mode")
    @classmethod
    def _known_mode(cls, value: str) -> str:
        if value not in PORT_MODES:
            raise ValueError(f"port_mode must be one of {', '.join(PORT_MODES)}")
        return value


class MediaCallIn(BaseModel):
    call_id: str = Field(min_length=1, max_length=64, description="通话编号，本批唯一。")
    caller: MediaPhoneIn = Field(description="主叫侧话机。")
    callee: MediaPhoneIn = Field(description="被叫侧话机。")


class MediaBatchRequest(BaseModel):
    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "calls": [
                        {
                            "call_id": "call-1",
                            "caller": {"extension": "A1", "port_mode": "mux",
                                       "ssrc": 111111},
                            "callee": {"extension": "B1", "port_mode": "mux",
                                       "ssrc": 222222},
                        },
                        {
                            "call_id": "call-2",
                            "caller": {"extension": "A2", "port_mode": "mux",
                                       "ssrc": 111111},
                            "callee": {"extension": "B2", "port_mode": "mux",
                                       "ssrc": 333333},
                        },
                    ],
                    "media_port_budget": 3,
                    "rtp_packets": 5,
                }
            ]
        }
    }
    calls: list[MediaCallIn] = Field(
        min_length=1,
        max_length=MAX_CALLS,
        description="本批 1～6 通本地话机通话。",
    )
    media_port_budget: int = Field(
        ge=1,
        le=65535,
        description="本批允许同时绑定的 UDP 媒体端口数（不含 SIP 信令端口）。",
    )
    rtp_packets: int = Field(
        default=5, ge=1, le=200,
        description="每个话机在媒体阶段实发的 RTP 测试包数量。",
    )

    @model_validator(mode="after")
    def _cross_checks(self) -> "MediaBatchRequest":
        ids = [call.call_id for call in self.calls]
        if len(ids) != len(set(ids)):
            raise ValueError("call_id values must be unique within a batch")
        extensions = [
            phone.extension
            for call in self.calls
            for phone in (call.caller, call.callee)
        ]
        if len(extensions) != len(set(extensions)):
            raise ValueError("extension numbers must be unique within a batch")
        for call in self.calls:
            if call.caller.ssrc == call.callee.ssrc:
                raise ValueError(
                    f"call {call.call_id}: caller and callee SSRC must differ"
                )
        return self

    def to_domain(self) -> list[CallInput]:
        return [
            CallInput(
                call_id=call.call_id,
                caller=PhoneInput(
                    extension=call.caller.extension,
                    port_mode=call.caller.port_mode,
                    ssrc=call.caller.ssrc,
                ),
                callee=PhoneInput(
                    extension=call.callee.extension,
                    port_mode=call.callee.port_mode,
                    ssrc=call.callee.ssrc,
                ),
            )
            for call in self.calls
        ]


class MediaBatches:
    def __init__(self) -> None:
        self._items: dict[str, MediaBatch] = {}
        self._lock = asyncio.Lock()

    async def add(self, batch: MediaBatch) -> None:
        async with self._lock:
            self._items[batch.batch_id] = batch

    def get(self, batch_id: str) -> MediaBatch | None:
        return self._items.get(batch_id)


media_batches = MediaBatches()


@app.post(
    "/api/media/plan",
    summary="只做端口合规规划：不绑定、不发 SIP、不发媒体",
)
async def plan_media_batch(request: MediaBatchRequest) -> dict:
    try:
        plan = plan_media(request.to_domain(), request.media_port_budget)
    except MediaPlanInfeasible as exc:
        return exc.as_dict()
    return plan.as_dict()


@app.post(
    "/api/media/batches",
    status_code=201,
    summary="媒体连通验收：规划+绑定+真实 SIP/SDP+实发 RTP/RTCP",
    response_description=(
        "各通协商地址、双向实收 RTP/RTCP 记录与本批端口占用峰值；"
        "规划或绑定失败时返回 422，且本批不发任何媒体包。"
    ),
)
async def run_media_batch(request: MediaBatchRequest) -> dict:
    try:
        # Plan first so an infeasible batch never even creates sockets.
        plan_media(request.to_domain(), request.media_port_budget)
    except MediaPlanInfeasible as exc:
        raise HTTPException(status_code=422, detail=exc.as_dict()) from exc
    batch = MediaBatch(
        batch_id=secrets.token_hex(8),
        calls=request.to_domain(),
        budget=request.media_port_budget,
        host=HOST,
        rtp_packets=request.rtp_packets,
    )
    await media_batches.add(batch)
    report = await batch.run()
    if not report["feasible"]:
        raise HTTPException(status_code=422, detail=report["failure"])
    return report


@app.get(
    "/api/media/batches/{batch_id}",
    summary="查询媒体验收批次的协商地址、实收记录与端口峰值",
)
async def get_media_batch(batch_id: str) -> dict:
    batch = media_batches.get(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="media batch not found")
    return batch.snapshot()


async def _start_drill(request: DrillRequest) -> Drill:
    try:
        plan = make_plan(
            request.to_rings(), request.total_limit_seconds, request.max_concurrent
        )
    except ScheduleInfeasible as exc:
        # The plan is rejected before a single SIP packet leaves this process.
        raise HTTPException(status_code=422, detail=exc.as_dict()) from exc
    drill = Drill(
        drill_id=secrets.token_hex(8),
        specs=[
            PhoneSpec(
                extension=item.extension,
                ring_seconds=item.ring_seconds,
                behavior=item.behavior,
                answer_after_seconds=item.answer_after_seconds,
            )
            for item in request.extensions
        ],
        plan=plan,
        host=HOST,
    )
    await drills.add(drill)
    await drill.start()
    return drill


@app.post(
    "/api/drills",
    response_model=DrillCreated,
    status_code=201,
    summary="排程并开始真实拨号",
    response_description="已启动的演练与排程方案",
)
async def create_drill(request: DrillRequest) -> DrillCreated:
    drill = await _start_drill(request)
    return DrillCreated(
        drill_id=drill.drill_id,
        status=drill.status,
        plan=drill.plan.as_dict(),
    )


@app.post(
    "/api/drills/plan",
    response_model=PlanResponse,
    summary="只校验排程，不拨号",
)
async def plan_only(request: DrillRequest) -> PlanResponse:
    try:
        plan = make_plan(
            request.to_rings(), request.total_limit_seconds, request.max_concurrent
        )
    except ScheduleInfeasible as exc:
        return PlanResponse(feasible=False, reason=exc.reason, plan=exc.as_dict())
    return PlanResponse(feasible=True, plan=plan.as_dict())


@app.get(
    "/api/drills/{drill_id}",
    summary="查询接通分机、各话机是否在通话、实际收发信令",
)
async def get_drill(drill_id: str) -> dict:
    drill = drills.get(drill_id)
    if drill is None:
        raise HTTPException(status_code=404, detail="drill not found")
    return drill.snapshot()


@app.post(
    "/api/drills/{drill_id}/hangup",
    summary="挂断已接通的通话（发送 BYE）",
)
async def hangup(drill_id: str) -> dict:
    drill = drills.get(drill_id)
    if drill is None:
        raise HTTPException(status_code=404, detail="drill not found")
    if not await drill.hangup():
        raise HTTPException(
            status_code=409, detail="drill has no connected call to hang up"
        )
    return drill.snapshot()


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> HTMLResponse:
    page = Path(__file__).with_name("static") / "index.html"
    return HTMLResponse(page.read_text(encoding="utf-8"))


@app.get("/api/docs", include_in_schema=False)
async def docs_hint(request: Request) -> dict:
    return {
        "swagger_ui": str(request.base_url).rstrip("/") + "/docs",
        "openapi": str(request.base_url).rstrip("/") + "/openapi.json",
    }


@app.on_event("shutdown")
async def _shutdown() -> None:  # pragma: no cover - lifecycle hook
    for drill in drills.all():
        await drill.stop()
    for batch in media_batches._items.values():
        await batch.stop()
