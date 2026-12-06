"""FastAPI 展期核准接口。

端点
====
POST   /licenses              登记一张照片在一个馆的许可
GET    /licenses              查看许可（含已作废）
POST   /licenses/{id}/void   作废误录许可
POST   /approvals             提交展期核准申请并自动排期
GET    /approvals             列出全部核准单
GET    /approvals/{order_id}  凭原单号查原排期与当前状态
GET    /health                健康检查
"""
from __future__ import annotations

import os
from contextlib import asynccontextmanager
from datetime import date
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from .database import NoScheduleError, NotFoundError, Repository
from .models import (
    ApprovalCreate,
    ApprovalResponse,
    ApprovalStatusResponse,
    GapIssue,
    LicenseCreate,
    LicenseOut,
    LicenseRecord,
    SlotChoiceOut,
    VoidedLicenseOut,
)
from .scheduling import SlotChoice, find_gaps_for_plan, find_schedule


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.repo = Repository(os.environ.get("APP_DB_PATH"))
    yield


app = FastAPI(
    title="多馆巡展图录展期核准接口",
    description=(
        "几家分馆共用同一版线上图录连续展出。登记照片许可（首尾都算），"
        "提交参展馆、版位首选/备图与展期要求后自动择优排期，"
        "许可作废后可凭原单号复核原单是否仍然有效。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


def get_repo(request: Request) -> Repository:
    return request.app.state.repo


# ---------------------------------------------------------------------------
# 统一错误处理
# ---------------------------------------------------------------------------

@app.exception_handler(NoScheduleError)
async def no_schedule_handler(_: Request, exc: NoScheduleError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={"detail": str(exc), "code": "NO_AVAILABLE_SCHEDULE"},
    )


@app.exception_handler(NotFoundError)
async def not_found_handler(_: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(
        status_code=404,
        content={"detail": str(exc), "code": "NOT_FOUND"},
    )


# ---------------------------------------------------------------------------
# 许可管理
# ---------------------------------------------------------------------------

@app.post("/licenses", response_model=LicenseOut, status_code=201, tags=["许可管理"])
def register_license(payload: LicenseCreate, request: Request) -> LicenseOut:
    """登记一张照片在一个馆的一段许可日期（闭区间，首尾都算）。"""
    record = get_repo(request).create_license(
        gallery_id=payload.gallery_id,
        image_id=payload.image_id,
        start=payload.start_date,
        end=payload.end_date,
    )
    return LicenseOut.model_validate(record)


@app.get("/licenses", response_model=list[LicenseOut], tags=["许可管理"])
def list_licenses(request: Request, include_voided: bool = True) -> list[LicenseOut]:
    records = get_repo(request).list_licenses(include_voided=include_voided)
    return [LicenseOut.model_validate(r) for r in records]


@app.post(
    "/licenses/{license_id}/void",
    response_model=VoidedLicenseOut,
    tags=["许可管理"],
)
def void_license(license_id: int, request: Request) -> VoidedLicenseOut:
    """作废误录许可。返回受影响（需要复核）的核准单号。"""
    result = get_repo(request).void_license(license_id)
    return VoidedLicenseOut(**result)


# ---------------------------------------------------------------------------
# 展期核准
# ---------------------------------------------------------------------------

def _serialize_choices(choices) -> list[dict[str, Any]]:
    return [
        {
            "slot_id": choice.slot_id,
            "image_id": choice.image_id,
            "used_backup": choice.used_backup,
        }
        for choice in choices
    ]


@app.post(
    "/approvals",
    response_model=ApprovalResponse,
    status_code=201,
    tags=["展期核准"],
    responses={409: {"description": "无可用展期"}},
)
def create_approval(payload: ApprovalCreate, request: Request) -> ApprovalResponse:
    """提交参展馆 / 版位选图 / 展期要求，按入账时有效的许可择优排期。

    排序规则：先取换图版位最少的方案，再取最早开幕日；排不开返回 409。
    """
    repo = get_repo(request)
    # 核准按“入账时有效的许可”办理：先取快照，整个排期与落库基于同一批数据。
    active_licenses = repo.active_licenses()
    snapshot = [
        lic.model_dump(mode="json") for lic in active_licenses
    ]

    slots = [
        (s.slot_id, s.preferred_image_id, s.backup_image_id) for s in payload.slots
    ]
    result = find_schedule(
        gallery_ids=payload.gallery_ids,
        slots=slots,
        duration_days=payload.duration_days,
        licenses=active_licenses,
        opening_range_start=payload.opening_range_start,
        opening_range_end=payload.opening_range_end,
    )
    if not result.feasible or result.plan is None:
        raise NoScheduleError(result.reason or "无可用展期")

    plan = result.plan
    plan_payload = {
        "opening_date": plan.opening_date.isoformat(),
        "closing_date": plan.closing_date.isoformat(),
        "duration_days": plan.duration_days,
        "swap_count": plan.swap_count,
        "choices": _serialize_choices(plan.choices),
    }
    record = repo.create_approval(
        request_payload=payload.model_dump(mode="json"),
        plan=plan_payload,
        license_snapshot=snapshot,
        swap_count=plan.swap_count,
    )

    return ApprovalResponse(
        order_id=record["order_id"],
        status=record["status"],
        opening_date=plan.opening_date,
        closing_date=plan.closing_date,
        duration_days=plan.duration_days,
        swap_count=plan.swap_count,
        galleries=list(payload.gallery_ids),
        choices=[SlotChoiceOut(**c) for c in plan_payload["choices"]],
        scheduled_at=record["scheduled_at"],
    )


@app.get("/approvals", response_model=list[ApprovalStatusResponse], tags=["展期核准"])
def list_approvals(request: Request) -> list[ApprovalStatusResponse]:
    """列出全部核准单，并按同一时点的已入账许可逐单给出有效状态与缺口。

    整次查询只取一个 SQLite 读快照（核准单 + 有效许可同一事务读取），
    所有单都按这同一批许可复核：即便逐单复核期间馆员补录或作废了许可，
    同一份清单里两张同馆、同图、同展期的单也不会一张有效、一张失效。
    若许可恰在查询途中变化，本接口返回的是该快照读到的完整结果。
    """
    repo = get_repo(request)
    orders, licenses = repo.load_recheck_view()
    return [_build_status_response(repo, order, licenses) for order in orders]


@app.get(
    "/approvals/{order_id}",
    response_model=ApprovalStatusResponse,
    tags=["展期核准"],
    responses={404: {"description": "单号不存在"}},
)
def get_approval(order_id: str, request: Request) -> ApprovalStatusResponse:
    """凭原单号查原排期，并按当前许可的同一时点快照复核状态。

    覆盖齐全时原单有效（status=valid）；缺许可则列出馆、图和缺失日期
    （status=invalid）。状态变化时状态与复核时间在同一条条件更新中一并
    写回；若该行已被更新的查询按新许可改写，本次旧快照结果不会盖回去。
    """
    repo = get_repo(request)
    orders, licenses = repo.load_recheck_view(order_id)
    if not orders:
        raise NotFoundError(f"核准单 {order_id} 不存在")
    return _build_status_response(repo, orders[0], licenses)


def _build_status_response(
    repo: Repository,
    record: dict[str, Any],
    licenses: list[LicenseRecord],
) -> ApprovalStatusResponse:
    """用给定许可快照复核一单，并在状态变化时安全写回状态与复核时间。"""
    plan = record["plan"]
    choices = [
        SlotChoice(
            slot_id=c["slot_id"],
            image_id=c["image_id"],
            used_backup=c["used_backup"],
        )
        for c in plan["choices"]
    ]
    opening = date.fromisoformat(plan["opening_date"])
    closing = date.fromisoformat(plan["closing_date"])

    # 始终基于“本次查询快照中的当前有效许可”复核；入账快照只用于留痕。
    issues_raw = find_gaps_for_plan(
        gallery_ids=record["request"]["gallery_ids"],
        choices=choices,
        opening_date=opening,
        closing_date=closing,
        licenses=licenses,
    )
    issues = [
        GapIssue(
            gallery_id=item["gallery_id"],
            slot_id=item["slot_id"],
            image_id=item["image_id"],
            missing_dates=[date.fromisoformat(d) for d in item["missing_dates"]],
        )
        for item in issues_raw
    ]
    current_status = "valid" if not issues else "invalid"

    if current_status != record["status"]:
        # 乐观锁写回：仅当行仍停留在本快照读到的版本
        # （status + last_checked_at 均未被其他复核改写）时才更新。
        # 返回 None 说明已有更新的查询按新账写回：放弃本次写回，
        # 绝不用较早的旧结果覆盖新状态。
        checked_at = repo.compare_and_update_approval_status(
            record["order_id"],
            expected_status=record["status"],
            expected_checked_at=record["last_checked_at"],
            status=current_status,
        )
        if checked_at is None:
            # 写回竞争失败：响应仍交付本快照算出的完整结果，
            # last_checked_at 沿用快照行版本时间（与本响应的评估时点一致）。
            checked_at = record["last_checked_at"]
    else:
        checked_at = record["last_checked_at"]

    return ApprovalStatusResponse(
        order_id=record["order_id"],
        status=current_status,
        opening_date=opening,
        closing_date=closing,
        duration_days=plan["duration_days"],
        swap_count=plan["swap_count"],
        galleries=list(record["request"]["gallery_ids"]),
        choices=[
            SlotChoiceOut(
                slot_id=c.slot_id, image_id=c.image_id, used_backup=c.used_backup
            )
            for c in choices
        ],
        scheduled_at=record["scheduled_at"],
        last_checked_at=checked_at,
        issues=issues,
    )


@app.get("/health", tags=["系统"])
def health() -> dict[str, str]:
    return {"status": "ok"}
