"""桥脚本静态守卫：DelphiScript 无法在本机编译运行，因此把「异常路径必须收尾」做成
结构检查，防止后续改动重新引入未配对的 PreProcess/PostProcess 或泄漏板级迭代器。

规则：
- 每个 `PCBServer.PreProcess(Board)` 必须与一个 Try 配对：要么自身在 Try 内，要么紧邻
  Try 之前（这样 PostProcess 只在 PreProcess 成功后才执行）。无论哪种，该 Try 的 Finally
  段必须调用 `PCBServer.PostProcess(Board)`——否则编辑抛异常会把板子留在预处理态。
- 每个 `X := Board.BoardIterator_Create` 必须在同过程内有对应的 `BoardIterator_Destroy(X)`，
  且该 Destroy 位于包住它的 Finally 段中，或位于包住它的 Try..Except 结束之后——即枚举
  抛异常时释放仍会执行。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "altium_scripts" / "AIDriveBridge.pas"

_OPENERS = {"begin", "try", "case", "repeat"}
_CLOSERS = {"end": ("begin", "try", "case"), "until": ("repeat",)}
_KEYWORD = re.compile(r"\b(begin|end|try|except|finally|case|repeat|until)\b", re.I)


def _clean_lines(source: str) -> list[str]:
    """去掉大括号注释与字符串字面量，保留行号与行内结构。"""
    lines: list[str] = []
    current: list[str] = []
    in_comment = False
    index = 0
    while index < len(source):
        ch = source[index]
        if in_comment:
            current.append("\n" if ch == "\n" else " ")
            if ch == "}":
                in_comment = False
            index += 1
            continue
        if ch == "{":
            in_comment = True
            current.append(" ")
            index += 1
            continue
        if ch == "'":
            if index + 1 < len(source) and source[index + 1] == "'":
                current.append("  ")
                index += 2
                continue
            index += 1
            while index < len(source) and source[index] not in ("'", "\n"):
                index += 1
            if index < len(source) and source[index] == "'":
                index += 1
            current.append(" ")
            continue
        if ch == "\n":
            lines.append("".join(current))
            current = []
            index += 1
            continue
        current.append(ch)
        index += 1
    lines.append("".join(current))
    return lines


class BridgeScript:
    """关键字流 + 块配对。stack_at[n] = 第 n 行起始时的打开块行号栈（由内到外）。"""

    def __init__(self, source: str) -> None:
        self.lines = _clean_lines(source)
        self.matches: dict[int, int] = {}
        self.finally_of: dict[int, int] = {}
        self.except_of: dict[int, int] = {}
        self.stack_at: dict[int, list[int]] = {}
        stack: list[tuple[int, str]] = []
        for number, line in enumerate(self.lines, start=1):
            self.stack_at[number] = [opener for opener, _ in stack]
            for match in _KEYWORD.finditer(line):
                word = match.group(1).lower()
                if word in _OPENERS:
                    stack.append((number, word))
                elif word in ("except", "finally"):
                    if stack:
                        target = self.finally_of if word == "finally" else self.except_of
                        target.setdefault(stack[-1][0], number)
                else:  # end / until —— 回退到允许本关闭符的打开块
                    allowed = _CLOSERS[word]
                    while stack and stack[-1][1] not in allowed:
                        stack.pop()
                    if stack:
                        self.matches[stack.pop()[0]] = number
        assert not stack, f"桥脚本 Begin/End 不配对，残留打开块：{stack}"

    def finally_body(self, opener: int) -> str:
        marker, closer = self.finally_of.get(opener), self.matches.get(opener)
        if marker is None or closer is None:
            return ""
        return " ".join(self.lines[marker:closer - 1])

    def procedures(self) -> list[tuple[int, int]]:
        heads = [n for n, line in enumerate(self.lines, start=1)
                 if re.match(r"\s*(Procedure|Function)\s", line, re.I)]
        return [(head, heads[i + 1] - 1 if i + 1 < len(heads) else len(self.lines))
                for i, head in enumerate(heads)]

    def procedure_of(self, line: int) -> tuple[int, int]:
        for start, end in self.procedures():
            if start <= line <= end:
                return start, end
        return 1, len(self.lines)


@pytest.fixture(scope="module")
def bridge() -> BridgeScript:
    assert SCRIPT.exists(), f"缺少桥脚本：{SCRIPT}"
    return BridgeScript(SCRIPT.read_text(encoding="utf-8", errors="replace"))


def _try_immediately_after(bridge: BridgeScript, line: int) -> int | None:
    """PreProcess 写在 Try 之前是有意为之：只有预处理成功才需要收尾。"""
    for offset in range(1, 4):
        candidate = bridge.lines[line + offset - 1] if line + offset - 1 < len(bridge.lines) else ""
        if not candidate.strip():
            continue
        if _KEYWORD.match(candidate.strip()) and candidate.strip().lower().startswith("try"):
            return line + offset
        return None
    return None


def _closes_a_preprocess(bridge: BridgeScript, opener: int) -> bool:
    """该 Try 是否负责收尾：Try 体内（或紧邻 Try 之前）有 PreProcess，Finally 里有 PostProcess。"""
    marker, closer = bridge.finally_of.get(opener), bridge.matches.get(opener)
    if marker is None or closer is None:
        return False
    guarded_window = " ".join(bridge.lines[max(opener - 2, 0):marker])
    return "PreProcess" in guarded_window and "PostProcess" in bridge.finally_body(opener)


def _unprotected_preprocess(bridge: BridgeScript) -> list[int]:
    offenders = []
    for number, line in enumerate(bridge.lines, start=1):
        if "PreProcess" not in line:
            continue
        owners = [opener for opener in bridge.stack_at.get(number, [])
                  if _closes_a_preprocess(bridge, opener)]
        adjacent = _try_immediately_after(bridge, number)
        if adjacent is not None and _closes_a_preprocess(bridge, adjacent):
            owners.append(adjacent)
        if not owners:
            offenders.append(number)
    return offenders


def test_preprocess_is_always_closed_by_a_finally_postprocess(bridge: BridgeScript) -> None:
    offenders = _unprotected_preprocess(bridge)
    assert not offenders, "PCBServer.PreProcess 未被 Try..Finally 内的 PostProcess 收尾：" + "; ".join(
        f"第 {n} 行 `{bridge.lines[n - 1].strip()}`" for n in offenders
    )


def test_postprocess_never_runs_without_a_matching_preprocess(bridge: BridgeScript) -> None:
    """收尾调用必须挂在「含 PreProcess 的 Try」的 Finally 段里，避免孤立 PostProcess。"""
    for number, line in enumerate(bridge.lines, start=1):
        if "PostProcess" not in line:
            continue
        owners = [opener for opener in bridge.stack_at.get(number, [])
                  if opener in bridge.finally_of
                  and bridge.finally_of[opener] < number <= bridge.matches.get(opener, 0)
                  and _closes_a_preprocess(bridge, opener)]
        assert owners, f"第 {number} 行 `{line.strip()}` 的 PostProcess 没有配对的 PreProcess"


def test_iterators_are_released_even_when_enumeration_raises(bridge: BridgeScript) -> None:
    leaks = []
    for number, line in enumerate(bridge.lines, start=1):
        created = re.search(r"(\w+)\s*:=\s*Board\.BoardIterator_Create", line)
        if not created:
            continue
        variable = created.group(1)
        start, end = bridge.procedure_of(number)
        if not _released(bridge, variable, number, start, end):
            leaks.append((number, variable))
    assert not leaks, "BoardIterator_Create 的释放可被异常跳过：" + "; ".join(
        f"第 {n} 行的 {var}" for n, var in leaks
    )


def _released(bridge: BridgeScript, variable: str, create_line: int, start: int, end: int) -> bool:
    pattern = re.compile(rf"Board\.BoardIterator_Destroy\(\s*{variable}\s*\)")
    enclosing_except = [opener for opener in bridge.stack_at.get(create_line, [])
                        if opener in bridge.except_of]
    for offset in range(start, end + 1):
        if not pattern.search(bridge.lines[offset - 1]):
            continue
        in_finally = any(opener in bridge.finally_of
                         and bridge.finally_of[opener] < offset <= bridge.matches.get(opener, 0)
                         for opener in bridge.stack_at.get(offset, []))
        after_except = any(bridge.matches.get(opener, 0) < offset for opener in enclosing_except)
        if in_finally or after_except:
            return True
    return False


_UNSAFE = """
Procedure Bad;
Begin
    Try
        PCBServer.PreProcess(Board);
        Iterator := Board.BoardIterator_Create;
        Board.BoardIterator_Destroy(Iterator);
    Except
    End;
End;
"""

_SAFE = """
Procedure Good;
Begin
    Iterator := Nil;
    PCBServer.PreProcess(Board);
    Try
        Iterator := Board.BoardIterator_Create;
    Finally
        If Iterator <> Nil Then Board.BoardIterator_Destroy(Iterator);
        PCBServer.PostProcess(Board);
    End;
End;
"""


def test_guard_actually_detects_the_unsafe_pattern() -> None:
    """自检：守卫必须拒绝「Destroy 在 Try 内、无 Finally」的旧写法，并接受当前写法。"""
    broken = BridgeScript(_UNSAFE)
    assert broken.finally_of == {}, "示例不应含 Finally"
    assert _unprotected_preprocess(broken) == [5], _unprotected_preprocess(broken)
    assert not _released(broken, "Iterator", 7, 1, 10)

    good = BridgeScript(_SAFE)
    assert _unprotected_preprocess(good) == []
    assert _released(good, "Iterator", 7, 1, 12)
