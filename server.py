"""MiniMaxRefDirector server routes for the Settings API config panel."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import threading
import time
import traceback
import uuid

import folder_paths
from aiohttp import web

from .lib.image import load_image_tensor
from .lib.llm import (
    generate_prompt_with_api,
    generate_prompt_with_ollama,
    generate_prompt_with_strata,
)
from .lib.prompt import generate_h3_prompt, image_analysis
from server import PromptServer

from .api_config import api_config_manager

API_PREFIX = "/minimax_ref/api"

log = logging.getLogger(__name__)


async def _await_llm_work(fn, *args, **kwargs):
    """把同步 LLM 工作丢到默认线程池执行并等待结果。

    LLM 生成（本地 llama-cpp 推理 / 云 API / Ollama 的同步 HTTP 阻塞，最长可达
    数分钟）若直接在 aiohttp handler 里调用会冻结整个事件循环：前端轮询、
    /interrupt、取消、ws 进度推送全部停摆。挪到线程后事件循环保持响应；
    同时刻多个请求只放一个进线程（lib.llm._LLM_INFER_LOCK 排队），其余在
    线程池等待，不再并发抢共享 llama 模型与显存。
    """
    return await asyncio.to_thread(fn, *args, **kwargs)


# --- 惰性路由注册 ---
# `PromptServer.instance` 要到 ComfyUI 真正构造 PromptServer() 后才被赋值。
# 本模块可能在 instance 就绪之前被导入（例如被其他自定义节点提前 import），
# 若在模块顶层直接 `@PromptServer.instance.routes.get(...)` 会抛
# AttributeError 导致整个插件加载失败。这里用一个代理收集所有路由，待
# PromptServer.instance 可用时再统一注册（见模块末尾 _flush_routes()）。
class _LazyRoutes:
    _pending: list = []

    def get(self, path, **kwargs):
        return self._decorate("get", path, kwargs)

    def post(self, path, **kwargs):
        return self._decorate("post", path, kwargs)

    def _decorate(self, method, path, kwargs):
        def wrapper(func):
            self._pending.append((method, path, kwargs, func))
            return func
        return wrapper

    @classmethod
    def flush(cls):
        if not cls._pending:
            return
        ps = getattr(PromptServer, "instance", None)
        if ps is None or getattr(ps, "routes", None) is None:
            return  # 尚未就绪，保持 pending，待后续再次尝试
        table = ps.routes
        for method, path, kwargs, func in cls._pending:
            getattr(table, method)(path, **kwargs)(func)
        cls._pending = []


_routes = _LazyRoutes()

# --- 开发期扩展资源缓存失效 ---
# ComfyUI 对 /extensions/ 静态资源可能带 ETag / 启发式缓存，改 JS/CSS 后浏览器
# 仍可能使用旧模块，导致新增样式/逻辑不生效。这里对本节点的 web 资源强制
# Cache-Control: no-store，改文件后刷新页面即拉取最新模块。
_WEB_PREFIX = "/extensions/MiniMaxRefDirector-ComfyUI/"


@web.middleware
async def no_cache_extension_assets(request: web.Request, handler):
    response = await handler(request)
    if request.path.startswith(_WEB_PREFIX) and (
        request.path.endswith(".js") or request.path.endswith(".css")
    ):
        response.headers["Cache-Control"] = "no-store"
    return response


try:
    _app = PromptServer.instance.app
    if no_cache_extension_assets not in _app.middlewares:
        _app.middlewares.append(no_cache_extension_assets)
except Exception:
    # 极少数 ComfyUI 版本 app 已 freeze / middlewares 不可变时忽略，不影响功能
    pass


def _resolve_llm_file(name: str) -> str:
    """Resolve a GGUF model name (from the subject node dropdown) to a full path
    under the registered 'llm' model folders. Absolute paths pass through."""
    if not name or name == "None":
        return ""
    if os.path.isabs(name) or os.sep in name:
        return name
    try:
        dirs = folder_paths.get_folder_paths("llm")
    except KeyError:
        dirs = []
    for d in dirs:
        p = os.path.join(d, name)
        if os.path.isfile(p):
            return p
    return os.path.join(folder_paths.models_dir, "llm", name)


@_routes.get(f"{API_PREFIX}/view_image")
async def view_image_inline(request: web.Request) -> web.Response:
    """与 ComfyUI 官方 /view 等价，但强制 Content-Disposition: inline。

    官方 /view 对输出图只返回裸 ``filename="..."``（无 inline 前缀），
    浏览器按 RFC 6266 缺省视作 attachment，导致右键“在新标签页中打开
    图片”变成下载而非显示。本端点供插件内图片预览 URL 使用。
    """
    filename = request.query.get("filename", "")
    subfolder = (request.query.get("subfolder", "") or "").replace("\\", "/").strip("/")
    type_ = request.query.get("type", "output")
    if not filename:
        return web.Response(status=400)
    if type_ == "input":
        base_dir = folder_paths.get_input_directory()
    elif type_ == "temp":
        base_dir = folder_paths.get_temp_directory()
    else:
        base_dir = folder_paths.get_output_directory()
    target = os.path.abspath(os.path.join(base_dir, subfolder, os.path.basename(filename)))
    # 防目录穿越：target 必须位于 base_dir 之内
    try:
        if os.path.commonpath([target, os.path.abspath(base_dir)]) != os.path.abspath(base_dir):
            return web.Response(status=403)
    except ValueError:
        return web.Response(status=403)
    if not os.path.isfile(target):
        return web.Response(status=404)
    import mimetypes
    content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
    safe_name = filename.replace("\\", "\\\\").replace('"', '\\"')
    return web.FileResponse(
        target,
        headers={
            "Content-Type": content_type,
            "Content-Disposition": f'inline; filename="{safe_name}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


@_routes.get(f"{API_PREFIX}/config")
async def get_api_config(request: web.Request) -> web.Response:
    """Return the full API configuration (API keys are returned as-is to the owner)."""
    try:
        config = api_config_manager.load_config()
        return web.json_response({"success": True, "config": config})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()


@_routes.post(f"{API_PREFIX}/config")
async def save_api_config(request: web.Request) -> web.Response:
    """Persist the full API configuration from the Settings panel."""
    try:
        body = await request.read()
        if not body:
            # 页面刷新/关闭时被中断的在途保存请求会以空 body 到达，干净拒绝即可
            return web.json_response(
                {"success": False, "error": "empty request body"}, status=400)
        try:
            data = json.loads(body)
        except ValueError:
            return web.json_response(
                {"success": False, "error": "invalid JSON body"}, status=400)
        config = (data.get("config") if isinstance(data, dict) else None) or {}
        api_config_manager.save_config(config)
        return web.json_response({"success": True})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()


@_routes.post(f"{API_PREFIX}/llm/unload")
async def unload_llama_models_api(request: web.Request) -> web.Response:
    """Stop the external llama-server to free its VRAM (legacy endpoint kept for compat).

    旧语义为卸载进程内 llama-cpp 模型；llama-server 模式下模型在外部进程，
    此端点即「停止 llama-server」（与 /llm/llama_server/stop 等效）。
    """
    try:
        from .lib.llm import unload_llama_models as _unload

        # 停止走线程池（模块锁内执行，排队等待进行中的推理结束）
        await asyncio.to_thread(_unload)
        return web.json_response({"success": True, "unloaded": True})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# ---------------- llama-server 进程管理（设置面板手动启停） ----------------

@_routes.post(f"{API_PREFIX}/llm/llama_server/start")
async def llama_server_start_api(request: web.Request) -> web.Response:
    """启动 llama-server（先卸载 ComfyUI 显存模型，再拉起外部进程并轮询就绪）。"""
    try:
        data = await request.json()
        from .lib.llama_server import DEFAULT_PORT, normalize_llama_options, start

        # 路径 / 端口来自 API 管理器；模型与运行参数来自 SPA 全局 LLM 设置
        cfg_ls: dict = {}
        cfg_spa: dict = {}
        try:
            loaded = api_config_manager.load_config() or {}
            cfg_ls = dict(loaded.get("llama_server") or {})
            cfg_spa = dict(loaded.get("spa_llm") or {})
        except Exception:
            pass
        raw_config = data.get("config") if isinstance(data.get("config"), dict) else {}
        merged = {**cfg_spa, **raw_config}
        path = str(data.get("path") or "").strip() or str(cfg_ls.get("path") or "").strip()
        port = int(data.get("port") or 0) or int(cfg_ls.get("port") or 0) or DEFAULT_PORT
        gguf = str(data.get("gguf_path") or merged.get("gguf_path") or "").strip()
        mmproj = str(data.get("mmproj_path") or merged.get("mmproj_path") or "").strip()
        ctx, ngl, threads = normalize_llama_options(merged)
        st = await asyncio.to_thread(
            start, path, gguf, mmproj, port, ctx, ngl, threads, merged.get("llama_extra_args", ""),
        )
        return web.json_response({"success": True, **st})
    except (ValueError, RuntimeError) as e:
        return web.json_response({"success": False, "error": str(e)}, status=400)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/llm/llama_server/stop")
async def llama_server_stop_api(request: web.Request) -> web.Response:
    """停止 llama-server 并回收进程。"""
    try:
        from .lib.llama_server import stop

        st = await asyncio.to_thread(stop)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/llama_server/status")
async def llama_server_status_api(request: web.Request) -> web.Response:
    """llama-server 当前状态（running/loading/pid/endpoint/model）。

    status() 内含同步 /health 探测（最长 2s）与 _LOCK 竞争，必须放线程池，
    否则前端 2s 轮询会阻塞事件循环。
    """
    try:
        from .lib.llama_server import status

        st = await asyncio.to_thread(status)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/llama_server/log")
async def llama_server_log_api(request: web.Request) -> web.Response:
    """llama-server 日志尾部（启动失败排查）。"""
    try:
        from .lib.llama_server import tail_log

        n = int(request.query.get("lines", "60"))
        return web.json_response({"success": True, "log": tail_log(n)})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# ---------------- strata 进程管理（设置面板手动启停；同 llama-server 架构） ----------------

@_routes.post(f"{API_PREFIX}/llm/strata/start")
async def strata_start_api(request: web.Request) -> web.Response:
    """启动 strata 引擎（先卸载 ComfyUI 显存模型，再拉起进程并轮询 /v1/models 就绪）。"""
    try:
        data = await request.json()
        from .lib.strata_server import DEFAULT_PORT, START_WAIT_S, build_launch_args, start

        # 路径 / 端口来自 API 管理器；模型与运行参数来自 SPA 全局 LLM 设置
        cfg_st: dict = {}
        cfg_spa: dict = {}
        try:
            loaded = api_config_manager.load_config() or {}
            cfg_st = dict(loaded.get("strata") or {})
            cfg_spa = dict(loaded.get("spa_llm") or {})
        except Exception:
            pass
        path = str(data.get("path") or "").strip() or str(cfg_st.get("path") or "").strip()
        port = int(data.get("port") or 0) or int(cfg_st.get("port") or 0) or DEFAULT_PORT
        raw_config = data.get("config") if isinstance(data.get("config"), dict) else {}
        merged = {**cfg_spa, **raw_config}
        legacy_args = str(data.get("args") or "").strip()
        # 新版 SPA 传 config：始终由结构化配置生成 launch 命令；
        # 旧调用方仍可传裸 args 字符串（仅在没有 config 时生效）。
        argv = build_launch_args(merged, port, launch_script=path) if (raw_config or not legacy_args) else legacy_args
        st = await asyncio.to_thread(start, path, port, argv, wait_ready_s=START_WAIT_S)
        return web.json_response({"success": True, **st})
    except (ValueError, RuntimeError) as e:
        return web.json_response({"success": False, "error": str(e)}, status=400)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/llm/strata/stop")
async def strata_stop_api(request: web.Request) -> web.Response:
    """停止 strata 引擎并回收进程（含当前端口上的外部 strata 进程树）。"""
    try:
        from .lib.strata_server import stop

        st = await asyncio.to_thread(stop)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/strata/status")
async def strata_status_api(request: web.Request) -> web.Response:
    """strata 当前状态（running/loading/pid/endpoint/model/port）。

    status() 内含同步 /v1/models 探测（最长数秒）与 _LOCK 竞争，必须放线程池，
    否则前端轮询会阻塞事件循环。
    """
    try:
        from .lib.strata_server import status

        st = await asyncio.to_thread(status)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/strata/log")
async def strata_log_api(request: web.Request) -> web.Response:
    """strata 日志尾部（启动失败排查）。"""
    try:
        from .lib.strata_server import tail_log

        n = int(request.query.get("lines", "60"))
        return web.json_response({"success": True, "log": tail_log(n)})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# ---------------- ollama 进程管理（配置路径后按需拉起 / 手动启停） ----------------

@_routes.post(f"{API_PREFIX}/llm/ollama/start")
async def ollama_start_api(request: web.Request) -> web.Response:
    """启动 ollama serve（配置路径/端口，定时轮询 /api/tags 直到就绪，无硬超时）。"""
    try:
        data = await request.json()
        from .lib.ollama_server import DEFAULT_PORT, start

        cfg = {}
        try:
            cfg = dict((api_config_manager.load_config() or {}).get("ollama") or {})
        except Exception:
            pass
        path = str(data.get("path") or "").strip() or str(cfg.get("path") or "").strip()
        port = int(data.get("port") or 0) or int(cfg.get("port") or 0) or DEFAULT_PORT
        st = await asyncio.to_thread(start, path, port)
        return web.json_response({"success": True, **st})
    except (ValueError, RuntimeError) as e:
        return web.json_response({"success": False, "error": str(e)}, status=400)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/llm/ollama/stop")
async def ollama_stop_api(request: web.Request) -> web.Response:
    """停止 ollama 并回收进程树、注销 PID 登记。"""
    try:
        from .lib.ollama_server import stop

        st = await asyncio.to_thread(stop)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/ollama/status")
async def ollama_status_api(request: web.Request) -> web.Response:
    """ollama 当前状态（running/loading/pid/endpoint/port）。"""
    try:
        from .lib.ollama_server import status

        st = await asyncio.to_thread(status)
        return web.json_response({"success": True, **st})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/llm/ollama/log")
async def ollama_log_api(request: web.Request) -> web.Response:
    """ollama 日志尾部（启动失败排查）。"""
    try:
        from .lib.ollama_server import tail_log

        n = int(request.query.get("lines", "60"))
        return web.json_response({"success": True, "log": tail_log(n)})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/llm/services/stop_all")
async def stop_all_services_api(request: web.Request) -> web.Response:
    """主动关闭全部已登记启动的本地 LLM 服务（llama-server / strata / ollama）。"""
    try:
        from .lib.llm import stop_all_started_services

        result = await asyncio.to_thread(stop_all_started_services)
        return web.json_response({"success": True, "result": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()

@_routes.post(f"{API_PREFIX}/llm/generate_image_analysis")
async def generate_image_analysis_api(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        image_path = data.get("image_path", "")
        prompt = data.get("prompt", "")
        vlm_mode = data.get("vlm_mode", "llama-cpp")
        if vlm_mode == "llama-server":
            vlm_mode = "llama-cpp"  # 新模式名归一化（内部值保留 llama-cpp 兼容旧存档）
        gguf_path = data.get("gguf_path", "")
        mmproj_path = data.get("mmproj_path", "")
        seed = data.get("seed", 42)
        if not prompt:
            return web.json_response({"success": False, "error": "prompt is required"}, status=400)
        if vlm_mode == "llama-cpp":
            # llama-server 模式：模型由外部服务进程加载（设置面板启动时指定），
            # 不再要求请求带 gguf/mmproj；未启动时由 generate_prompt_with_llama
            # 返回带设置面板指引的错误
            work = lambda: image_analysis(gguf_path, mmproj_path, prompt, image_path, seed)
        elif vlm_mode == "strata":
            # strata 模式：模型由 strata 引擎管理（OpenAI 兼容 API），
            # 未运行时由 generate_prompt_with_strata 按需拉起/探测外部实例
            def work():
                image = load_image_tensor(image_path) if image_path else None
                text = generate_prompt_with_strata(
                    image=image, prompt=prompt, seed=seed,
                )
                return {"detailed_description": text}
        elif vlm_mode == "ollama":
            model = data.get("ollama_model", "")
            base_url = data.get("ollama_base_url", "")
            api_key = data.get("api_key", "")

            def work():
                image = load_image_tensor(image_path) if image_path else None
                text = generate_prompt_with_ollama(
                    image=image, prompt=prompt, model=model,
                    base_url=base_url, api_key=api_key, seed=seed,
                )
                return {"detailed_description": text}
        elif vlm_mode in ("deepseek-proxy", "doubao-proxy", "qianwen-proxy", "qwen-proxy"):
            # 网页会话无法传图，图片分析不支持任何网页代理模式（必须在 api 兜底分支之前）
            return web.json_response(
                {"success": False,
                 "error": f"{vlm_mode} 不支持图片分析（网页会话无法传图）：请改用 api / ollama / llama-server 模式"},
                status=400,
            )
        else:
            provider = data.get("provider", "GLM")
            api_key = data.get("api_key", "")

            def work():
                image = load_image_tensor(image_path) if image_path else None
                text = generate_prompt_with_api(
                    image=image, prompt=prompt, provider=provider,
                    api_key=api_key, seed=seed,
                )
                return {"detailed_description": text}
        prompt_data = await _await_llm_work(work)
        return web.json_response({"success": True, "prompt_data": prompt_data})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()

@_routes.post(f"{API_PREFIX}/llm/generate_prompt_json")
async def generate_prompt_json_api(request: web.Request) -> web.Response:
    try:
        data = await request.json()
        prompt = data.get("prompt", "")
        image_path = data.get("image_path", "")
        vlm_mode = data.get("vlm_mode", "llama-cpp")
        if vlm_mode == "llama-server":
            vlm_mode = "llama-cpp"  # 新模式名归一化（内部值保留 llama-cpp 兼容旧存档）
        seed = data.get("seed", 42)
        # lang：未显式传参时 "auto" = 跟随输入语言（中文输入→中文输出），
        # 与网页通道的语言跟随策略一致，避免旧调用方静默拿到英文模板
        lang = data.get("lang") or "auto"
        # 技能注入：优先用调用方已渲染好的 skill_notes（前端经 /spa/skill_notes 取），
        # 否则按 selections（{类别名: [技能 key]}，类别名 = skill_categories.name）
        # 在服务端按 DB render_mode 现渲染。
        skill_notes = str(data.get("skill_notes") or "")
        selections = data.get("selections")
        if not isinstance(selections, dict):
            selections = None
        try:
            duration_seconds = float(data.get("duration_seconds") or 0)
        except (TypeError, ValueError):
            duration_seconds = 0.0
        options = {
            "gguf_path": data.get("gguf_path", ""),
            "mmproj_path": data.get("mmproj_path", ""),
            "provider": data.get("provider", "GLM"),
            "api_key": data.get("api_key", ""),
            "ollama_model": data.get("ollama_model", ""),
            "ollama_base_url": data.get("ollama_base_url", ""),
            "strata_model": data.get("strata_model", ""),
        }
        if not prompt:
            return web.json_response({"success": False, "error": "prompt is required"}, status=400)
        if vlm_mode == "llama-cpp":
            # llama-server 模式：模型由外部服务进程加载（设置面板启动时指定），
            # 请求无需 gguf/mmproj；未启动时由 generate_prompt_with_llama
            # 返回带设置面板指引的错误
            pass
        elif vlm_mode == "api":
            if not options["provider"]:
                return web.json_response({"success": False, "error": "provider is required"}, status=400)
            # api_key 允许为空：generate_prompt_with_api 会回落 API 管理器配置 / 环境变量
        elif vlm_mode == "ollama":
            # model / base_url 允许为空：generate_prompt_with_ollama 会回落
            # API 管理器 ollama 服务配置 / 内置默认值（http://localhost:11434）
            pass
        elif vlm_mode in ("deepseek-proxy", "doubao-proxy", "qianwen-proxy", "qwen-proxy"):
            # 经浏览器扩展 WS 桥接调用对应站点网页会话（纯文本，不支持传图）
            if image_path:
                return web.json_response(
                    {"success": False,
                     "error": f"{vlm_mode} 不支持参考图（网页会话无法传图）：请改用 api / ollama / llama-server，或移除参考图"},
                    status=400,
                )
        work = lambda: generate_h3_prompt(
            prompt=prompt, image_path=image_path, seed=seed,
            vlm_mode=vlm_mode, options=options,
            duration_seconds=duration_seconds, lang=lang,
            skill_notes=skill_notes, selections=selections,
        )
        json_data = await _await_llm_work(work)
        return web.json_response({"success": True, "json_data": json_data})
    except RuntimeError as e:
        # 模型输出解析失败等可预期错误 → 400 + 友好文案（含原文摘录），便于前端展示
        return web.json_response({"success": False, "error": str(e)}, status=400)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/llm/generate_text")
async def generate_text_api(request: web.Request) -> web.Response:
    """纯文本生成（技能文档「生成提示词」等场景，无 JSON 约束）。

    body: {prompt, system?, image_path?, seed?, vlm_mode, options{...}}
    网页代理（*-proxy）同样支持：拼 system+prompt 后走网页会话单轮。
    返回 {success, text}。
    """
    try:
        from .lib.prompt import generate_text
        data = await request.json()
        prompt = str(data.get("prompt") or "")
        system = str(data.get("system") or "")
        image_path = str(data.get("image_path") or "")
        seed = data.get("seed", 42)
        vlm_mode = str(data.get("vlm_mode") or "llama-cpp")
        if vlm_mode == "llama-server":
            vlm_mode = "llama-cpp"  # 新模式名归一化
        # 兼容两种调用方式：
        # - /llm/generate_prompt_json 风格的扁平字段（SPA generateText 当前用法）
        # - 显式 {"options": {...}} 嵌套字段
        raw_options = data.get("options") if isinstance(data.get("options"), dict) else {}
        option_keys = (
            "gguf_path", "mmproj_path", "provider", "api_key",
            "ollama_model", "ollama_base_url", "strata_model", "max_tokens",
        )
        options = {
            k: str(data.get(k) or raw_options.get(k) or "").strip()
            for k in option_keys
        }
        # 全局 spa_llm 兜底：即便前端节点存档未带模型路径，也使用「LLM 设置」里的配置
        try:
            cfg = api_config_manager.load_config() or {}
            spa = cfg.get("spa_llm") if isinstance(cfg.get("spa_llm"), dict) else {}
            for k in option_keys:
                if not options.get(k):
                    options[k] = str(spa.get(k) or "").strip()
        except Exception:
            pass
        if not prompt.strip():
            return web.json_response({"success": False, "error": "prompt is required"}, status=400)
        work = lambda: generate_text(
            prompt=prompt, system=system, image_path=image_path,
            seed=seed, vlm_mode=vlm_mode, options=options,
        )
        text = await _await_llm_work(work)
        return web.json_response({"success": True, "text": text})
    except RuntimeError as e:
        return web.json_response({"success": False, "error": str(e)}, status=400)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()


@_routes.post(f"{API_PREFIX}/h3/build_subject_bindings")
async def build_subject_bindings_api(request: web.Request) -> web.Response:
    """构建 H3 主体绑定（subject_definition / retention_analysis
    + images / audios / videos），替代前端 buildFirstFramePayload 中的组装逻辑。"""
    try:
        from .lib.prompt import build_h3_subject_bindings
        data = await request.json()
        subject_data = data.get("subject_data", {}) or {}
        prompt_json = data.get("prompt_json", {}) or {}
        if isinstance(subject_data, str):
            try:
                subject_data = json.loads(subject_data)
            except (json.JSONDecodeError, TypeError):
                subject_data = {}
        if not isinstance(subject_data, dict):
            return web.json_response({"success": False, "error": "subject_data must be an object"}, status=400)
        if isinstance(prompt_json, str):
            try:
                prompt_json = json.loads(prompt_json)
            except (json.JSONDecodeError, TypeError):
                prompt_json = {}
        if not isinstance(prompt_json, dict):
            return web.json_response({"success": False, "error": "prompt_json must be an object"}, status=400)
        timeline_segment = data.get("timeline_segment", None)
        seg_audio = data.get("seg_audio", []) or []
        result = build_h3_subject_bindings(
            subject_data=subject_data,
            prompt_json=prompt_json,
            timeline_segment=timeline_segment,
            seg_audio=seg_audio,
        )
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()


# ── 迁移自 WhatDreamsCost-ComfyUI/ltx_director.py：/ltx_director_get_audio ──
def _read_wav_peaks(wav_path: str) -> list:
    """读取 16-bit PCM WAV，返回 200 个归一化峰值点。"""
    import wave

    import numpy as np

    peaks: list = []
    with wave.open(wav_path, "rb") as wav:
        n_frames = wav.getnframes()
        if n_frames > 0:
            frames = wav.readframes(n_frames)
            samples = np.frombuffer(frames, dtype=np.int16)
            num_peaks = 200
            step = max(1, len(samples) // num_peaks)
            for i in range(num_peaks):
                chunk = samples[i * step : (i + 1) * step]
                if len(chunk) > 0:
                    max_val = np.max(np.abs(chunk)) / 32767.0
                    peaks.append(float(max_val))
                else:
                    peaks.append(0.0)
        else:
            peaks = [0.0] * 200
    return peaks


def _extract_audio_from_video(video_path: str):
    """用 PyAV 从视频提取 44.1kHz mono s16 音轨为同目录 WAV，返回 (相对 input 路径, 峰值)。"""
    import wave

    import numpy as np

    try:
        import av
    except ImportError:
        print("[MiniMaxRefDirector] 'av' 未安装，无法在服务端提取音频")
        return None, None

    try:
        base, _ = os.path.splitext(video_path)
        output_wav = base + "_extracted_audio.wav"

        # 已存在则直接复用，避免重复提取
        if os.path.exists(output_wav) and os.path.getsize(output_wav) > 44:
            try:
                with wave.open(output_wav, "rb") as wav:
                    if wav.getframerate() == 44100:
                        peaks = _read_wav_peaks(output_wav)
                        input_dir = folder_paths.get_input_directory()
                        rel_output = os.path.relpath(output_wav, input_dir).replace("\\", "/")
                        return rel_output, peaks
            except Exception:
                pass

        with av.open(video_path) as container:
            if not container.streams.audio:
                return None, None
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format="s16", layout="mono", rate=44100)
            audio_bytes = bytearray()

            for frame in container.decode(stream):
                for resampled_frame in resampler.resample(frame):
                    arr = resampled_frame.to_ndarray()
                    audio_bytes.extend(arr.tobytes())
            for resampled_frame in resampler.resample(None):
                arr = resampled_frame.to_ndarray()
                audio_bytes.extend(arr.tobytes())

            if not audio_bytes:
                return None, None

            with wave.open(output_wav, "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(44100)
                wav.writeframes(audio_bytes)

        peaks = []
        samples = np.frombuffer(audio_bytes, dtype=np.int16)
        num_peaks = 200
        step = max(1, len(samples) // num_peaks)
        for i in range(num_peaks):
            chunk = samples[i * step : (i + 1) * step]
            if len(chunk) > 0:
                max_val = np.max(np.abs(chunk)) / 32767.0
                peaks.append(float(max_val))
            else:
                peaks.append(0.0)

        input_dir = folder_paths.get_input_directory()
        rel_output = os.path.relpath(output_wav, input_dir).replace("\\", "/")
        return rel_output, peaks
    except Exception:
        traceback.print_exc()
        return None, None


def _get_audio_peaks(audio_path: str):
    """读取音频文件（wav/mp3/ogg/flac/m4a 等）的 200 个归一化峰值点。"""
    import numpy as np

    try:
        import av
    except ImportError:
        print("[MiniMaxRefDirector] 'av' 未安装，无法在服务端计算音频峰值")
        return None

    try:
        _, ext = os.path.splitext(audio_path)
        if ext.lower() == ".wav":
            try:
                return _read_wav_peaks(audio_path)
            except Exception:
                pass

        with av.open(audio_path) as container:
            if not container.streams.audio:
                return None
            stream = container.streams.audio[0]
            resampler = av.AudioResampler(format="s16", layout="mono", rate=8000)
            audio_bytes = bytearray()

            for frame in container.decode(stream):
                for resampled_frame in resampler.resample(frame):
                    arr = resampled_frame.to_ndarray()
                    audio_bytes.extend(arr.tobytes())
            for resampled_frame in resampler.resample(None):
                arr = resampled_frame.to_ndarray()
                audio_bytes.extend(arr.tobytes())

            if not audio_bytes:
                return None

            peaks = []
            samples = np.frombuffer(audio_bytes, dtype=np.int16)
            num_peaks = 200
            step = max(1, len(samples) // num_peaks)
            for i in range(num_peaks):
                chunk = samples[i * step : (i + 1) * step]
                if len(chunk) > 0:
                    max_val = np.max(np.abs(chunk)) / 32767.0
                    peaks.append(float(max_val))
                else:
                    peaks.append(0.0)
            return peaks
    except Exception:
        traceback.print_exc()
        return None


@_routes.get(f"{API_PREFIX}/h3/ltx_director_get_audio")
async def get_audio_file(request):
    """从视频/音频文件提取波形峰值（迁移自 WhatDreamsCost 插件）。"""
    filename = request.query.get("filename")
    if not filename:
        return web.json_response({"error": "Missing filename"}, status=400)

    input_dir = folder_paths.get_input_directory()
    clean_filename = filename.replace("\\", "/")
    file_path = os.path.join(input_dir, clean_filename)
    if not os.path.exists(file_path):
        # 兼容旧上传路径：upload_dir/whatdreamscost/<name> 或 upload_dir/<name>
        basename = os.path.basename(clean_filename)
        temp_path = os.path.join(input_dir, "whatdreamscost", basename)
        if os.path.exists(temp_path):
            file_path = temp_path
        else:
            file_path = os.path.join(input_dir, basename)
    if not os.path.exists(file_path):
        return web.json_response({"error": f"File not found: {filename}"}, status=404)

    try:
        _, ext = os.path.splitext(file_path)
        audio_extensions = [".wav", ".mp3", ".ogg", ".flac", ".m4a"]
        if ext.lower() in audio_extensions:
            peaks = await asyncio.to_thread(_get_audio_peaks, file_path)
            rel_path = os.path.relpath(file_path, input_dir).replace("\\", "/")
            if peaks is None:
                return web.json_response({"error": "No audio track found in file"}, status=422)
            return web.json_response({"audio_file": rel_path, "peaks": peaks})
        else:
            rel_path, peaks = await asyncio.to_thread(_extract_audio_from_video, file_path)
            if peaks is None:
                return web.json_response({"error": "No audio track found in video"}, status=422)
            return web.json_response({"audio_file": rel_path, "peaks": peaks})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"error": str(e)}, status=500)


# ── 迁移自 WhatDreamsCost-ComfyUI/ltx_director.py：文件去重 / 分块上传 ──
@_routes.get(f"{API_PREFIX}/h3/ltx_director_check_file")
async def ltx_director_check_file(request):
    """检查文件是否已存在（去重），返回 {"exists": bool, "name": rel_path}。"""
    filename = request.query.get("filename", "")
    file_size = request.query.get("size", "")
    if not filename:
        return web.json_response({"exists": False})

    upload_dir = folder_paths.get_input_directory()
    temp_dir = os.path.join(upload_dir, "whatdreamscost")
    # 防路径穿越：仅取 basename
    filename = os.path.basename(filename)

    # 1. 精确匹配：whatdreamscost 子目录或 input 根目录
    possible_paths = [
        os.path.join(temp_dir, filename),
        os.path.join(upload_dir, filename),
    ]

    found_path = None
    for p in possible_paths:
        if os.path.exists(p) and os.path.isfile(p):
            if file_size:
                try:
                    if os.path.getsize(p) == int(file_size):
                        found_path = p
                        break
                except ValueError:
                    found_path = p
                    break
            else:
                found_path = p
                break

    if found_path:
        rel_name = os.path.relpath(found_path, upload_dir).replace("\\", "/")
        return web.json_response({"exists": True, "name": rel_name})

    # 2. 后缀匹配（如 _xxx.mp4）
    base_name = os.path.basename(filename)
    suffix = f"_{base_name}"
    try:
        for search_dir in [temp_dir, upload_dir]:
            if os.path.exists(search_dir):
                for f_name in os.listdir(search_dir):
                    if f_name.endswith(suffix) or f_name == base_name:
                        pot_path = os.path.join(search_dir, f_name)
                        if os.path.isfile(pot_path):
                            if file_size:
                                try:
                                    if os.path.getsize(pot_path) == int(file_size):
                                        rel_name = os.path.relpath(pot_path, upload_dir).replace("\\", "/")
                                        return web.json_response({"exists": True, "name": rel_name})
                                except ValueError:
                                    pass
                            else:
                                rel_name = os.path.relpath(pot_path, upload_dir).replace("\\", "/")
                                return web.json_response({"exists": True, "name": rel_name})
    except Exception:
        traceback.print_exc()

    return web.json_response({"exists": False})


def _read_and_write_file_chunk(file, file_path, mode):
    """读取上传的分块并写入磁盘（在 executor 中执行）。"""
    chunk_bytes = file.file.read()
    with open(file_path, mode) as f:
        f.write(chunk_bytes)


@_routes.post(f"{API_PREFIX}/h3/ltx_director_upload_chunk")
async def ltx_director_upload_chunk(request):
    """分块上传视频以绕过 413 限制；最后一块完成后提取音频波形。"""
    post = await request.post()
    file = post.get("file")
    filename = post.get("filename")
    chunk_index = int(post.get("chunk_index"))
    total_chunks = int(post.get("total_chunks"))

    upload_dir = os.path.join(folder_paths.get_input_directory(), "whatdreamscost")
    os.makedirs(upload_dir, exist_ok=True)

    # 防路径穿越
    filename = os.path.basename(filename)
    file_path = os.path.join(upload_dir, filename)
    if not os.path.realpath(file_path).startswith(os.path.realpath(upload_dir)):
        return web.json_response({"error": "Invalid filename"}, status=400)

    # 首块覆盖写入，后续块追加
    mode = "ab" if chunk_index > 0 else "wb"
    await asyncio.to_thread(_read_and_write_file_chunk, file, file_path, mode)

    if chunk_index == total_chunks - 1:
        audio_file, peaks = None, None
        try:
            audio_file, peaks = await asyncio.to_thread(_extract_audio_from_video, file_path)
        except Exception as e:
            print(f"[MiniMaxRefDirector] Error in final chunk audio extraction: {e}")

        return web.json_response({
            "name": f"whatdreamscost/{filename}",
            "audio_file": audio_file,
            "peaks": peaks,
        })
    return web.json_response({"status": "ok"})


# ── 迁移自 WhatDreamsCost-ComfyUI/ltx_director.py：/ltx_director_open_folder ──
@_routes.get(f"{API_PREFIX}/h3/ltx_director_open_folder")
async def ltx_director_open_folder(request):
    """打开本扩展视频上传目录。"""
    upload_dir = os.path.join(folder_paths.get_input_directory(), "whatdreamscost")
    os.makedirs(upload_dir, exist_ok=True)
    try:
        if hasattr(os, "startfile"):
            os.startfile(upload_dir)
        else:
            import webbrowser

            webbrowser.open(os.path.abspath(upload_dir))
        return web.json_response({"success": True})
    except Exception as e:
        print(f"[MiniMaxRefDirector] Failed to open workspace folder: {e}")
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()


# ── 视频素材合并：素材条多选 → RefMergeVideosFromPaths → 通知前端追加素材 ──

def _material_src_to_local_path(src: str) -> str | None:
    """把前端素材条的 viewUrl 解析为本地视频文件绝对路径。

    素材 src 形如 /view?filename=...&subfolder=...&type=... 或
    /minimax_ref/api/view_image?filename=...&subfolder=...&type=...，
    也可能是绝对/相对本地路径。解析 query 后按命中目录 + 兜底目录逐级查找。
    """
    if not src or not isinstance(src, str):
        return None
    # 1. 本地文件路径直接命中
    if os.path.isfile(src):
        return src

    filename, subfolder, typ = "", "", "output"
    try:
        from urllib.parse import parse_qs, urlparse

        qs = parse_qs(urlparse(src).query)
        filename = (qs.get("filename") or [""])[0]
        subfolder = (qs.get("subfolder") or [""])[0] or ""
        typ = (qs.get("type") or ["output"])[0] or "output"
    except Exception:
        pass
    if not filename:
        return None

    def _dirs() -> list[str]:
        dirs = []
        if typ == "input":
            dirs.append(folder_paths.get_input_directory())
        elif typ == "temp":
            dirs.append(folder_paths.get_temp_directory())
        else:
            dirs.append(folder_paths.get_output_directory())
        for d in (
            folder_paths.get_input_directory(),
            folder_paths.get_output_directory(),
            folder_paths.get_temp_directory(),
        ):
            if d not in dirs:
                dirs.append(d)
        return dirs

    subs = [subfolder, ""]
    if "whatdreamscost" not in subs:
        subs.append("whatdreamscost")
    for base in _dirs():
        for sf in subs:
            p = os.path.normpath(os.path.join(base, sf, filename))
            if not os.path.realpath(p).startswith(os.path.realpath(base)):
                continue
            if os.path.isfile(p):
                return p
    # 2. ComfyUI annotated path 兜底
    try:
        p = folder_paths.get_annotated_filepath(filename, subfolder, typ)
        if os.path.isfile(p):
            return p
    except Exception:
        pass
    return None


def _custom_audio_local_path(src: str) -> str | None:
    """把前端上传的自定义音频路径解析为本地文件（限制在 input 目录内）。

    接受 view URL（/view?filename=&subfolder=&type=）、绝对路径，以及上传端点
    返回的相对路径（whatdreamscost/name.ext，相对 input 目录）。
    """
    if not src or not isinstance(src, str):
        return None
    hit = _material_src_to_local_path(src)
    if hit is not None:
        return hit
    rel = src.split("?", 1)[0].strip("/").replace("\\", "/")
    base = folder_paths.get_input_directory()
    p = os.path.normpath(os.path.join(base, rel))
    if not os.path.realpath(p).startswith(os.path.realpath(base)):
        return None
    return p if os.path.isfile(p) else None


@_routes.post(f"{API_PREFIX}/h3/upload_audio")
async def h3_upload_audio(request):
    """上传自定义主音频（无损合并方案二），保存到 input/whatdreamscost。

    multipart: {audio: <file>}；返回 {"name": "whatdreamscost/<filename>"}。
    支持 wav/flac/mp3（soundfile 解码），其他格式由合并时解码报错兜底。
    """
    post = await request.post()
    file = post.get("audio") or post.get("file")
    if file is None or not getattr(file, "filename", None):
        return web.json_response({"success": False, "error": "未收到音频文件"}, status=400)
    upload_dir = os.path.join(folder_paths.get_input_directory(), "whatdreamscost")
    os.makedirs(upload_dir, exist_ok=True)
    filename = os.path.basename(file.filename)
    file_path = os.path.join(upload_dir, filename)
    if not os.path.realpath(file_path).startswith(os.path.realpath(upload_dir)):
        return web.json_response({"success": False, "error": "Invalid filename"}, status=400)
    data = file.file.read()
    with open(file_path, "wb") as f:
        f.write(data)
    print(
        f"[MiniMaxRefDirector] Custom audio uploaded: {filename} ({len(data)} bytes)"
    )
    return web.json_response({"success": True, "name": f"whatdreamscost/{filename}"})


def _extract_merged_video_path(result) -> str | None:
    """从 RefMergeVideosFromPaths.execute 的 io.NodeOutput 提取合并后视频路径。

    io.NodeOutput 没有 outputs 属性，其输出参数通过 .result（即 .args）暴露，
    第一个参数是 Input.Video（VideoFromFile），真实文件路径取自 get_stream_source()。
    """
    raw = result
    try:
        if hasattr(result, "outputs") and result.outputs:
            raw = result.outputs[0]
        elif hasattr(result, "result"):
            res = result.result
            if isinstance(res, (list, tuple)) and res:
                raw = res[0]
    except Exception:
        pass
    if isinstance(raw, str) and os.path.isfile(raw):
        return raw
    if isinstance(raw, dict):
        p = raw.get("path")
        if isinstance(p, str) and os.path.isfile(p):
            return p
    try:
        source = raw.get_stream_source() if hasattr(raw, "get_stream_source") else None
        if isinstance(source, str) and os.path.isfile(source):
            return source
    except Exception:
        pass
    return None


# ── 无损合并后台任务 ──────────────────────────────────────────────────────────
# 长任务（VAE 解码 + ffmpeg 编码可达数分钟）不占用 HTTP 请求：POST 立即返回
# job_id，前端轮询 /h3/merge_latents/status 获取进度与结果，避免"一直没应答"。
_MERGE_JOBS: dict[str, dict] = {}
_MERGE_JOBS_LOCK = threading.Lock()
_MERGE_JOBS_MAX = 20


def _probe_video_record_meta(path: str) -> dict:
    """ffprobe 尽力探测时长/分辨率/fps（登记生成记录用；失败返回空 dict）。"""
    try:
        from .lib.video import ffprobe_info

        info = ffprobe_info(path) or {}
        return {
            "duration_frames": int(info["frame_count"]) if info.get("frame_count") else None,
            "fps": float(info["fps"]) if info.get("fps") else None,
            "width": info.get("width"),
            "height": info.get("height"),
        }
    except Exception:
        return {}


@_routes.post(f"{API_PREFIX}/h3/merge_videos")
async def merge_videos_api(request: web.Request) -> web.Response:
    """合并多段视频素材为一段。

    请求体：{"paths": [素材 viewUrl / 本地路径, ...]}（至少 2 段）。
    流程：解析为本地路径 → 调用 RefMergeVideosFromPaths.execute →
    产物复制到 input/whatdreamscost/ → send_sync 通知前端追加素材。
    """
    try:
        data = await request.json()
        srcs = data.get("paths") or []
        if not isinstance(srcs, list) or len(srcs) < 2:
            return web.json_response({"success": False, "error": "请至少选择 2 段视频素材"}, status=400)

        # 前端传入的 Director 节点 id：合并产物的 add_material 通知仅该节点接收，
        # 避免多 tab / 多节点串收
        node_id = data.get("node_id")

        from .lib.video import RefMergeVideosFromPaths

        local_paths: list[str] = []
        for src in srcs:
            p = _material_src_to_local_path(src)
            if p is None:
                return web.json_response({"success": False, "error": f"无法解析素材路径: {src}"}, status=400)
            if p not in local_paths:
                local_paths.append(p)

        def _run_merge():
            return RefMergeVideosFromPaths.execute(
                paths="\n".join(local_paths),
                frame_count=-1,
                audio_mode="merge",
                audio=None,
            )

        result = await asyncio.to_thread(_run_merge)
        merged_path = _extract_merged_video_path(result)
        if not merged_path or not os.path.isfile(merged_path):
            return web.json_response({"success": False, "error": "合并失败：未生成输出文件"}, status=500)

        # 复制到素材库目录 input/whatdreamscost/，保证前端可预览、可再参与合并
        import shutil

        input_dir = folder_paths.get_input_directory()
        mat_dir = os.path.join(input_dir, "whatdreamscost")
        os.makedirs(mat_dir, exist_ok=True)
        ext = os.path.splitext(merged_path)[1] or ".mp4"
        if ext.lower() not in (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"):
            ext = ".mp4"
        import datetime

        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        name = f"merge_{ts}{ext}"
        dst = os.path.join(mat_dir, name)
        n = 1
        while os.path.exists(dst):
            name = f"merge_{ts}_{n}{ext}"
            dst = os.path.join(mat_dir, name)
            n += 1
        shutil.copy2(merged_path, dst)

        file_info = {"filename": name, "subfolder": "whatdreamscost", "type": "input"}
        payload = {"status": "add_material", "type": "video", "imageFile": file_info}
        if node_id is not None:
            payload["director_node_id"] = node_id
        PromptServer.instance.send_sync("minimax_ref_video_progress", payload)
        # 登记生成记录（失败仅告警不阻断）；ffprobe 补时长/分辨率/fps
        try:
            from .lib.records import build_record, append_record

            probe = _probe_video_record_meta(dst)
            append_record(build_record(
                "merge_video", file_info,
                fps=probe.get("fps"),
                width=probe.get("width"), height=probe.get("height"),
                duration_frames=probe.get("duration_frames"),
                size=os.path.getsize(dst),
                director_node_id=str(node_id) if node_id is not None else "",
            ))
        except Exception:
            log.warning("[Records] failed to record merge_videos result", exc_info=True)
        return web.json_response({"success": True, "name": f"whatdreamscost/{name}", "file": file_info})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# ── 无损合并：选中素材 latent 像素域交叉淡化 → VHS 编码 → 通知前端追加素材 ──

@_routes.post(f"{API_PREFIX}/h3/merge_latents")
async def merge_latents_api(request: web.Request) -> web.Response:
    """无损合并：按选中顺序加载 joint latent，像素域交叉淡化拼接后编码视频。

    请求体：
    {
      "materials": [
        {"src": viewUrl, "imageLatent": path, "audioLatent": path,
         "clipAudio": path, "meta": {...} | null}
      ],
      "node_id": str | null,        # Director 节点 id（通知定向）
      "context_frames": int,        # 兜底 context 帧数（素材 meta 优先），默认 39
      "fade_seconds": float | null, # 方案一：接缝音频淡化秒数（默认 1.0，<=0 硬拼）
      "custom_audio": str | null    # 方案二：上传音频相对路径，整轨替代所有 clip_audio
    }

    音频两种模式（方案一/方案二，前端弹窗选择）：
    - 方案一（无 custom_audio）：每段必须有 clip_audio，接缝处按 fade_seconds
      做等功率交叉淡化（fade_seconds=0 保持原硬拼接）；缺失 clip_audio 返回 400
    - 方案二（提供 custom_audio）：上传主音频整轨替代所有 clip_audio（长于视频
      裁剪、短于视频补静音），不要求每段 clip_audio，fade_seconds 不适用
    产物复制到 input/whatdreamscost/merge_latent_{ts}.mp4 并 send_sync 通知。
    """
    try:
        data = await request.json()
        materials = data.get("materials") or []
        if not isinstance(materials, list) or len(materials) < 2:
            return web.json_response(
                {"success": False, "error": "请至少选择 2 段含 latent 的素材"},
                status=400,
            )

        node_id = data.get("node_id")
        default_context = int(data.get("context_frames") or 39)

        # 方案一：接缝音频淡化秒数（<=0 保持原硬拼接，回归基准）
        fade_raw = data.get("fade_seconds", 1.0)
        if fade_raw is None:
            fade_raw = 1.0
        try:
            fade_seconds = float(fade_raw)
        except (TypeError, ValueError):
            return web.json_response(
                {"success": False, "error": "fade_seconds 必须是数字"}, status=400
            )
        if fade_seconds < 0:
            fade_seconds = 0.0

        # 方案二：自定义主音频整轨替代（上传后的相对路径）
        custom_audio_src = data.get("custom_audio") or ""
        custom_audio_path = (
            _custom_audio_local_path(str(custom_audio_src))
            if custom_audio_src else None
        )
        if custom_audio_src and custom_audio_path is None:
            return web.json_response(
                {"success": False, "error": "自定义音频文件不存在"}, status=400
            )

        from .lib import latent as latent_lib
        from .lib import latent_merge as latent_merge_lib

        # 1) 校验每段均有 latent 文件，解析为本地绝对路径
        entries: list[dict] = []
        for i, mat in enumerate(materials):
            image_latent = _material_src_to_local_path(mat.get("imageLatent") or "")
            audio_latent = _material_src_to_local_path(mat.get("audioLatent") or "")
            if image_latent is None:
                return web.json_response(
                    {"success": False, "error": f"素材 {i + 1} 缺少 image_latent 文件"},
                    status=400,
                )
            # 方案二（custom_audio 整轨替代）时不要求每段 clip_audio
            clip_audio = (
                _material_src_to_local_path(str(mat.get("clipAudio") or ""))
                if custom_audio_path is None else None
            )
            if clip_audio is None and custom_audio_path is None:
                return web.json_response(
                    {"success": False, "error": f"素材 {i + 1} 缺少 clip_audio 音频文件"},
                    status=400,
                )
            entries.append({
                "image_latent": image_latent,
                # audio_latent 已不再保存（音频统一走 clip_audio）；旧素材可能仍携带
                "audio_latent": audio_latent,
                "clip_audio": clip_audio,
            })

        # 2) 首段 meta 提供 VAE 文件名；后续段以首段 VAE 为准（工作流同一组 VAE）
        first_meta = latent_lib.load_joint_latent_files(
            entries[0]["image_latent"], entries[0]["audio_latent"]
        )[1]
        video_vae_name = first_meta.get("video_vae") or ""
        if not video_vae_name:
            return web.json_response(
                {"success": False,
                 "error": "素材缺少 video_vae 信息，无法解码。请在 Combine 节点连接 "
                          "video_vae 后重新生成素材。"},
                status=400,
            )

        def _run_merge():
            video_vae = latent_lib.load_vae_by_name(video_vae_name)

            videos: list[dict] = []
            clip_audios: list[dict | None] = []
            raw_frames: list[int] = []
            contexts: list[int] = []
            for entry in entries:
                joint_latent, meta = latent_lib.load_joint_latent_files(
                    entry["image_latent"], entry["audio_latent"]
                )
                videos.append(joint_latent)
                clip_audios.append(
                    latent_lib.load_audio_from_file(entry["clip_audio"])
                    if entry["clip_audio"] else None
                )
                video_t, _audio_t = latent_lib.split_joint_latent(joint_latent)
                tokens = int(meta.get("frame_count") or video_t.shape[2])
                raw_frames.append(latent_lib.pixel_frames(tokens))

            # contexts 必须吸附为精确 AV 网格（39/90/141...），且 ≤ min(请求,
            # 前段可用帧, 本段帧数-1)，保证重叠切片不越界、AV 相位对齐。
            # 首段作为 base，其 context 不参与接缝（占位 = min(请求, 自身帧数)）。
            from .lib import timing as timing_lib

            contexts = []
            available = raw_frames[0]
            for i, frames in enumerate(raw_frames):
                meta = latent_lib.load_joint_latent_files(
                    entries[i]["image_latent"], entries[i]["audio_latent"]
                )[1]
                requested = int(meta.get("context_frames") or default_context)
                if i == 0:
                    contexts.append(min(requested, frames))
                else:
                    try:
                        contexts.append(
                            timing_lib.snap_av_context_length(requested, available, frames)
                        )
                    except ValueError:
                        # 短素材段无法构成精确 AV 接缝（需 ≥39 可用帧）：
                        # 降级为最大 H3 video run（音频由 _conform_waveform_length
                        # 按绝对帧边界做亚样本时间对正），过短则 context=0 硬切。
                        cap = min(int(requested), int(available), int(frames) - 1)
                        run = timing_lib.largest_h3_video_run(cap)
                        logging.getLogger(__name__).warning(
                            "[MiniMaxRefCombine] merge_latents: segment %d cannot form an "
                            "exact AV context boundary (usable source frames=%d); "
                            "fallback context=%d%s",
                            i + 1, cap, run,
                            " (hard cut, no crossfade)" if run == 0
                            else " (H3 video run, audio time-conformed)",
                        )
                        contexts.append(run)
                available = frames

            overlap = contexts[0] if contexts else default_context
            custom_audio = None
            if custom_audio_path is not None:
                custom_audio = latent_lib.load_audio_from_file(custom_audio_path)
            return latent_merge_lib.merge_latents_to_video(
                video_vae=video_vae,
                audio_vae=None,
                videos=videos,
                clip_audios=clip_audios,
                raw_frames=raw_frames,
                contexts=contexts,
                overlap=overlap,
                filename_prefix="MiniMaxRef/merge_latent",
                frame_rate=float(first_meta.get("fps") or 24.0),
                lazy=True,
                fade_seconds=fade_seconds,
                custom_audio=custom_audio,
            )

        # ── 后台任务：HTTP 立即返回 job_id，前端轮询 status 获取结果 ──
        # （VAE 解码 + ffmpeg 编码长视频可达数分钟，同步等待会导致"一直没应答"）
        import datetime
        import shutil

        job_id = uuid.uuid4().hex[:12]
        job: dict = {
            "id": job_id, "state": "running", "error": "",
            "name": "", "file": None,
            "started_at": time.time(), "finished_at": None,
            "segments": len(entries),
        }
        with _MERGE_JOBS_LOCK:
            _MERGE_JOBS[job_id] = job
            # 只保留最近若干条，防止长期驻留
            if len(_MERGE_JOBS) > _MERGE_JOBS_MAX:
                done_ids = [
                    k for k, v in sorted(_MERGE_JOBS.items(), key=lambda kv: kv[1]["started_at"])
                    if v.get("finished_at")
                ]
                for k in done_ids[: len(done_ids) - (_MERGE_JOBS_MAX - len(_MERGE_JOBS))]:
                    _MERGE_JOBS.pop(k, None)

        def _job_body():
            try:
                t0 = time.monotonic()
                log.info(
                    "[merge_latents] 任务 %s 开始：%d 段素材"
                    "（VAE 解码 + ffmpeg 编码长视频可能需要数分钟，进度见控制台日志）",
                    job_id, len(entries),
                )
                meta_out = _run_merge()
                merged_path = meta_out.get("full_path")
                if not merged_path or not os.path.isfile(merged_path):
                    raise RuntimeError("无损合并失败：未生成输出文件")
                log.info(
                    "[merge_latents] 任务 %s 合并完成，耗时 %.1fs", job_id, time.monotonic() - t0)

                # 复制到素材库目录 input/whatdreamscost/，保证可预览、可再参与合并
                mat_dir = os.path.join(folder_paths.get_input_directory(), "whatdreamscost")
                os.makedirs(mat_dir, exist_ok=True)
                ext = os.path.splitext(merged_path)[1] or ".mp4"
                if ext.lower() not in (".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v"):
                    ext = ".mp4"
                ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
                name = f"merge_latent_{ts}{ext}"
                dst = os.path.join(mat_dir, name)
                n = 1
                while os.path.exists(dst):
                    name = f"merge_latent_{ts}_{n}{ext}"
                    dst = os.path.join(mat_dir, name)
                    n += 1
                shutil.copy2(merged_path, dst)

                file_info = {"filename": name, "subfolder": "whatdreamscost", "type": "input"}
                payload = {
                    "status": "add_material",
                    "type": "video",
                    "imageFile": file_info,
                    "image_latent": None,
                    "audio_latent": None,
                }
                if node_id is not None:
                    payload["director_node_id"] = node_id
                PromptServer.instance.send_sync("minimax_ref_video_progress", payload)
                # 登记生成记录（SPA「视频生成记录」页；失败仅告警不阻断）
                try:
                    from .lib.records import build_record, append_record

                    probe = _probe_video_record_meta(dst)
                    append_record(build_record(
                        "merge_latent", file_info,
                        fps=probe.get("fps") or float(first_meta.get("fps") or 24.0),
                        width=probe.get("width"), height=probe.get("height"),
                        duration_frames=probe.get("duration_frames"),
                        size=os.path.getsize(dst),
                        director_node_id=str(node_id) if node_id is not None else "",
                    ))
                except Exception:
                    log.warning(
                        "[Records] failed to record merge_latents result", exc_info=True)
                job["name"] = f"whatdreamscost/{name}"
                job["file"] = file_info
                job["state"] = "done"
            except Exception as e:
                traceback.print_exc()
                job["state"] = "error"
                job["error"] = str(e)
            finally:
                job["finished_at"] = time.time()

        threading.Thread(target=_job_body, name=f"mrd-merge-{job_id}", daemon=True).start()
        return web.json_response({"success": True, "job_id": job_id, "segments": len(entries)})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.get(f"{API_PREFIX}/h3/merge_latents/status")
async def merge_latents_status_api(request: web.Request) -> web.Response:
    """无损合并后台任务状态（SPA / 旧导演台轮询）。

    带 job_id 查询指定任务；不带或任务已过期时返回最近一个 running 任务
    （多 tab / 刷新后仍能接上）。返回 {state: running|done|error, elapsed, ...}。
    """
    job_id = str(request.query.get("job_id") or "").strip()
    with _MERGE_JOBS_LOCK:
        job = _MERGE_JOBS.get(job_id)
        if job is None:
            running = [j for j in _MERGE_JOBS.values() if j.get("state") == "running"]
            job = running[-1] if running else None
    if job is None:
        return web.json_response(
            {"success": False, "error": "任务不存在或已完成清理"}, status=404)
    started = float(job.get("started_at") or time.time())
    out = {k: job.get(k) for k in ("id", "state", "error", "name", "file", "segments")}
    out["elapsed"] = round(time.time() - started, 1)
    if job.get("finished_at"):
        out["took"] = round(float(job["finished_at"]) - started, 1)
    return web.json_response({"success": True, "job": out})


# ── 依赖管理（插件 / LoRA）：业务逻辑在 ext_mgmt.py，路由宿主在此 ──
# 统一把同步 git / ModelScope 网络操作丢到线程池执行，避免冻结事件循环。


@_routes.post(f"{API_PREFIX}/ext/scan")
async def ext_scan_api(request: web.Request) -> web.Response:
    """扫描：body {"node_classes": [...], "model_refs": [{"name","type"}], ...} →
    本地已装插件 / 工作流用到插件 / 缺失插件(含 CM db 候选仓库) /
    各模型类型(models/loras|checkpoints|diffusion_models|unet|vae)存在性。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        result = await asyncio.to_thread(
            _ext.scan_payload,
            data.get("node_classes"),
            data.get("lora_names"),
            data.get("widget_values"),
            data.get("model_refs"),
            data.get("file_refs"),
        )
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/debug_class")
async def ext_debug_class_api(request: web.Request) -> web.Response:
    """dump 单个 class 的归属判定链路（body: {"c": "MiniMaxRefGuide"}），
    供面板「扫描诊断」点「详情」排障（同名 key 被谁导出 / 类定义落点 / 最终归属）。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        c = str(data.get("c") or "").strip()
        result = await asyncio.to_thread(_ext.debug_class_origin, c)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/install")
async def ext_install_api(request: web.Request) -> web.Response:
    """git clone 安装缺失插件到 custom_nodes（安装后需重启 ComfyUI 生效）。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        url = (data.get("url") or "").strip()
        if not url:
            return web.json_response({"success": False, "error": "缺少仓库 URL"}, status=400)
        result = await asyncio.to_thread(_ext.install_plugin, url)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/update")
async def ext_update_api(request: web.Request) -> web.Response:
    """git pull 更新已装插件：body {"folder": 插件目录名}。

    拉到新代码时后端自动执行仓库根 requirements.txt / install.bat
    (可能耗时数分钟,该路由在此期间保持等待)。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        folder = (data.get("folder") or "").strip()
        if not folder:
            return web.json_response({"success": False, "error": "缺少插件目录名"}, status=400)
        result = await asyncio.to_thread(_ext.update_plugin, folder)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/deps_install")
async def ext_deps_install_api(request: web.Request) -> web.Response:
    """手动安装已装插件的运行依赖：仓库根 requirements.txt + install.bat(如有)。

    与 /ext/update 拉新后自动执行的步骤一致,供「插件已最新但想重装依赖」
    或非 git 手动安装插件使用(可能耗时数分钟,期间保持等待)。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        folder = (data.get("folder") or "").strip()
        if not folder:
            return web.json_response({"success": False, "error": "缺少插件目录名"}, status=400)
        result = await asyncio.to_thread(_ext.install_plugin_deps, folder)
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/clear_restart")
async def ext_clear_restart_api(request: web.Request) -> web.Response:
    """前端关闭重启提示后清除待重启标记。"""
    try:
        from . import ext_mgmt as _ext
        _ext.clear_pending_restart()
        return web.json_response({"success": True})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/restart")
async def ext_restart_api(request: web.Request) -> web.Response:
    """软重启：以同参新进程在后台拉起 ComfyUI，随后结束当前进程。"""
    try:
        from . import ext_mgmt as _ext
        scheduled = await asyncio.to_thread(_ext.restart_comfyui)
        return web.json_response({"success": True, "data": {"scheduled": scheduled}})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/pip_install")
async def ext_pip_install_api(request: web.Request) -> web.Response:
    """pip 安装 python 依赖（可带附加 pip 参数）。"""
    try:
        body = await request.json()
        pkg = (body.get("pkg") or "").strip()
        if not pkg:
            return web.json_response({"success": False, "error": "pkg is required"}, status=400)
        args = body.get("args") or ""
        from . import ext_mgmt as _ext
        res = await asyncio.to_thread(_ext.pip_install_package, pkg, str(args))
        return web.json_response({"success": True, "data": res})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/ms_files")
async def ext_ms_files_api(request: web.Request) -> web.Response:
    """ModelScope 仓库文件列举：body {"model_id": "owner/name 或模型页 URL"}。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        model_id = (data.get("model_id") or "").strip()
        if not model_id:
            return web.json_response({"success": False, "error": "缺少 ModelScope 模型 ID"}, status=400)
        files = await asyncio.to_thread(_ext.ms_repo_files, model_id)
        return web.json_response({"success": True, "files": files})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/ms_download")
async def ext_ms_download_api(request: web.Request) -> web.Response:
    """ModelScope 下载文件到 models/<target_dir>(默认 loras)：
    body {"model_id", "file_path", "target_dir"(可选，相对 models/ 的保存路径，
    兼容旧字段 "model_type"——行内缺失项下载仍按类型目录落盘), "subdir"(可选)}。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        target_dir = (data.get("target_dir") or "").strip() \
            or (data.get("model_type") or "").strip()
        result = await asyncio.to_thread(
            _ext.ms_download_file,
            (data.get("model_id") or "").strip(),
            (data.get("file_path") or "").strip(),
            target_dir or "loras",
            (data.get("subdir") or "").strip(),
        )
        return web.json_response({"success": True, "data": result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


@_routes.post(f"{API_PREFIX}/ext/ms_search")
async def ext_ms_search_api(request: web.Request) -> web.Response:
    """ModelScope 按关键词搜索模型仓库：body {"query": "xl_more_art"} →
    {"results": [{modelId,title,owner,description,url}], "degraded": bool}。"""
    try:
        from . import ext_mgmt as _ext
        data = await request.json()
        query = (data.get("query") or "").strip()
        if not query:
            return web.json_response(
                {"success": False, "error": "缺少搜索关键词"}, status=400)
        result = await asyncio.to_thread(_ext.ms_search, query)
        return web.json_response({"success": True, **result})
    except Exception as e:
        traceback.print_exc()
        return web.json_response({"success": False, "error": str(e)}, status=500)


# 模块末尾尝试将惰性收集的路由注册到 PromptServer（正常 ComfyUI 启动时
# PromptServer.instance 此时已就绪）。若仍不可用，_pending 保留，等待
# __init__.py 末尾再次调用 _LazyRoutes.flush()。
_LazyRoutes.flush()
