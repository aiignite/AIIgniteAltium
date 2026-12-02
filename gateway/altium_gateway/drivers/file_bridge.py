"""文件乒乓驱动（live 模式）：与 Altium 内 DelphiScript 驻留脚本交换
固定文件名 request.txt / response.txt。

可靠性约定（S0）：
- 单执行者：跨进程锁文件（REST 与 MCP 可能并存）；实例内 ``threading.Lock`` 只做同进程串行。
- 原子发布：请求先写临时文件，再 ``os.replace`` 为 request.txt，桥不会读到半写请求。
- 完整帧：响应必须包含匹配当前 requestId 的 END 行；完成标记 response.done 优先，
  旧版桥无标记时退化为「完整帧 + ID 匹配」。
- 迟到响应：ID 不匹配的响应移入 responses/late/ 归档，不被下一次请求消费。
- 超时：保留请求与对账资料，返回明确的 unknown 状态，不自动删除可能仍在执行的写请求。
"""

from __future__ import annotations

import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..config import settings
from ..protocol import PROTOCOL_VERSION, encode_request, parse_frame
from .base import AltiumDriver

logger = logging.getLogger(__name__)

REQUEST_NAME = "request.txt"
RESPONSE_NAME = "response.txt"
DONE_NAME = "response.done"
LOCK_NAME = "bridge.lock"


class FileBridgeDriver(AltiumDriver):
    def __init__(self, bridge_dir: Path | None = None, op_timeout: float | None = None,
                 protocol_version: int = PROTOCOL_VERSION) -> None:
        self.bridge_dir = bridge_dir or settings.bridge_dir
        self.timeout = op_timeout or settings.op_timeout_seconds
        self.protocol_version = protocol_version
        self._lock = threading.Lock()
        self.last_response_at: float | None = None
        self.last_request_id: str | None = None
        self.last_frame_error: str = ""
        self._pending_ops = 0
        self.requests_dir = self.bridge_dir / "requests"
        self.responses_dir = self.bridge_dir / "responses"
        self.late_dir = self.responses_dir / "late"
        self.stale_dir = self.responses_dir / "stale"
        self.lock_path = self.bridge_dir / LOCK_NAME

    def ensure_dirs(self) -> None:
        self.requests_dir.mkdir(parents=True, exist_ok=True)
        self.responses_dir.mkdir(parents=True, exist_ok=True)
        self.late_dir.mkdir(parents=True, exist_ok=True)
        self.stale_dir.mkdir(parents=True, exist_ok=True)

    # ---------- 跨进程互斥 ----------
    @contextmanager
    def _exclusive(self) -> Iterator[None]:
        """锁文件 + 进程内锁：REST/MCP 多进程共享同一桥目录时仍串行。"""
        self.bridge_dir.mkdir(parents=True, exist_ok=True)
        acquired = False
        deadline = time.time() + max(self.timeout, 1.0)
        with self._lock:
            while time.time() < deadline:
                try:
                    fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.write(fd, f"{os.getpid()} {time.time():.0f}".encode("ascii"))
                    os.close(fd)
                    acquired = True
                    break
                except FileExistsError:
                    # 超过 2 个 op 超时的锁视为残留（进程崩溃），接管前先确认没有新心跳
                    try:
                        age = time.time() - self.lock_path.stat().st_mtime
                    except OSError:
                        age = 0
                    if age > self.timeout * 2:
                        logger.warning("reclaiming stale bridge lock age=%.1fs", age)
                        try:
                            self.lock_path.unlink()
                        except OSError:
                            pass
                        continue
                    time.sleep(0.05)
            if not acquired:
                raise TimeoutError("bridge lock busy")
            try:
                yield
            finally:
                try:
                    self.lock_path.unlink()
                except OSError:
                    pass

    # ---------- 文件工具 ----------
    def _write_request(self, text: str) -> None:
        target = self.requests_dir / REQUEST_NAME
        tmp = self.requests_dir / f"{REQUEST_NAME}.{uuid.uuid4().hex}.tmp"
        tmp.write_text(text, encoding="ascii")
        os.replace(tmp, target)

    def _quarantine(self, kind: str) -> None:
        target_dir = self.late_dir if kind == "late" else self.stale_dir
        for name in (RESPONSE_NAME, DONE_NAME):
            source = self.responses_dir / name
            if source.exists():
                destination = target_dir / f"{name}.{uuid.uuid4().hex[:8]}.{int(time.time())}"
                try:
                    os.replace(source, destination)
                except OSError:
                    pass

    def _cleanup(self) -> None:
        """消费成功后删除本请求的响应与完成标记（不归档）。"""
        for name in (RESPONSE_NAME, DONE_NAME):
            try:
                (self.responses_dir / name).unlink()
            except OSError:
                pass

    def _quarantine_request(self) -> None:
        """超时后把未确认消费的请求移出固定路径，避免迟到执行又覆盖下一请求。"""
        unknown_dir = self.requests_dir / "unknown"
        unknown_dir.mkdir(parents=True, exist_ok=True)
        source = self.requests_dir / REQUEST_NAME
        if source.exists():
            target = unknown_dir / f"{REQUEST_NAME}.{self.last_request_id or uuid.uuid4().hex}.timeout"
            try:
                os.replace(source, target)
            except OSError:
                pass

    def _read_response(self) -> tuple[bool, list[dict[str, Any]], str, str]:
        """读取并校验响应；返回 (完成, payloads, error, frame_state)。"""
        response_path = self.responses_dir / RESPONSE_NAME
        if not response_path.exists():
            return False, [], "", "pending"
        try:
            text = response_path.read_text(encoding="ascii", errors="replace")
        except OSError:
            return False, [], "", "pending"
        ok, ordered, frame = parse_frame(text, self._pending_ops, self.last_request_id)
        self.last_frame_error = frame.error
        if not frame.complete:
            return False, [], frame.error, "pending"
        if frame.error.startswith("request_id_mismatch"):
            # 迟到/残留响应：归档，绝不交给当前请求
            self._quarantine("late")
            return False, [], frame.error, "late"
        if frame.protocol_version not in (1, self.protocol_version):
            return False, [], frame.error, "stale"
        marker = self.responses_dir / DONE_NAME
        # 接受到匹配的完整帧即可；完成标记存在时一并清理
        return True, [r.to_payload() for r in ordered], "", "complete"

    def execute(self, ops: list[tuple[str, dict[str, Any]]],
                request_id: str | None = None) -> list[dict[str, Any]]:
        self.ensure_dirs()
        request_path = self.requests_dir / REQUEST_NAME
        self.last_request_id = (request_id or uuid.uuid4().hex)[:80]
        self._pending_ops = len(ops)
        self.last_frame_error = ""
        try:
            with self._exclusive():
                self._quarantine("stale")  # 清掉启动前/上次超时残留的不匹配文件
                # 旧请求文件不删除：桥可能已经读取；用唯一 requestId 关联响应
                self._write_request(encode_request(self.last_request_id, ops, self.protocol_version))
                deadline = time.time() + self.timeout
                while time.time() < deadline:
                    done, payloads, error, state = self._read_response()
                    if done:
                        self.last_response_at = time.time()
                        self._cleanup()
                        return payloads
                    if state == "late":
                        logger.warning("bridge late response quarantined request=%s", self.last_request_id)
                    time.sleep(0.1)
        except TimeoutError:
            error = "bridge lock busy"
            logger.error("bridge lock timeout ops=%s", [o for o, _ in ops])
            return [{"ok": False, "error": error, "status": "unknown",
                     "operationId": self.last_request_id, "reconcile": True} for _ in ops]
        # 超时：写命令可能仍在 Altium 内执行，不能静默删除请求或宣称失败
        self._quarantine_request()
        logger.error("bridge timeout ops=%s request=%s", [o for o, _ in ops], self.last_request_id)
        return [{
            "ok": False,
            "error": f"Altium 桥响应超时（>{self.timeout}s），结果未知；请确认 AIDriveBridge 是否运行并人工对账",
            "status": "unknown",
            "operationId": self.last_request_id,
            "reconcile": True,
        } for _ in ops]

    def is_alive(self) -> bool:
        return self.last_response_at is not None and time.time() - self.last_response_at < 300

    @property
    def protocol_online(self) -> bool:
        return self.last_response_at is not None
