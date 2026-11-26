"""命名兼容垫片：疏散清点逻辑实际位于 :mod:`hall.evacuation`。"""
from __future__ import annotations

from .evacuation import (
    ST_CONFIRMED,
    ST_CONFLICT,
    ST_UNREPORTED,
    Category,
    EvacuationMixin,
    EvacuationService,
)

# 常见近义类名。
RollcallMixin = EvacuationMixin
RollCallMixin = EvacuationMixin
RollcallService = EvacuationService
RollCallService = EvacuationService
EvacuationManager = EvacuationService

__all__ = [
    "EvacuationMixin",
    "EvacuationService",
    "RollcallMixin",
    "RollCallMixin",
    "RollcallService",
    "RollCallService",
    "EvacuationManager",
    "Category",
    "ST_UNREPORTED",
    "ST_CONFLICT",
    "ST_CONFIRMED",
]
