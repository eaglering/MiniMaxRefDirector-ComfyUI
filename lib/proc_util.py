"""外部进程启动辅助：Windows .cmd/.bat 入口与进程树回收。

llama-server / strata 都可能通过批处理包装脚本启动（如 strata.cmd）。
Windows CreateProcess 对这类入口需要显式交给 cmd.exe，否则会出现
"%1 不是有效的 Win32 应用程序" 或参数被二次解析错位。停止时若只 terminate
cmd.exe，真正的 Python/引擎子进程会残留，因此统一用 taskkill /T /F 回收整棵树。
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess


def parse_extra_args(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if isinstance(value, (list, tuple)):
        return [str(a) for a in value if str(a).strip()]
    text = str(value or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        parts = text.split()
    cleaned: list[str] = []
    for item in parts:
        part = str(item)
        if os.name == "nt" and len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
            part = part[1:-1]
        if part:
            cleaned.append(part)
    return cleaned


def build_external_command(
    path: str, argv: list[str] | tuple[str, ...]
) -> tuple[list[str] | str, bool]:
    """构造 Popen 的 (cmd, shell)。

    Windows 下 .cmd/.bat 必须通过 cmd.exe 执行，但不能手工拼
    ``cmd.exe /d /s /c ...``：Popen 会把整条命令字符串再次转义，cmd.exe
    反而看到带反斜杠的引号，报「'<path>' 不是内部或外部命令」。
    正确做法是返回一条命令行字符串并让 Popen(shell=True) 交给 cmd.exe。
    """
    args = [str(a) for a in argv]
    if os.name == "nt" and os.path.splitext(path)[1].lower() in (".cmd", ".bat"):
        return subprocess.list2cmdline([path, *args]), True
    return [path, *args], False


def terminate_process_tree(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    """终止进程及其子进程（Windows 批处理包装必须回收整棵进程树）。"""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/pid", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except Exception:
            pass
    else:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=timeout)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def terminate_pid_tree(pid: int, timeout: float = 8.0) -> None:
    """按 PID 终止整棵进程树（句柄丢失时回收外部启动的实例）。"""
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/pid", str(int(pid)), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=timeout,
                check=False,
            )
        except Exception:
            pass
    else:
        try:
            os.kill(int(pid), signal.SIGTERM)
        except Exception:
            pass
