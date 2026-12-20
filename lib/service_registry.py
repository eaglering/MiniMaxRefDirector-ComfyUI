"""本地 LLM 服务 PID 持久化注册表。

记录由本插件启动的本地服务进程（llama-server / strata / ollama）的 PID 到磁盘，
解决 ComfyUI 重启后内存 Popen 句柄丢失、无法判断"服务是否由我启动/是否仍在运行"
的问题。约定：

- 只有"由本插件拉起"的服务才登记 PID（外部手动启动的 Ollama App / Strata 桌面版
  不登记，也不应被本插件关闭）；
- 启动时登记 PID + 端口 + 就绪探测 URL，停止时按 PID 回收整棵进程树并注销；
- 下次启动（ComfyUI 重启）时用 PID 判断服务是否仍在运行：PID 存活 + 健康检查
  通过 = 复用；PID 已退出 = 视为未运行并清理登记；
- 退出 / 工作流采样前集中关闭"所有已登记服务"（含 ollama，当前旧逻辑只关
  LLM 设置里的 llama-server / strata）。

PID 存活判定跨平台：Windows 用 tasklist 查询，POSIX 用 os.kill(pid, 0)。
注册表文件：user/default/MiniMaxRefDirector/service_pids.json
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import folder_paths

from .proc_util import terminate_pid_tree

log = logging.getLogger(__name__)

# 受 _LOCK 保护：同一时刻只有一个线程读写注册表
_LOCK = threading.RLock()

# 已登记服务之间互相知道对方"由我启动"，用于停止全部
SERVICE_LLAMA = "llama-server"
SERVICE_STRATA = "strata"
SERVICE_OLLAMA = "ollama"


def _registry_path() -> str:
    try:
        base = os.path.join(folder_paths.get_user_directory(), "default", "MiniMaxRefDirector")
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".minimaxrefdirector")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "service_pids.json")


def _load_unlocked() -> dict[str, dict[str, Any]]:
    path = _registry_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if isinstance(v, dict)}
    except FileNotFoundError:
        pass
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[service_registry] 读取注册表失败（忽略）：%s", e)
    return {}


def _save_unlocked(data: dict[str, dict[str, Any]]) -> None:
    path = _registry_path()
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[service_registry] 写入注册表失败（忽略）：%s", e)
        try:
            os.remove(tmp)
        except OSError:
            pass


def pid_alive(pid: int) -> bool:
    """判断 PID 是否仍对应一个存活进程（跨平台，不发送任何信号）。"""
    pid = int(pid or 0)
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
                capture_output=True, text=True, timeout=6,
            )
            # 无匹配进程时输出为空或 "INFO: No tasks are running..."
            return f'"{pid}"' in (r.stdout or "")
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True  # 进程存在但无权限探测 = 仍存活
    except ProcessLookupError:
        return False
    except Exception:
        return False


def health_ok(url: str, timeout: float = 2.0) -> bool:
    """健康检查：200/2xx/404 视为服务存活（部分服务无专用 health 端点）。"""
    if not url:
        return False
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 500
    except urllib.error.HTTPError as e:
        return 400 <= e.code < 500  # 4xx 说明端口上有服务在监听
    except Exception:
        return False


def register(
    service: str,
    pid: int,
    port: int = 0,
    health_url: str = "",
    endpoint: str = "",
    **extra: Any,
) -> None:
    """登记（或覆盖）一个由本插件启动的服务进程。"""
    with _LOCK:
        data = _load_unlocked()
        data[service] = {
            "pid": int(pid or 0),
            "port": int(port or 0),
            "health_url": str(health_url or ""),
            "endpoint": str(endpoint or ""),
            "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            **extra,
        }
        _save_unlocked(data)
    log.info("[service_registry] 登记 %s pid=%s port=%s", service, pid, port)


def unregister(service: str) -> None:
    """注销一个服务登记（停止后调用）。"""
    with _LOCK:
        data = _load_unlocked()
        if service in data:
            data.pop(service, None)
            _save_unlocked(data)


def get(service: str) -> dict[str, Any] | None:
    """读取一个服务的登记信息。"""
    with _LOCK:
        return _load_unlocked().get(service)


def all_services() -> dict[str, dict[str, Any]]:
    with _LOCK:
        return _load_unlocked()


def is_running(service: str, health_timeout: float = 2.0) -> bool:
    """PID 存活且健康检查通过 = 服务仍在运行（供重启后判断复用）。"""
    info = get(service)
    if not info:
        return False
    pid = int(info.get("pid") or 0)
    if not pid_alive(pid):
        # PID 已退出：清理陈旧登记
        unregister(service)
        return False
    url = str(info.get("health_url") or "")
    if url:
        return health_ok(url, timeout=health_timeout)
    return True  # 无健康 URL 时以 PID 存活为准


def running_pids() -> dict[str, int]:
    """返回当前登记且 PID 存活的服务 -> pid。"""
    out: dict[str, int] = {}
    for name, info in all_services().items():
        pid = int(info.get("pid") or 0)
        if pid_alive(pid):
            out[name] = pid
    return out


def stop_service(service: str) -> bool:
    """按登记 PID 终止一个服务进程树并注销。返回是否确实终止了进程。"""
    info = get(service)
    if not info:
        return False
    pid = int(info.get("pid") or 0)
    stopped = pid_alive(pid)
    if stopped:
        log.info("[service_registry] 停止 %s（pid=%s）", service, pid)
        terminate_pid_tree(pid)
    unregister(service)
    return stopped


def stop_all() -> dict[str, Any]:
    """关闭全部已登记服务（含 ollama），返回停止结果。

    仅关闭"由本插件拉起"的服务——外部手动运行的 Ollama App / Strata 桌面版
    从未登记，不受影响。
    """
    data = all_services()
    stopped: dict[str, int] = {}
    skipped: list[str] = []
    for service, info in data.items():
        pid = int(info.get("pid") or 0)
        if pid_alive(pid):
            log.info("[service_registry] 退出清理：停止 %s（pid=%s）", service, pid)
            terminate_pid_tree(pid)
            stopped[service] = pid
        else:
            skipped.append(service)
    with _LOCK:
        # 只清除本次处理的登记，避免并发新登记被误删
        current = _load_unlocked()
        for service in data:
            current.pop(service, None)
        _save_unlocked(current)
    return {"stopped": stopped, "skipped": skipped}
