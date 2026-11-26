"""展馆后台包。

create_app 依赖 FastAPI；使用领域服务（hall.service）时不必提前导入 Web 层，
因此这里采用惰性导出。
"""
from __future__ import annotations

from typing import Any

__all__ = ["create_app"]


def __getattr__(name: str) -> Any:
    if name == "create_app":
        from .api import create_app

        return create_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
