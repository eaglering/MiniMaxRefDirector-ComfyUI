"""strata 进程管理器（Niko1221/Strata 本地推理引擎，OpenAI 兼容 API）。

与 lib/llama_server.py 同构的进程生命周期管理：设置面板「启动/停止」手动控制，
生成链路（lib/llm.generate_prompt_with_strata）经 ensure_running() 按需自动拉起，
空闲 IDLE_STOP_S 秒后由看门狗线程自动停止；手动启动的实例不参与空闲回收。
手动 start() 前自动卸载 ComfyUI 显存模型（与 llama-server 共用同一串行策略）。

与 llama-server 的差异：
- 启动命令不带模型参数——strata 引擎自行管理模型加载（交互式选择 / run 脚本），
  这里只负责拉起用户在 API 管理器「strata」页配置的可执行文件 / 启动脚本，
  并可选附加参数（args，原样拼接）；
- 健康检查用 ``GET /v1/models``（strata 无 /health）：200 = 就绪，503 = 加载中；
  就绪后读取模型列表首项作为当前模型名（无模型时回落 "default"）；
- API 端点：``http://127.0.0.1:<port>/v1/chat/completions``（OpenAI 兼容）。

线程模型与 llama_server.py 相同：start/stop 持模块锁串行化；生成调用经
lib.llm._LLM_INFER_LOCK 与全局 LLM 请求串行。
"""

from __future__ import annotations

import json
import logging
import os
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any

import folder_paths

log = logging.getLogger(__name__)

# 进程状态（受 _LOCK 保护；同一时刻至多一个 strata 引擎）
_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None
_PORT: int = 0
_MODEL: str = ""

# 按需启停：_AUTO_STARTED=True 表示当前实例由生成链路自动拉起，空闲看门狗
# 会在其闲置超过 IDLE_STOP_S 后自动停止；手动启动的实例不参与回收。
IDLE_STOP_S = 300.0
_AUTO_STARTED: bool = False
_LAST_USE: float = 0.0
_WATCHDOG_STARTED: bool = False

DEFAULT_PORT = 8080  # strata 官方默认端口（http://localhost:8080/v1）
HEALTH_TIMEOUT_S = 600.0  # 大 MoE 模型冷启动/权重加载较慢，放宽就绪超时


def _log_path() -> str:
    try:
        base = os.path.join(folder_paths.get_user_directory(), "default", "MiniMaxRefDirector")
    except Exception:
        base = os.path.join(os.path.expanduser("~"), ".minimaxrefdirector")
    os.makedirs(base, exist_ok=True)
    return os.path.join(base, "strata.log")


def endpoint(port: int | None = None) -> str:
    p = int(port or _PORT or DEFAULT_PORT)
    return f"http://127.0.0.1:{p}"


def _unload_comfyui_models() -> None:
    """卸载 ComfyUI 已加载的显存模型（串行运行的核心点；失败仅告警不阻断）。"""
    try:
        import comfy.model_management

        comfy.model_management.unload_all_models()
        log.info("[strata] 已卸载 ComfyUI 显存模型（串行运行）")
    except Exception as e:  # pragma: no cover - 独立运行/单元测试时可能不可用
        log.warning("[strata] 卸载 ComfyUI 模型失败（忽略继续）：%s", e)


def _http_get(url: str, timeout: float = 2.0) -> tuple[int, str]:
    """GET 一次，返回 (http_status, body)；连接失败时 status=0。"""
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except Exception:
        return 0, ""


def _health_ok(port: int, timeout: float = 2.0) -> bool:
    """strata 就绪判定：GET /v1/models 返回 200。"""
    status, _ = _http_get(f"{endpoint(port)}/v1/models", timeout=timeout)
    return status == 200


def _detect_model(port: int) -> str:
    """读取 /v1/models 首个模型 id 作为当前模型名（失败回落空串）。"""
    status, body = _http_get(f"{endpoint(port)}/v1/models", timeout=4.0)
    if status != 200 or not body:
        return ""
    try:
        data = json.loads(body)
        models = data.get("data") or []
        if isinstance(models, list) and models:
            return str(models[0].get("id") or "")
    except (json.JSONDecodeError, AttributeError, TypeError):
        pass
    return ""


def _alive(proc: subprocess.Popen | None) -> bool:
    return proc is not None and proc.poll() is None


def status() -> dict:
    """当前状态：{running, loading, pid, endpoint, model, port}。

    running 以"进程存活且 /v1/models 就绪"为准；进程在但模型接口未就绪时附
    loading 提示（大 MoE 模型权重加载可达数分钟）。无托管进程时探测外部运行
    的 strata（桌面 App 常驻场景），就绪则返回 pid=None 的 running 状态。
    """
    with _LOCK:
        proc, port, model = _PROC, _PORT, _MODEL
    st = _status_of(proc, port, model)
    if not st["running"] and not st["loading"]:
        cfg_port = _configured_port()
        if cfg_port and _health_ok(cfg_port):
            return {
                "running": True, "loading": False, "pid": None,
                "endpoint": endpoint(cfg_port),
                "model": _detect_model(cfg_port), "port": cfg_port,
            }
    return st


def _configured_port() -> int:
    """API 管理器「strata」页配置的端口（读取失败回落默认值 0 表示跳过探测）。"""
    try:
        from ..api_config import api_config_manager

        return int(api_config_manager.load_config().get("strata", {}).get("port") or 0) or DEFAULT_PORT
    except Exception:
        return 0


def _status_of(proc, port, model) -> dict:
    """由给定进程状态构建状态字典（无锁版本，供 start() 持锁期间共用）。

    threading.Lock 不可重入：持锁路径必须走本函数而非 status()（教训同
    llama_server.py，持锁调用 status() 会永久自锁）。
    """
    alive = _alive(proc)
    healthy = _health_ok(port) if (alive and port) else False
    return {
        "running": bool(alive and healthy),
        "loading": bool(alive and not healthy),
        "pid": proc.pid if alive else None,
        "endpoint": endpoint(port) if alive else "",
        "model": model if alive else "",
        "port": port if alive else None,
    }


def tail_log(n: int = 40) -> str:
    """读取 strata 日志尾部（启动失败排查用）。"""
    try:
        with open(_log_path(), "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
        return "".join(lines[-int(n):])
    except OSError:
        return ""


def _terminate(proc: subprocess.Popen, timeout: float = 8.0) -> None:
    """terminate → 超时 kill，尽力回收子进程。"""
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


def start(
    path: str,
    port: int = DEFAULT_PORT,
    args: str = "",
    timeout_s: float = HEALTH_TIMEOUT_S,
    auto: bool = False,
    unload_comfy: bool = True,
) -> dict:
    """启动 strata 引擎（已在运行时先停止旧实例——换端口必须重启进程）。

    Args:
        path: strata 可执行文件 / 启动脚本完整路径（API 管理器「strata」页配置；
            典型为 strata.exe / strata launch 包装脚本 / run-*.sh 对应 bat）
        port: 引擎监听端口（默认 8080，OpenAI 兼容 API 在 /v1）
        args: 附加启动参数（原样拼接在可执行文件之后）
        auto: True = 由生成链路自动拉起（参与空闲自动回收）；
            False = 用户手动启动（不回收）
        unload_comfy: 是否先卸载 ComfyUI 已加载的显存模型（自动拉起时传 False）

    Returns:
        就绪状态 dict（含 /v1/models 探测到的当前模型名）。

    Raises:
        ValueError: 路径未配置或不存在
        RuntimeError: 启动超时或进程立即退出（附日志尾部）
    """
    path = (path or "").strip()
    args = (args or "").strip()
    if not path:
        raise ValueError("缺少 strata 可执行文件路径：请在 API 管理器（strata 页）配置")
    if not os.path.isfile(path):
        raise ValueError(f"strata 可执行文件不存在：{path}")
    port = int(port or DEFAULT_PORT)

    with _LOCK:
        global _PROC, _PORT, _MODEL, _AUTO_STARTED
        _AUTO_STARTED = bool(auto)
        # 已在运行：换端口必须重启进程，同端口则直接复用
        if _alive(_PROC):
            if _PORT == port and _health_ok(port):
                log.info("[strata] 已在运行且端口一致，复用现有实例（pid=%s）", _PROC.pid)
                return _status_of(_PROC, _PORT, _MODEL)
            log.info("[strata] 重启实例（端口配置变更）")
            _terminate(_PROC)
            _PROC = None

        if unload_comfy:
            _unload_comfyui_models()

        # 启动命令：<path> [args...]；模型由 strata 自行管理，不在此传模型参数
        cmd = [path] + (shlex.split(args, posix=(os.name != "nt")) if args else [])

        log_path = _log_path()
        log.info("[strata] 启动：%s（日志：%s）", " ".join(cmd[:2]) + " ...", log_path)
        logf = open(log_path, "a", encoding="utf-8", errors="replace")
        try:
            logf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start (port {port}) =====\n")
            logf.flush()
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _PROC = subprocess.Popen(
                cmd, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=flags, cwd=os.path.dirname(path) or None,
            )
        finally:
            # 句柄交给子进程；父进程关闭自身副本避免 Windows 文件占用
            logf.close()
        _PORT = port
        _MODEL = ""

        # /v1/models 轮询就绪；进程提前退出立即报错
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if _PROC.poll() is not None:
                _PROC = None
                raise RuntimeError(
                    f"strata 启动失败（进程立即退出，退出码见日志）：\n{tail_log(30)}"
                )
            if _health_ok(port):
                _MODEL = _detect_model(port)
                log.info(
                    "[strata] 就绪：%s（model=%s pid=%s）",
                    endpoint(port), _MODEL or "default", _PROC.pid,
                )
                return _status_of(_PROC, _PORT, _MODEL)
            time.sleep(2.0)
        # 超时：回收进程
        _terminate(_PROC)
        _PROC = None
        raise RuntimeError(
            f"strata 启动超时（{int(timeout_s)}s 内 /v1/models 未就绪）：\n{tail_log(30)}"
        )


def stop() -> dict:
    """停止 strata 引擎并回收进程。"""
    with _LOCK:
        global _PROC, _PORT, _MODEL
        proc = _PROC
        _PROC = None
        _PORT = 0
        _MODEL = ""
    if proc is not None and proc.poll() is None:
        log.info("[strata] 停止（pid=%s）", proc.pid)
        _terminate(proc)
    elif proc is None:
        # 兜底：ComfyUI 重启后句柄丢失，但旧 strata 进程可能仍在
        log.info("[strata] 无运行中的实例句柄")
    return {"running": False, "stopped": proc is not None}


def mark_activity() -> None:
    """记录一次生成调用（刷新空闲计时）。"""
    global _LAST_USE
    _LAST_USE = time.monotonic()


def _idle_watchdog() -> None:
    """空闲回收看门狗：自动拉起的实例闲置超过 IDLE_STOP_S 后自动停止。

    手动启动的实例（_AUTO_STARTED=False）不受影响；每 15s 检查一次，
    进程自行退出或被用户手动停止时自然退出循环。
    """
    global _AUTO_STARTED
    while True:
        time.sleep(15.0)
        with _LOCK:
            alive = _alive(_PROC)
            auto = _AUTO_STARTED
        if not alive:
            _AUTO_STARTED = False
            continue
        if not auto:
            continue
        idle = time.monotonic() - _LAST_USE
        if _LAST_USE <= 0.0:
            idle = 0.0  # 刚拉起还未使用，不回收
        if idle >= IDLE_STOP_S:
            with _LOCK:
                proc = _PROC
            pid = str(proc.pid) if proc is not None else ""
            log.info("[strata] 空闲 %ds，自动停止（pid=%s）", int(idle), pid)
            stop()
            _AUTO_STARTED = False


def _ensure_watchdog() -> None:
    global _WATCHDOG_STARTED
    if not _WATCHDOG_STARTED:
        _WATCHDOG_STARTED = True
        threading.Thread(
            target=_idle_watchdog, name="mrd-strata-idle", daemon=True
        ).start()


def ensure_running() -> dict:
    """按需拉起 strata 引擎（生成链路专用；已运行/加载中则直接复用）。

    可执行文件路径 / 端口 / 附加参数取 API 管理器「strata」页配置
    （api_config.json 的 strata 段）。自动拉起的实例 unload_comfy=False
    （不卸载 ComfyUI 显存模型）并参与空闲自动回收。

    未配置路径时按「外部运行」处理：直接探测 <port>/v1/models，已就绪则复用
    （strata 桌面 App 常驻场景，插件不接管进程生命周期）。

    Returns:
        status() 形态的状态 dict（running=True 表示可用）。

    Raises:
        ValueError/RuntimeError: 未配置路径且外部服务未就绪 / 启动失败（附日志尾部）。
    """
    global _LAST_USE
    st = status()
    if st.get("running"):
        mark_activity()
        _ensure_watchdog()
        return st
    if st.get("loading"):
        # 已在加载中：等待就绪，避免 start() 误判"端口变更"而重启
        deadline = time.monotonic() + HEALTH_TIMEOUT_S
        while time.monotonic() < deadline:
            st = status()
            if st.get("running"):
                mark_activity()
                _ensure_watchdog()
                return st
            if not st.get("loading"):
                break
            time.sleep(1.0)
        raise RuntimeError(
            "strata 正在加载模型，稍后重试；或直接访问 "
            + str(st.get("endpoint") or "")
        )

    cfg_st: dict[str, Any] = {}
    try:
        from ..api_config import api_config_manager

        cfg_st = dict(api_config_manager.load_config().get("strata") or {})
    except Exception:
        pass
    path = str(cfg_st.get("path") or "").strip()
    port = int(cfg_st.get("port") or 0) or DEFAULT_PORT
    _LAST_USE = time.monotonic()
    if not path:
        # 外部运行模式（strata 桌面 App / 手动启动）：只探测，不接管进程
        model = _detect_model(port)
        if _health_ok(port):
            log.info("[strata] 复用外部运行实例：%s（model=%s）", endpoint(port), model or "default")
            return {
                "running": True, "loading": False, "pid": None,
                "endpoint": endpoint(port), "model": model, "port": port,
            }
        raise ValueError(
            "未配置 strata 可执行文件路径，且本地探测 "
            f"{endpoint(port)}/v1/models 未就绪：请先启动 strata（桌面 App / "
            "终端 strata launch），或在 ComfyUI 设置 → MiniMaxRefDirector → "
            "API 管理器（strata 页）配置可执行文件路径与端口"
        )
    st = start(
        path,
        port,
        str(cfg_st.get("args") or ""),
        auto=True,
        unload_comfy=False,
    )
    _ensure_watchdog()
    return st


def unload_strata() -> None:
    """确保 strata 已停止（释放其显存/内存占用；与进行中的推理互斥由调用方保证）。"""
    try:
        st = status()
        if st.get("running") or st.get("loading"):
            stop()
            log.info("[llm] strata 已停止")
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[llm] stop strata failed: %s", e)
