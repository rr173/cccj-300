"""命名兼容垫片：推荐使用 :mod:`hall.evacuation`。"""
from __future__ import annotations

from .evacuation import *  # noqa: F401,F403
from .evacuation import EvacuationMixin, EvacuationService

EvacMixin = EvacuationMixin
EvacService = EvacuationService

__all__ = ["EvacuationMixin", "EvacuationService", "EvacMixin", "EvacService"]
