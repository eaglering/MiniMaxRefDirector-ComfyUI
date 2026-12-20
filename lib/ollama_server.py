"""Ollama 进程管理器（ollama serve，本地 OpenAI 兼容 /api + /v1 接口）。

与 lib/llama_server.py / strata_server.py 同构的进程生命周期管理：
- SPA「LLM 设置 → Ollama」按需拉起（生成链路 generate_prompt_with_ollama 经
  ensure_running()），或由设置面板手动「启动 / 停止」控制；
- 就绪探测用 ``GET /api/tags``：200 = 就绪。**不设硬超时**：按固定间隔循环
  请求直到服务就绪再往后执行任务；进程提前退出才报错；
- 启动后把 PID 登记到 lib.service_registry（磁盘持久化），ComfyUI 重启后经
  PID 判断服务是否仍在运行：存活且健康则复用，不再重复拉起；
- 停止 / 退出清理时按登记的 PID 回收整棵进程树并注销。

配置：api_config.json 的 ``ollama`` 段（path = ollama.exe 完整路径，port = 监听端口）。
外部手动运行的 Ollama App 从未登记 PID，本模块只探测复用、不接管其生命周期。
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import folder_paths

from . import service_registry
from .proc_util import build_external_command, terminate_process_tree

log = logging.getLogger(__name__)

# 进程状态（受 _LOCK 保护；同一时刻至多一个本模块托管的 ollama 实例）
_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None
_PORT: int = 0
_ENDPOINT: str = ""

DEFAULT_PORT = 11434
# 就绪轮询间隔（秒）——不设硬超时，定时循环请求直到服务就绪
POLL_INTERVAL_S = 2.0
HEALTH_TIMEOUT_S = 2.0


def _log_path() -> str:
    try:
        base = os.path.join(folder_paths.get_user_directory(), "default", "MiniMaxRefDirector")
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".minimaxrefdirector")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "ollama.log")


def endpoint(port: int | None = None) -> str:
    p = int(port or _PORT or DEFAULT_PORT)
    return f"http://127.0.0.1:{p}"


def health_url(port: int | None = None) -> str:
    return endpoint(port) + "/api/tags"


def _health_ok(port: int, timeout: float = HEALTH_TIMEOUT_S) -> bool:
    try:
        req = urllib.request.Request(health_url(port), method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def _alive(proc: subprocess.Popen | None) -> bool:
    return proc is not None and proc.poll() is None


def _configured() -> tuple[str, int]:
    """从 API 管理器读取 path / port（读取失败返回空路径、默认端口）。"""
    path, port = "", DEFAULT_PORT
    try:
        from ..api_config import api_config_manager

        loaded = api_config_manager.load_config() or {}
        cfg = dict(loaded.get("ollama") or {})
        path = str(cfg.get("path") or "").strip()
        port = int(cfg.get("port") or 0) or DEFAULT_PORT
    except Exception:
        pass
    return path, port


def status() -> dict:
    """当前状态：{running, loading, pid, endpoint, port}。

    优先用内存句柄；句柄丢失（ComfyUI 重启）时用 service_registry 登记的 PID
    判断：PID 存活 + /api/tags 健康 = running（复用外部/上次启动的实例）。
    """
    with _LOCK:
        proc, port, ep = _PROC, _PORT, _ENDPOINT
    if _alive(proc):
        running = _health_ok(port)
        return {
            "running": bool(running),
            "loading": not running,
            "pid": proc.pid,
            "endpoint": ep or endpoint(port),
            "port": port,
        }
    # 句柄丢失：用注册表 PID 判断上次启动的服务是否仍在运行
    info = service_registry.get(service_registry.SERVICE_OLLAMA)
    if info:
        pid = int(info.get("pid") or 0)
        rport = int(info.get("port") or 0) or DEFAULT_PORT
        if service_registry.pid_alive(pid) and _health_ok(rport):
            return {
                "running": True, "loading": False, "pid": pid,
                "endpoint": endpoint(rport), "port": rport,
            }
    return {"running": False, "loading": False, "pid": None, "endpoint": "", "port": None}


def tail_log(n: int = 40) -> str:
    try:
        with open(_log_path(), "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-int(n):])
    except OSError:
        return ""


def start(
    path: str,
    port: int = DEFAULT_PORT,
    auto: bool = False,
) -> dict:
    """启动 ollama serve（已在运行时先停止旧实例——换端口必须重启进程）。

    Args:
        path: ollama.exe 完整路径
        port: 监听端口（默认 11434）
        auto: True = 由生成链路自动拉起；False = 用户手动启动

    Returns:
        status() 形态的就绪状态 dict（running=True 表示可用）。

    Raises:
        ValueError: 路径未配置 / 不存在
        RuntimeError: 进程立即退出
    """
    global _PROC, _PORT, _ENDPOINT
    path = (path or "").strip().strip('"')
    if not path:
        raise ValueError("缺少 ollama 可执行文件路径：请在 ComfyUI 设置 → MiniMaxRefDirector → API 管理器（ollama 页）配置")
    if not os.path.isfile(path):
        raise ValueError(f"ollama 可执行文件不存在：{path}")
    port = int(port or DEFAULT_PORT)

    # 先在锁外探测现状（status() 内部会取 _LOCK，不能在持锁时调用）
    st = status()
    if st.get("running") and (not st.get("port") or int(st["port"]) == port):
        log.info("[ollama] 已在运行且端口一致，复用现有实例（pid=%s）", st.get("pid"))
        return st
    stale_pid = int(st.get("pid") or 0)

    with _LOCK:
        # 端口不同 / 加载中：先停掉旧实例
        if stale_pid:
            _terminate_pid(stale_pid)

        cmd, shell = build_external_command(path, ["serve"])
        log_cmd = cmd if isinstance(cmd, str) else " ".join(str(x) for x in cmd[:2]) + " ..."
        log_path = _log_path()
        log.info("[ollama] 启动：%s（日志：%s）", log_cmd, log_path)

        # OLLAMA_HOST 指定监听地址与端口
        env = os.environ.copy()
        env["OLLAMA_HOST"] = f"127.0.0.1:{port}"
        logf = open(log_path, "a", encoding="utf-8", errors="replace")
        try:
            logf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start (port {port}) =====\n")
            logf.flush()
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _PROC = subprocess.Popen(
                cmd, shell=shell, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=flags, cwd=os.path.dirname(path) or None, env=env,
            )
        finally:
            logf.close()
        _PORT = port
        _ENDPOINT = endpoint(port)

        # 登记 PID 到磁盘（重启后据此判断服务是否仍在运行）
        service_registry.register(
            service_registry.SERVICE_OLLAMA,
            _PROC.pid,
            port=port,
            health_url=health_url(port),
            endpoint=_ENDPOINT,
        )

        # 不设硬超时：定时循环请求 /api/tags 直到就绪；进程提前退出立即报错
        while True:
            if _PROC.poll() is not None:
                _PROC = None
                service_registry.unregister(service_registry.SERVICE_OLLAMA)
                raise RuntimeError(
                    f"ollama 启动失败（进程立即退出，退出码见日志）：\n{tail_log(30)}"
                )
            if _health_ok(port):
                log.info("[ollama] 就绪：%s（pid=%s）", _ENDPOINT, _PROC.pid)
                return {
                    "running": True, "loading": False, "pid": _PROC.pid,
                    "endpoint": _ENDPOINT, "port": port,
                }
            time.sleep(POLL_INTERVAL_S)


def _terminate_pid(pid: int) -> None:
    """按 PID 回收进程树（句柄丢失时的兜底）。"""
    if pid and pid > 0:
        terminate_pid_tree(pid)


def stop() -> dict:
    """停止 ollama 并回收进程树、注销 PID 登记。"""
    global _PROC, _PORT, _ENDPOINT
    with _LOCK:
        proc = _PROC
        _PROC = None
        _PORT = 0
        _ENDPOINT = ""
    stopped = False
    if _alive(proc):
        log.info("[ollama] 停止（pid=%s）", proc.pid)
        terminate_process_tree(proc)
        stopped = True
    # 兜底：句柄丢失时按注册表 PID 回收
    info = service_registry.get(service_registry.SERVICE_OLLAMA)
    if info:
        pid = int(info.get("pid") or 0)
        if service_registry.pid_alive(pid):
            log.info("[ollama] 停止（注册表 pid=%s）", pid)
            _terminate_pid(pid)
            stopped = True
    service_registry.unregister(service_registry.SERVICE_OLLAMA)
    return {"running": False, "stopped": stopped}


def ensure_running() -> dict:
    """按需拉起 ollama（生成链路专用；已运行则复用）。

    路径 / 端口取 API 管理器「ollama」页配置；未配置路径时按「外部运行」处理：
    探测默认端口 /api/tags，已就绪则复用（用户手动运行的 Ollama App 场景）。
    """
    st = status()
    if st.get("running"):
        return st
    path, port = _configured()
    if not path:
        # 外部运行模式：只探测，不接管
        if _health_ok(port):
            return {
                "running": True, "loading": False, "pid": None,
                "endpoint": endpoint(port), "port": port,
            }
        raise ValueError(
            "未配置 ollama 可执行文件路径，且本地探测 "
            f"{health_url(port)} 未就绪：请在 ComfyUI 设置 → MiniMaxRefDirector → "
            "API 管理器（ollama 页）配置可执行文件路径与端口，或自行启动 Ollama。"
        )
    return start(path, port, auto=True)
