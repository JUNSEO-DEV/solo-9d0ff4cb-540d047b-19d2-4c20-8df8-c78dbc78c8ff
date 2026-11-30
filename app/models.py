"""HTTP 报文模型。"""
from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


def _validate_box_no(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("箱号不能为空")
    if "," in value:
        raise ValueError("单个箱号不能包含逗号，逗号分隔属于旧格式")
    if len(value) > 64:
        raise ValueError("箱号长度不能超过 64")
    return value


class WaybillView(BaseModel):
    """统一读视图：旧端、扫描端拿到的结构完全一致。"""

    code: str
    revision: int
    boxes: list[str]
    backfilled: bool = Field(description="是否已物化为明细行（明细为准）")
    source: str = Field(description="legacy_string=旧字符串实时拆分；detail=新库明细")


class LegacyReplaceRequest(BaseModel):
    """旧端整单换箱，必须携带读到的修订号。"""

    expected_revision: int = Field(ge=1)
    boxes: list[str]

    @field_validator("boxes")
    @classmethod
    def _check_boxes(cls, values: list[str]) -> list[str]:
        cleaned = [_validate_box_no(v) for v in values]
        # 整单语义：重复箱号没有意义，直接拒绝而不是悄悄去重
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("箱号列表存在重复项")
        return cleaned


class BoxOperation(BaseModel):
    """扫描端逐箱增删。"""

    box_no: str

    @field_validator("box_no")
    @classmethod
    def _check_box(cls, value: str) -> str:
        return _validate_box_no(value)


class ScanResult(BaseModel):
    waybill: WaybillView
    changed: bool = Field(description="本次操作是否真的改变了箱号集合")
    action: str


class BackfillBatchResult(BaseModel):
    claimed: int
    materialized: int
    skipped_already_materialized: int
    failed: int
    retried_after_source_switch: int = Field(
        default=0, description="因换库回滚并以新副本重连重试的次数"
    )
    done_total: int
    pending_total: int
    processed_codes: list[str]
    finished: bool


class BackfillStatus(BaseModel):
    pending: int
    processing: int
    done: int
    failed: int
    total_known: int
    legacy_total: int
    background_running: bool


class LegacyWaybillPayload(BaseModel):
    """旧库原始内容（调试/演示用）。"""

    code: str
    boxes_csv: str
    revision: int


class SourceSwitchRequest(BaseModel):
    """换库请求：数据目录内的候选副本文件名。"""

    filename: str = Field(description="数据目录内的 SQLite 副本文件名，如 legacy_copy.db")
    reason: str | None = Field(default=None, description="可选备注（值班原因）")


class SourceSwitchResult(BaseModel):
    switched: bool
    filename: str
    path: str
    sha256: str
    generation: int
    checked_waybills: list[str] = Field(description="切换时仍无明细、参与校验的运单")
    requeued_processing: int = Field(
        default=0, description="切换前已认领未物化、被回收为 pending 的运单数"
    )
    new_pending_registered: int


class SourceCandidate(BaseModel):
    filename: str
    size_bytes: int
    valid: bool
    invalid_reason: str | None = None


class SourceStatus(BaseModel):
    active_filename: str
    active_path: str
    generation: int
    switch_count: int
    history: list[dict]
