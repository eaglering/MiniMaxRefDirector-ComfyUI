"""strata 进程管理器（Niko1221/Strata 本地推理引擎，OpenAI 兼容 API）。

与 lib/llama_server.py 同构的进程生命周期管理：设置面板「启动/停止」手动控制，
生成链路（lib/llm.generate_prompt_with_strata）经 ensure_running() 按需自动拉起，
空闲 IDLE_STOP_S 秒后由看门狗线程自动停止；手动启动的实例不参与空闲回收。
手动 start() 前自动卸载 ComfyUI 显存模型（与 llama-server 共用同一串行策略）。

与 llama-server 的差异：
- 用户在 API 管理器只配置启动入口 / 端口；模型文件与全部 launch 参数来自
  SPA「全局参数 → LLM 设置」的结构化选项，由 build_launch_args() 自动生成，
  用户不需要也不允许输入原始命令行参数；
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

from . import service_registry
from .proc_util import (
    build_external_command,
    terminate_pid_tree,
    terminate_process_tree,
)

log = logging.getLogger(__name__)

# 进程状态（受 _LOCK 保护；同一时刻至多一个 strata 引擎）
_LOCK = threading.Lock()
_PROC: subprocess.Popen | None = None
_PORT: int = 0
_MODEL: str = ""
_ARGS: tuple[str, ...] = ()  # 当前托管实例使用的参数，变更时重启

# 按需启停：_AUTO_STARTED=True 表示当前实例由生成链路自动拉起，空闲看门狗
# 会在其闲置超过 IDLE_STOP_S 后自动停止；手动启动的实例不参与回收。
IDLE_STOP_S = 300.0
_AUTO_STARTED: bool = False
_LAST_USE: float = 0.0
_WATCHDOG_STARTED: bool = False

DEFAULT_PORT = 8080  # strata 官方默认端口（http://localhost:8080/v1）
HEALTH_TIMEOUT_S = 600.0  # 大 MoE 模型冷启动/权重加载较慢，放宽就绪超时
START_WAIT_S = 60.0  # 启动就绪等待上限

# SPA 下拉选项白名单（防止任意参数注入；所有值都来自固定选项）
STRATA_CONTEXTS = ("32k", "64k", "128k", "256k", "512k", "1m")
STRATA_KV = ("int8", "q4_0", "k8v4", "fp16")
STRATA_PLE = ("q4", "q8")
STRATA_PARALLEL = (1, 2, 4, 8)
STRATA_VISION = ("off", "on", "cpu", "gpu")
STRATA_MTP = ("on", "off")
STRATA_TUNE = ("skip", "quick", "thorough")


def _norm_choice(value: Any, allowed: tuple[str, ...], default: str) -> str:
    v = str(value or "").strip().lower()
    return v if v in allowed else default


def _norm_int_choice(value: Any, allowed: tuple[int, ...], default: int) -> int:
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return n if n in allowed else default


def resolve_strata_file(path: str) -> str:
    """把 SPA 传来的模型文件名解析成完整路径（兼容传完整路径的旧配置）。"""
    p = (path or "").strip()
    if not p or os.path.isfile(p):
        return p
    name = os.path.basename(p)
    candidates: list[str] = []
    try:
        candidates.extend(folder_paths.get_folder_paths("llm"))
    except KeyError:
        pass
    for n in ("llm", "LLM"):
        candidates.append(os.path.join(folder_paths.models_dir, n))
    candidates.append(os.getcwd())
    for d in candidates:
        if not d:
            continue
        cand = os.path.join(d, name)
        if os.path.isfile(cand):
            return cand
    return p  # 未解析到：让 build_launch_args() 报出明确错误


def _feed_dir_from_script(script: str | None) -> str:
    """取 feed 目录：启动脚本同级目录（脚本传目录时直接用该目录）。"""
    p = str(script or "").strip().strip('"')
    if not p:
        return ""
    p = os.path.abspath(os.path.expanduser(p))
    return p if os.path.isdir(p) else os.path.dirname(p)


def build_launch_args(opts: dict[str, Any] | None, port: int, launch_script: str | None = None) -> list[str]:
    """由 SPA 全局结构化配置生成 strata launch 参数列表。

    用户在 ComfyUI 设置里只提供 path/port；模型与运行参数全部来自这里，
    且只接受白名单内的值。命令行以列表返回，Popen 不经 shell 字符串拼接。
    ``launch_script`` 为 strata.cmd 等启动脚本路径时，自动追加 ``--feed``
    指向脚本同级目录（本地离线 feed：strata-feed.json / .sig / 引擎包）。
    """
    opts = opts or {}
    model_path = resolve_strata_file(str(opts.get("strata_model_path") or ""))
    if not model_path or not os.path.isfile(model_path):
        raise ValueError(
            "请先在 SPA「全局参数 → LLM 设置 → Strata」选择模型文件（models/llm/*.strata）"
        )
    label = os.path.splitext(os.path.basename(model_path))[0]
    context = _norm_choice(opts.get("strata_context"), STRATA_CONTEXTS, "256k")
    kv = _norm_choice(opts.get("strata_kv"), STRATA_KV, "int8")
    ple = _norm_choice(opts.get("strata_ple"), STRATA_PLE, "q4")
    parallel = _norm_int_choice(opts.get("strata_parallel"), STRATA_PARALLEL, 1)
    vision = _norm_choice(opts.get("strata_vision"), STRATA_VISION, "off")
    mtp = _norm_choice(opts.get("strata_mtp"), STRATA_MTP, "on")
    tune = _norm_choice(opts.get("strata_tune"), STRATA_TUNE, "skip")
    feed_dir = _feed_dir_from_script(launch_script)
    args = [
        "launch",
        "--model-path", model_path,
        "--custom-label", label,
    ]
    if feed_dir:
        args += ["--feed", feed_dir]
    args += [
        "--context", context,
        "--kv", kv,
        "--ple", ple,
        "--parallel", str(parallel),
        "--vision", vision,
        "--mtp", mtp,
        "--tune", tune,
        "--port", str(int(port or DEFAULT_PORT)),
        # Strata 的 launch 配置名只由模型与上下文推导，两个自定义构建（如
        # Compact / Compact-v3）会同落到 compact-256k.json 并互相覆盖报错。
        # --save-preset 实际会设置 Runner.name（报错里的 --name 是错误提示），
        # 用它生成独立 launch 名，避免共用同一份 launch 配置。
        "--save-preset", f"{label}-{context}",
        "--access", "local",
        "--no-api-key",
        "--no-tui",
        "--yes",
    ]
    args += _coerce_argv(opts.get("strata_extra_args"))
    return args


def _coerce_argv(args: Any) -> list[str]:
    """兼容旧的字符串 args，同时支持新的参数列表。"""
    if isinstance(args, (list, tuple)):
        return [str(a) for a in args]
    text = str(args or "").strip()
    if not text:
        return []
    try:
        parts = shlex.split(text, posix=(os.name != "nt"))
    except ValueError:
        parts = text.split()
    if os.name == "nt":
        cleaned: list[str] = []
        for p in parts:
            if len(p) >= 2 and p[0] == p[-1] and p[0] in ("'", '"'):
                p = p[1:-1]
            cleaned.append(p)
        return cleaned
    return parts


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


_CTX_TOKENS = {
    "32k": 32768, "64k": 65536, "128k": 131072,
    "256k": 262144, "512k": 524288, "1m": 1048576,
}


def _context_tokens(value: Any) -> int:
    """把 64k / 65536 等写法统一成 token 数（解析失败返回 0）。"""
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    s = str(value or "").strip().lower()
    if not s:
        return 0
    if s in _CTX_TOKENS:
        return _CTX_TOKENS[s]
    try:
        if s.endswith("k"):
            return int(float(s[:-1]) * 1024)
        if s.endswith("m"):
            return int(float(s[:-1]) * 1024 * 1024)
        return int(s)
    except (TypeError, ValueError):
        return 0


def _configured_context() -> str:
    """读取 SPA 全局配置中的 strata_context（仅用于展示/比对）。"""
    try:
        from ..api_config import api_config_manager

        cfg = api_config_manager.load_config() or {}
        return _norm_choice(
            (cfg.get("spa_llm") or {}).get("strata_context"),
            STRATA_CONTEXTS, "",
        )
    except Exception:
        return ""


def _detect_runtime(port: int) -> tuple[str, int]:
    """读取运行中实例的模型名与实际上下文长度（不依赖插件自己的 Popen 句柄）。"""
    status, body = _http_get(f"{endpoint(port)}/v1/models", timeout=4.0)
    if status != 200 or not body:
        return "", 0
    try:
        data = json.loads(body)
        models = data.get("data") or []
        if not isinstance(models, list) or not models:
            return "", 0
        first = models[0] or {}
        model = str(first.get("id") or "")
        context = 0
        for key in ("max_model_len", "context_length", "max_context_length"):
            context = _context_tokens(first.get(key))
            if context:
                break
        if not context:
            context = _context_tokens((first.get("meta") or {}).get("n_ctx"))
        return model, context
    except (json.JSONDecodeError, AttributeError, TypeError):
        return "", 0


def _detect_model(port: int) -> str:
    """读取 /v1/models 首个模型 id 作为当前模型名（失败回落空串）。"""
    return _detect_runtime(port)[0]


def _alive(proc: subprocess.Popen | None) -> bool:
    return proc is not None and proc.poll() is None


_EXISTING_PID_CACHE: tuple[float, list[int]] = (0.0, [])


def _strata_pids_for_port(port: int) -> list[int]:
    """按端口找到 strata 进程树（launch / serve.server / 引擎 / runtime 父进程）。

    ComfyUI 重启后内存 Popen 句柄会丢失，但外部 strata 仍占着端口。旧实现只
    匹配 ``strata.py launch``，实际常见形态是 ``python -m serve.server --engine
    strata --config ... --port 8080`` + ``strata-q4-lite.exe --serve``，导致
    status 能看到“运行中”却拿不到 pid，stop 也无法回收。
    """
    if os.name != "nt" or not port:
        return []
    ps = (
        "$p=" + str(int(port)) + "; "
        "Get-CimInstance Win32_Process | Where-Object { $_.CommandLine -and ("
        "$_.CommandLine -like '*strata.py*launch*' -or "
        "$_.CommandLine -like '*serve.server*--engine*strata*' -or "
        "$_.CommandLine -like '*strata-q4-lite*--serve*' -or "
        "$_.CommandLine -like '*strata_control.runtime*--host*'"
        ") } | Select-Object ProcessId,ParentProcessId,CommandLine | ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps],
            capture_output=True, text=True, timeout=8,
        )
        rows = json.loads(r.stdout or "[]")
    except Exception:
        return []
    if isinstance(rows, dict):
        rows = [rows]
    procs: dict[int, tuple[int, str]] = {}
    for row in rows if isinstance(rows, list) else []:
        try:
            pid = int(row.get("ProcessId") or 0)
            ppid = int(row.get("ParentProcessId") or 0)
            cmd = str(row.get("CommandLine") or "")
        except Exception:
            continue
        if pid:
            procs[pid] = (ppid, cmd)
    seeds = [
        pid for pid, (_, cmd) in procs.items()
        if f"--port {port}" in cmd or f"--port={port}" in cmd
    ]
    if not seeds:
        return []
    result = set(seeds)
    # 纳入同端口进程的祖先与后代（runtime -> serve.server -> q4-lite 引擎）
    for _ in range(len(procs) + 1):
        changed = False
        for pid, (ppid, _) in procs.items():
            if pid in result:
                continue
            is_parent = ppid in result
            is_ancestor = any(
                child in result and parent == pid
                for child, (parent, _) in procs.items()
            )
            if is_parent or is_ancestor:
                result.add(pid)
                changed = True
        if not changed:
            break
    return sorted(result)


def _find_existing_pids(port: int) -> list[int]:
    """探测已在运行的 strata 进程（ComfyUI 重启后内存记录会丢失），短缓存。"""
    global _EXISTING_PID_CACHE
    now = time.monotonic()
    cached_at, cached = _EXISTING_PID_CACHE
    if cached and now - cached_at < 5.0:
        return cached
    pids = _strata_pids_for_port(port)
    _EXISTING_PID_CACHE = (now, pids)
    return pids


def status() -> dict:
    """当前状态：{running, loading, pid, endpoint, model, port}。

    running 以"进程存活且 /v1/models 就绪"为准；进程在但模型接口未就绪时附
    loading 提示（大 MoE 模型权重加载可达数分钟）。无托管进程时探测外部运行
    的 strata（桌面 App 常驻场景），就绪则返回 pid=None 的 running 状态。
    """
    with _LOCK:
        proc, port, model = _PROC, _PORT, _MODEL
    st = _status_of(proc, port, model)
    cfg_port = _configured_port()
    if not st["running"] and not st["loading"] and cfg_port:
        cfg_ctx = _configured_context()
        # 先判健康：外部 Strata 已就绪时，/v1/models 返回 200 即应复用。
        # 进程发现只用于区分“仍在下载/加载”，不能覆盖健康状态，否则会把
        # 已就绪的外部实例误报为 loading（提示词导入因此失败）。
        if _health_ok(cfg_port):
            model, ctx = _detect_runtime(cfg_port)
            # 注册表有上次拉起的 PID 且仍存活 -> 回报该 PID（重启后据此判断服务在运行）
            reg_pid = None
            info = service_registry.get(service_registry.SERVICE_STRATA)
            if info and service_registry.pid_alive(int(info.get("pid") or 0)):
                reg_pid = int(info["pid"])
            return {
                "running": True, "loading": False, "pid": reg_pid,
                "endpoint": endpoint(cfg_port),
                "model": model, "port": cfg_port,
                "context": ctx, "configured_context": cfg_ctx,
                "context_mismatch": bool(ctx and cfg_ctx and _context_tokens(cfg_ctx) != ctx),
            }
        existing = _find_existing_pids(cfg_port)
        if existing:
            return {
                "running": False, "loading": True, "pid": existing[0],
                "endpoint": endpoint(cfg_port), "model": "", "port": cfg_port,
                "context": 0, "configured_context": cfg_ctx, "context_mismatch": False,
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
    runtime_model, runtime_ctx = _detect_runtime(port) if (alive or not proc) and port else ("", 0)
    cfg_ctx = _configured_context()
    mismatch = bool(runtime_ctx and cfg_ctx and _context_tokens(cfg_ctx) != runtime_ctx)
    return {
        "running": bool(alive and healthy),
        "loading": bool(alive and not healthy),
        "pid": proc.pid if alive else None,
        "endpoint": endpoint(port) if alive else "",
        "model": runtime_model or (model if alive else ""),
        "port": port if alive else None,
        "context": runtime_ctx,
        "configured_context": cfg_ctx,
        "context_mismatch": mismatch,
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
    """终止进程树（strata.cmd 启动方式必须回收真正的引擎子进程）。"""
    terminate_process_tree(proc, timeout=timeout)


def start(
    path: str,
    port: int = DEFAULT_PORT,
    args: str | list[str] | tuple[str, ...] = "",
    timeout_s: float = HEALTH_TIMEOUT_S,
    auto: bool = False,
    unload_comfy: bool = True,
    wait_ready_s: float | None = None,
) -> dict:
    """启动 strata 引擎（已在运行时先停止旧实例——换配置必须重启进程）。

    Args:
        path: strata 可执行文件 / 启动脚本完整路径（API 管理器「strata」页配置；
            典型为 strata.cmd / strata.exe / run-*.sh 对应 bat）
        port: 引擎监听端口（默认 8080，OpenAI 兼容 API 在 /v1）
        args: 启动参数。推荐由 build_launch_args() 生成列表；字符串仅兼容旧配置。
        auto: True = 由生成链路自动拉起（参与空闲自动回收）；
            False = 用户手动启动（不回收）
        unload_comfy: 是否先卸载 ComfyUI 已加载的显存模型（自动拉起时传 False）
        timeout_s / wait_ready_s: 兼容旧签名，不再作为硬超时——就绪改为定时
            轮询直到服务启动（首次下载/加载引擎再久也不会被误杀）。

    Returns:
        就绪状态 dict（含 /v1/models 探测到的当前模型名）。

    Raises:
        ValueError: 路径未配置或不存在
        RuntimeError: 进程退出（附日志尾部）
    """
    path = (path or "").strip()
    argv = _coerce_argv(args)
    if not path:
        raise ValueError("缺少 strata 可执行文件路径：请在 API 管理器（strata 页）配置")
    if not os.path.isfile(path):
        raise ValueError(f"strata 可执行文件不存在：{path}")
    port = int(port or DEFAULT_PORT)
    arg_key = tuple(argv)

    with _LOCK:
        global _PROC, _PORT, _MODEL, _ARGS, _AUTO_STARTED
        _AUTO_STARTED = bool(auto)
        # 已在运行：换端口/换参数必须重启进程，同配置则直接复用
        if _alive(_PROC):
            if _PORT == port and _ARGS == arg_key and _health_ok(port):
                log.info("[strata] 已在运行且配置一致，复用现有实例（pid=%s）", _PROC.pid)
                return _status_of(_PROC, _PORT, _MODEL)
            log.info("[strata] 重启实例（端口或启动参数变更）")
            _terminate(_PROC)
            _PROC = None

        if unload_comfy:
            _unload_comfyui_models()

        # Windows 批处理入口（strata.cmd）交给 cmd.exe；其余可执行文件直接启动
        cmd, shell = build_external_command(path, argv)
        log_cmd = cmd if isinstance(cmd, str) else " ".join(str(x) for x in cmd[:2]) + " ..."

        log_path = _log_path()
        log.info("[strata] 启动：%s（日志：%s）", log_cmd, log_path)
        logf = open(log_path, "a", encoding="utf-8", errors="replace")
        try:
            logf.write(f"\n===== {time.strftime('%Y-%m-%d %H:%M:%S')} start (port {port}) =====\n")
            logf.flush()
            flags = 0
            if os.name == "nt":
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            _PROC = subprocess.Popen(
                cmd, shell=shell, stdout=logf, stderr=subprocess.STDOUT,
                creationflags=flags, cwd=os.path.dirname(path) or None,
            )
        finally:
            # 句柄交给子进程；父进程关闭自身副本避免 Windows 文件占用
            logf.close()
        _PORT = port
        _MODEL = ""
        _ARGS = arg_key

        # 登记 PID 到磁盘：ComfyUI 重启后据此判断服务是否仍在运行
        service_registry.register(
            service_registry.SERVICE_STRATA,
            _PROC.pid,
            port=port,
            health_url=endpoint(port) + "/v1/models",
            endpoint=endpoint(port),
        )

        # 不设硬超时：定时轮询 /v1/models 直到就绪；启动器退出后再给宽限期。
        # himo 任务据此"循环请求直到服务启动再往后执行"，首次 695MB 引擎下载/
        # 大模型冷加载再久也不会被超时误杀。
        # 启动器退出不能立刻判失败：strata.cmd 会把引擎派生为脱离 cmd.exe 的
        # 子进程，启动器可能先退出、服务稍后才监听端口。继续按 /v1/models
        # 健康探测，启动器退出后仍给一段宽限时间。
        poll_n = 0
        exit_deadline = None
        grace_s = max(30.0, float(wait_ready_s or START_WAIT_S))
        while True:
            if _health_ok(port):
                _MODEL = _detect_model(port)
                st = _status_of(_PROC, _PORT, _MODEL)
                if not st.get("running"):
                    # 启动器已退出但派生服务已就绪：按健康状态回报可用
                    runtime_model, ctx = _detect_runtime(port)
                    st.update({
                        "running": True, "loading": False, "pid": None,
                        "endpoint": endpoint(port), "port": port,
                        "model": runtime_model or _MODEL or "default", "context": ctx,
                    })
                log.info("[strata] 就绪：%s（model=%s pid=%s）",
                         endpoint(port), st.get("model") or "default", st.get("pid"))
                return st
            if _PROC.poll() is not None:
                if exit_deadline is None:
                    exit_deadline = time.monotonic() + grace_s
                    log.info("[strata] 启动器已退出，继续等待派生服务就绪（宽限 %.0fs）", grace_s)
                if time.monotonic() >= exit_deadline:
                    _PROC = None
                    service_registry.unregister(service_registry.SERVICE_STRATA)
                    raise RuntimeError(
                        f"strata 启动失败（启动器已退出且 {grace_s:.0f}s 内服务未就绪，退出码见日志）：\n{tail_log(30)}"
                    )
            poll_n += 1
            if poll_n % 15 == 0:  # 每 30s 一条进度日志
                log.info("[strata] 等待就绪中（约 %ss，可能正在下载/加载引擎）", poll_n * 2)
            time.sleep(2.0)


def stop() -> dict:
    """停止 strata 引擎并回收进程（含端口上残留的派生子进程）。"""
    global _PROC, _PORT, _MODEL, _ARGS, _EXISTING_PID_CACHE
    with _LOCK:
        proc = _PROC
        _PROC = None
        _PORT = 0
        _MODEL = ""
        _ARGS = ()
    managed = proc is not None
    if proc is not None and proc.poll() is None:
        log.info("[strata] 停止（pid=%s）", proc.pid)
        _terminate(proc)
    # strata 会派生脱离 cmd.exe 进程树的 serve.server / q4-lite / runtime，
    # taskkill /T 只覆盖当前子孙，已脱离的子进程需按端口再清一次；否则
    # status() 仍看到端口上的进程，前端要点第二次才能停干净。
    port = _configured_port()
    swept: list[int] = []
    if port:
        for _ in range(4):
            left = _strata_pids_for_port(port)
            if not left:
                break
            log.info("[strata] 回收端口 %s 上残留的进程 pid=%s", port, left)
            swept = sorted(set(swept) | set(left))
            for pid in left:
                terminate_pid_tree(pid)
            time.sleep(0.5)
    # 清掉注册表登记（本次停止后不再视为"由我启动"）
    reg_info = service_registry.get(service_registry.SERVICE_STRATA)
    if reg_info:
        service_registry.unregister(service_registry.SERVICE_STRATA)
        managed = True
    # 清掉外部 PID 探测缓存，避免 status() 紧接着读到停止前的旧状态
    _EXISTING_PID_CACHE = (0.0, [])
    stopped = managed or bool(swept)
    if not stopped:
        log.info("[strata] 无运行中的实例句柄")
    return {"running": False, "stopped": stopped, "managed": managed, "pids": swept}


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

    可执行文件路径 / 端口取 API 管理器「strata」页配置（api_config.json 的
    strata 段）；模型与运行参数取全局 spa_llm 段，由 build_launch_args()
    自动生成 launch 命令。自动拉起的实例 unload_comfy=False（不卸载
    ComfyUI 显存模型）并参与空闲自动回收。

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
        if st.get("context_mismatch"):
            st["warning"] = (
                f"运行实例上下文 {st.get('context') or '未知'} 与配置 "
                f"{st.get('configured_context') or '未知'} 不一致；已复用现有实例。"
                "128k/256k 在当前 q4_lite 引擎已知崩溃，请先用 64k 并重启引擎。"
            )
            log.warning("[strata] %s", st["warning"])
        mark_activity()
        _ensure_watchdog()
        return st
    if st.get("loading"):
        # 已在加载引擎：不设硬超时，定时轮询直到就绪
        while True:
            st = status()
            if st.get("running"):
                mark_activity()
                _ensure_watchdog()
                return st
            if not st.get("loading"):
                break
            time.sleep(1.0)
        mark_activity()
        _ensure_watchdog()
        return st

    cfg_st: dict[str, Any] = {}
    cfg_spa: dict[str, Any] = {}
    try:
        from ..api_config import api_config_manager

        loaded = api_config_manager.load_config() or {}
        cfg_st = dict(loaded.get("strata") or {})
        cfg_spa = dict(loaded.get("spa_llm") or {})
    except Exception:
        pass
    path = str(cfg_st.get("path") or "").strip()
    port = int(cfg_st.get("port") or 0) or DEFAULT_PORT
    _LAST_USE = time.monotonic()
    if not path:
        # 外部运行模式（strata 桌面 App / 手动启动）：只探测，不接管进程
        model, ctx = _detect_runtime(port)
        cfg_ctx = _configured_context()
        mismatch = bool(ctx and cfg_ctx and _context_tokens(cfg_ctx) != ctx)
        if _health_ok(port):
            log.info("[strata] 复用外部运行实例：%s（model=%s, ctx=%s）", endpoint(port), model or "default", ctx or "?")
            st = {
                "running": True, "loading": False, "pid": None,
                "endpoint": endpoint(port), "model": model, "port": port,
                "context": ctx, "configured_context": cfg_ctx,
                "context_mismatch": mismatch,
            }
            if mismatch:
                st["warning"] = (
                    f"运行实例上下文 {ctx or '未知'} 与配置 {cfg_ctx or '未知'} 不一致；"
                    "已复用现有实例，128k/256k 当前引擎已知崩溃。"
                )
                log.warning("[strata] %s", st["warning"])
            return st
        raise ValueError(
            "未配置 strata 可执行文件路径，且本地探测 "
            f"{endpoint(port)}/v1/models 未就绪：请先启动 strata（桌面 App / "
            "终端 strata launch），或在 ComfyUI 设置 → MiniMaxRefDirector → "
            "API 管理器（strata 页）配置可执行文件路径与端口"
        )
    argv = build_launch_args(cfg_spa, port, launch_script=path)
    # 生成链路不能等 10 分钟：引擎首次启动可能要下载 695MB，
    # 快速返回 loading 状态，让调用方给出明确提示，后台下载继续。
    st = start(
        path,
        port,
        argv,
        auto=True,
        unload_comfy=False,
        wait_ready_s=START_WAIT_S,
    )
    if st.get("loading"):
        mark_activity()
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
