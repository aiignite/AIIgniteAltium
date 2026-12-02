"""Altium 驱动接口：所有操作经 `execute(ops)` 批量下发，返回逐 op 结果。

``request_id`` 是跨后端/gateway/桥的操作关联号：写命令由后端生成并贯穿到底，
只读命令可以省略（驱动自行生成），响应必须回传同一 ID 才算完整帧。
"""

from abc import ABC, abstractmethod
from typing import Any


class AltiumDriver(ABC):
    """一次 execute = 一次桥事务（ADR-001 命令层与传输解耦）。"""

    @abstractmethod
    def execute(self, ops: list[tuple[str, dict[str, Any]]],
                request_id: str | None = None) -> list[dict[str, Any]]:
        ...

    @abstractmethod
    def is_alive(self) -> bool:
        """Altium 侧驻留脚本是否在线（最近是否有过响应/心跳）。"""
