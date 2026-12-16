
import functools
import json
import logging
import os
import re
import threading
import urllib.error
import urllib.request
from typing import Any

import folder_paths

from ..api_config import api_config_manager, parse_provider_value
from .image import has_image, tensor_to_base64
from . import service_registry
from .llama_server import endpoint as _llama_server_endpoint, status as _llama_server_status
from .strata_server import ensure_running as _strata_ensure_running, status as _strata_status
from .ollama_server import ensure_running as _ollama_ensure_running, status as _ollama_status

log = logging.getLogger(__name__)

# 全局 LLM 推理锁：llama-server 的生成调用、云 API 与 Ollama 的推理全部经
# _llm_serialized 串行化——多个请求（HTTP to_thread worker / 节点执行器线程）
# 同时打进来会排队而不是并发抢共享服务与显存。用 threading.Lock 而非
# asyncio.Lock：临界区可能跨线程（执行器线程与 asyncio 线程池同时到达）。
_LLM_INFER_LOCK = threading.Lock()


def _llm_serialized(fn):
    """持全局锁执行一次 LLM 推理/生成，保证任何时刻只有一个请求在跑。"""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _LLM_INFER_LOCK:
            return fn(*args, **kwargs)

    return wrapper


def normalize_max_tokens(value, default: int = 4096) -> int:
    """规范化单次输出上限。"""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return max(256, min(n, 131072)) if n > 0 else default


def list_llm_gguf_files() -> list[str]:
    """List *.gguf under the registered 'llm' folders plus models/llm (or models/LLM).

    Deliberately bypasses folder_paths.get_filename_list(): its results are kept
    in a strong cache (cache_helper) that is never invalidated when new
    directories are registered, so a stale empty result can stick forever (e.g.
    another extension registered 'llm' to an empty dir before we added ours, or
    the folder was created after the first call). Scanning the filesystem
    directly guarantees fresh results.
    """
    dirs: list[str] = []
    try:
        dirs.extend(folder_paths.get_folder_paths("llm"))
    except KeyError:
        pass
    for name in ("llm", "LLM"):
        d = os.path.join(folder_paths.models_dir, name)
        if d not in dirs:
            dirs.append(d)
    seen: set[str] = set()
    out: list[str] = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            entries = os.listdir(d)
        except OSError:  # pragma: no cover - defensive
            continue
        for f in entries:
            if f.lower().endswith(".gguf") and f not in seen:
                seen.add(f)
                out.append(f)
    return sorted(out)


def list_strata_files() -> list[str]:
    """List *.strata files under the same llm folders (absolute paths).

    Strata 的 --model-path 需要可直接交给 CLI 的路径，返回绝对路径最稳妥；
    build_launch_args() 也兼容文件名/相对路径。
    """
    dirs: list[str] = []
    try:
        dirs.extend(folder_paths.get_folder_paths("llm"))
    except KeyError:
        pass
    for name in ("llm", "LLM"):
        d = os.path.join(folder_paths.models_dir, name)
        if d not in dirs:
            dirs.append(d)
    seen: set[str] = set()
    out: list[str] = []
    for d in dirs:
        if not os.path.isdir(d):
            continue
        try:
            entries = os.listdir(d)
        except OSError:  # pragma: no cover - defensive
            continue
        for f in entries:
            if f.lower().endswith(".strata"):
                full = os.path.join(d, f)
                # 同一物理文件可能因 llm/LLM 两种路径写法出现两次，按真实路径去重
                key = os.path.normcase(os.path.realpath(full))
                if key not in seen:
                    seen.add(key)
                    out.append(full.replace("\\", "/"))
    return sorted(out)


@_llm_serialized
def generate_prompt_with_llama(
    image=None,
    prompt: str = "",
    gguf_path: str = "",
    mmproj_path: str = "",
    seed: int = 42,
    max_tokens: int = 4096,
) -> str:
    """Generate text with the external llama-server (OpenAI-compatible HTTP).

    模型由 llama-server 进程加载（lib/llama_server.py start()，GGUF + 可选
    mmproj 由设置面板「启动」时指定）；本函数仅做 HTTP 调用，不再在 ComfyUI
    进程内加载 GGUF（避免与 torch 抢占显存/RAM）。

    Args:
        image: ComfyUI image tensor [B, H, W, C], optional (None = text-only mode)
        prompt: user prompt
        gguf_path / mmproj_path: 兼容旧调用签名；llama-server 模式下模型由
            启动参数决定，这两个入参被忽略（仅用于日志提示不一致）
        seed: sampling seed

    Returns:
        str: the raw generated text (parsing is left to the caller)

    Raises:
        RuntimeError: llama-server 未启动（含设置面板指引）
    """
    st = _llama_server_status()
    if not st.get("running"):
        # 按需拉起：生成时自动启动 llama-server（配置取 API 管理器 llama-server 页），
        # 空闲 5 分钟后由看门狗自动停止；失败时给出可操作的指引。
        try:
            from .llama_server import ensure_running

            st = ensure_running(gguf_path=gguf_path, mmproj_path=mmproj_path)
            log.info("[llm] llama-server 已自动拉起（model=%s，空闲 %ds 后自动停止）",
                     st.get("model"), 300)
        except Exception as e:
            raise RuntimeError(
                "[llm] llama-server 自动启动失败：" + str(e)
                + "。也可在 SPA「LLM 设置 → llama-server」手动启动。"
                + (f"（当前状态：模型加载中 {st.get('model', '')}）"
                   if isinstance(st, dict) and st.get("loading") else "")
            ) from e
        if not st.get("running"):
            raise RuntimeError("[llm] llama-server 启动后健康检查未就绪，请查看 llama-server.log")
    if gguf_path and os.path.basename(gguf_path) != st.get("model", ""):
        log.info(
            "[llm] llama-server 已加载 %s，忽略请求参数 gguf_path=%s（换模型请在设置面板重启服务）",
            st.get("model"), os.path.basename(gguf_path),
        )

    content: list[dict] = [{"type": "text", "text": prompt}]
    if has_image(image):
        if not st.get("mmproj"):
            log.warning(
                "[llm] Image provided but llama-server started without --mmproj "
                "-> the server may reject the image; restart with mmproj for vision."
            )
        content.append({"type": "image_url", "image_url": {"url": tensor_to_base64(image)}})

    payload = {
        "model": st.get("model") or "default",
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_tokens": normalize_max_tokens(max_tokens),
    }
    if seed is not None:
        payload["seed"] = _clamp_seed_32(seed)

    url = _llama_server_endpoint() + "/v1/chat/completions"
    log.info("[llm] Calling llama-server (%s) at %s ...", st.get("model"), url)
    try:
        from .llama_server import mark_activity

        mark_activity()  # 刷新空闲计时（自动拉起的实例用完续命）
    except ImportError:
        pass
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"[llm] llama-server HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"[llm] llama-server request failed: {e.reason}. "
            "服务可能已退出，请在设置面板重新启动"
        ) from e

    data = json.loads(body)
    try:
        generated_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"[llm] Unexpected llama-server response: {body[:500]}") from e
    log.info("[llm] llama-server generated (first 200 chars): %s", str(generated_text)[:200])
    return generated_text

@_llm_serialized
def generate_prompt_with_strata(
    image=None,
    prompt: str = "",
    model: str = "",
    seed: int = 42,
    max_tokens: int = 4096,
) -> str:
    """Generate text with a local Strata engine (OpenAI-compatible HTTP).

    strata（Niko1221/Strata）默认在 http://127.0.0.1:8080 提供 OpenAI 兼容 API，
    模型由引擎自身管理（桌面 App / 终端 strata launch / API 管理器配置的启动
    脚本）；本函数仅做 HTTP 调用，未运行时经 ensure_running() 按需拉起
    （外部运行实例直接复用；配置了路径则托管拉起，空闲自动回收）。

    Args:
        image: ComfyUI image tensor [B, H, W, C], optional (None = text-only mode)
        prompt: user prompt
        model: 模型名覆盖（空则用 /v1/models 探测值，再回落 "default"）
        seed: sampling seed

    Returns:
        str: the raw generated text (parsing is left to the caller)

    Raises:
        RuntimeError / ValueError: strata 未就绪（含配置指引）
    """
    st = _strata_status()
    if not st.get("running"):
        try:
            st = _strata_ensure_running()
        except Exception as e:
            raise RuntimeError(
                "[llm] strata 自动启动失败：" + str(e)
                + "。也可在 SPA「LLM 设置 → Strata」手动启动，或先在外部运行 strata。"
            ) from e
        if st.get("loading") or not st.get("running"):
            tail = ""
            try:
                from .strata_server import tail_log as _strata_tail_log

                tail = _strata_tail_log(12)
            except Exception:
                pass
            # 区分「下载引擎」与「引擎已就绪、正在加载模型」两个阶段，
            # 否则用户看到日志里模型都在 Loading 了，却还被提示去查下载进度。
            low = tail.lower()
            if "loading the model" in low or "starting the engine" in low:
                hint = (
                    "引擎文件已就绪，正在加载模型（首次加载通常需要几分钟）。"
                    "请稍候，加载完成后直接重试即可，无需重新下载。"
                )
            elif "download" in low:
                hint = (
                    "首次启动需要从 github.com 下载约 695MB 专用引擎；"
                    "请确认网络可访问 GitHub，查看 strata.log 中的下载进度，下载完成后重试。"
                )
            else:
                hint = "引擎仍在启动中，请查看 strata.log 了解进度，稍后重试。"
            raise RuntimeError(
                "[llm] Strata 引擎尚未就绪，API 暂不可用。" + hint
                + (f"\n日志尾部：\n{tail}" if tail else "")
            )
        log.info("[llm] strata 已就绪（model=%s，endpoint=%s）",
                 st.get("model") or "default", st.get("endpoint"))

    resolved_model = (model or "").strip() or str(st.get("model") or "").strip() or "default"

    content: list[dict] = [{"type": "text", "text": prompt}]
    if has_image(image):
        content.append({"type": "image_url", "image_url": {"url": tensor_to_base64(image)}})

    payload = {
        "model": resolved_model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_tokens": normalize_max_tokens(max_tokens),
    }
    if seed is not None:
        payload["seed"] = _clamp_seed_32(seed)
    # Qwen 思考模式先消耗输出额度
    # 可能导致正文为空
    if "qwen" in resolved_model.lower():
        payload["chat_template_kwargs"] = {"enable_thinking": False}

    url = str(st.get("endpoint") or "http://127.0.0.1:8080") + "/v1/chat/completions"
    log.info("[llm] Calling strata (%s) at %s ...", resolved_model, url)
    try:
        from .strata_server import mark_activity

        mark_activity()  # 刷新空闲计时（托管的自动拉起实例用完续命）
    except ImportError:
        pass
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=480) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"[llm] strata HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"[llm] strata request failed: {e.reason}. "
            "服务可能已退出，请在设置面板重新启动或检查 strata 端口配置"
        ) from e

    data = json.loads(body)
    try:
        choice = data["choices"][0]
        generated_text = choice["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"[llm] Unexpected strata response: {body[:500]}") from e
    if not str(generated_text or "").strip():
        reason = str((choice.get("message") or {}).get("reasoning_content") or "")
        raise RuntimeError(
            f"[llm] Strata 返回空正文（finish_reason={choice.get('finish_reason')}，"
            f"思考 {len(reason)} 字）；请降低单次输出量或换非思考模型"
        )
    log.info("[llm] strata generated (first 200 chars): %s", str(generated_text)[:200])
    return generated_text


def _clamp_seed_32(seed: int | None) -> int | None:
    """Map a (possibly 64-bit) seed into the signed 32-bit int range accepted by
    most OpenAI-compatible providers.

    Zhipu's GLM gateway rejects seeds outside [-2147483648, 2147483647] with
    HTTP 400 ("Numeric value out of range of int"), while the node's seed input
    allows values up to 2^64-1. Clamping keeps the value deterministic while
    staying within the API's contract. Returns None for None input.
    """
    if seed is None:
        return None
    return int(seed) % (2**31)


def unload_llama_models(keep: set | None = None) -> None:
    """停止全部由本插件启动的本地 LLM 服务（释放显存/RAM）。

    旧语义为卸载进程内 llama-cpp 模型；现 llama-server / strata / ollama 模型都在
    外部进程。ComfyUI 节点开始视频生成（Guide 编码 / VRAM 清理节点）前调用本函数
    关闭"所有已启动的服务"——不再只关 LLM 设置里的 llama-server / strata，还包括
    ollama。只关闭 service_registry 登记的、由本插件拉起的进程，外部手动运行的
    Ollama App / Strata 桌面版不受影响。与进行中的 LLM 推理互斥：持 _LLM_INFER_LOCK
    排队，不会打断正在进行的生成。keep 参数仅为签名兼容，忽略。
    """
    with _LLM_INFER_LOCK:
        stop_all_started_services()


def stop_all_started_services() -> dict:
    """关闭全部已登记服务（llama-server / strata / ollama）——供退出钩子与
    工作流采样前统一调用。仅关闭本插件拉起的实例，外部服务不受影响。
    """
    # 逐个走各模块 stop()，确保内存句柄 + 端口残留清理逻辑都被执行；
    # 再对注册表兜底（覆盖 ComfyUI 重启后仅剩磁盘 PID 的情况）。
    results: dict[str, Any] = {}
    for name, stop_fn in (
        ("llama_server", _stop_llama_server),
        ("strata", _st_strata_stop),
        ("ollama", _ollama_stop),
    ):
        try:
            results[name] = stop_fn()
        except Exception as e:  # pragma: no cover - defensive
            log.warning("[llm] stop %s failed: %s", name, e)
            results[name] = {"error": str(e)}
    # 最后按注册表兜底清理任何遗漏的已登记进程（含将来新增服务）
    try:
        results["registry"] = service_registry.stop_all()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[llm] service_registry.stop_all failed: %s", e)
    return results


def _stop_llama_server() -> dict:
    try:
        st = _llama_server_status()
        if st.get("running") or st.get("loading"):
            from .llama_server import stop as _ls_stop

            r = _ls_stop()
            log.info("[llm] llama-server 已停止")
            return r
        # 句柄丢失但注册表可能仍有登记，stop() 内部会按 PID 兜底
        from .llama_server import stop as _ls_stop

        return _ls_stop()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[llm] stop llama-server failed: %s", e)
        return {}


def _st_strata_stop() -> dict:
    try:
        from .strata_server import stop as _st_stop

        return _st_stop()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[llm] stop strata failed: %s", e)
        return {}


def _ollama_stop() -> dict:
    try:
        from .ollama_server import stop as _ol_stop

        return _ollama_stop()
    except Exception as e:  # pragma: no cover - defensive
        log.warning("[llm] stop ollama failed: %s", e)
        return {}


# Env-var fallback per service id (used only when the key is missing everywhere else)
_SERVICE_ENV_KEYS = {
    "glm": "ZHIPU_API_KEY",
    "kimi": "MOONSHOT_API_KEY",
    "qwen": "DASHSCOPE_API_KEY",
    "doubao": "ARK_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
    "xflow": "XFLOW_API_KEY",
}


def _is_glm_vision_model(model: str) -> bool:
    """True for Zhipu GLM vision models, whose max_tokens is capped at 1024."""
    return bool(re.search(r"glm-4(?:\.\d+)?v", (model or "").strip().lower()))


@_llm_serialized
def generate_prompt_with_api(
    image = None,
    prompt: str = "",
    provider: str = "GLM",
    api_key: str = "",
    seed: int = 42,
    max_tokens: int = 4096,
) -> str:
    """Generate text with a cloud OpenAI-compatible VLM/LLM endpoint.

    Args:
        image: ComfyUI image tensor [B, H, W, C], optional (None = text-only mode)
        prompt: full user prompt (with the H3 skills template baked in)
        provider: service label or service id (e.g. "GLM", "glm", "openrouter")
        api_key: optional key override; falls back to the API 管理器 config,
            then to the matching env var (e.g. ZHIPU_API_KEY)
        seed: sampling seed, clamped into the signed 32-bit int range

    Returns:
        str: the raw generated text (parsing is left to the caller)
    """
    service_id = parse_provider_value(provider) if provider else ""
    cfg = api_config_manager.get_config_for("vlm", service_id=service_id or None) or {}
    service_name = cfg.get("service_name", "vlm")

    resolved_key = (api_key or "").strip() or cfg.get("api_key", "").strip()
    if not resolved_key:
        env_key = _SERVICE_ENV_KEYS.get(cfg.get("service_id", ""))
        if env_key:
            resolved_key = os.environ.get(env_key, "").strip()
    if not resolved_key:
        raise ValueError(
            f"[llm] No API key for '{service_name}'. Provide api_key in the node, "
            "configure it in ComfyUI Settings -> API 管理器, or set the "
            "corresponding env var (e.g. ZHIPU_API_KEY)."
        )

    base_url = cfg.get("base_url", "")
    model = cfg.get("model", "")
    if not base_url or not model:
        raise ValueError(
            f"[llm] Incomplete API config for '{service_name}': "
            "missing base_url/model. Open ComfyUI Settings -> API 管理器 to configure it."
        )

    content: list[dict] = [{"type": "text", "text": prompt}]
    if has_image(image):
        content.append({"type": "image_url", "image_url": {"url": tensor_to_base64(image)}})

    # GLM vision models cap max_tokens at 1024
    resolved_max_tokens = 1024 if _is_glm_vision_model(model) else normalize_max_tokens(max_tokens)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": content}],
        "temperature": 0.1,
        "max_tokens": resolved_max_tokens,
    }
    if seed is not None:
        payload["seed"] = _clamp_seed_32(seed)

    log.info("[llm] Calling %s API (%s) ...", service_name, model)
    req = urllib.request.Request(
        base_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {resolved_key}"},
        method="POST",
    )
    try:
        # H3 长输出（max_tokens 4096）可达 3-6 分钟，180s 会在三种服务端模式里
        # 最先超时失败；统一放宽到 480s（与 ollama/llama-server/网页通道对齐）
        with urllib.request.urlopen(req, timeout=480) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"[llm] {service_name} API HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"[llm] {service_name} API request failed: {e.reason}") from e

    data = json.loads(body)
    try:
        generated_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as e:
        raise RuntimeError(f"[llm] Unexpected {service_name} API response: {body[:500]}") from e

    log.info("[llm] %s API generated (first 200 chars): %s",
             service_name, str(generated_text)[:200])
    return generated_text


@_llm_serialized
def generate_prompt_with_ollama(
    image=None,
    prompt: str = "",
    model: str = "",
    base_url: str = "",
    api_key: str = "ollama",
    seed: int = 42,
    max_tokens: int = 4096,
) -> str:
    """Generate text with a local Ollama server (native /api/chat or OpenAI-compatible endpoint).

    未运行时经 ensure_running() 按需拉起（配置路径/端口来自 API 管理器 ollama 页，
    未配置路径则按"外部运行"探测默认端口复用），就绪轮询不设硬超时。

    Args:
        image: ComfyUI image tensor [B, H, W, C], optional (None = text-only mode)
        prompt: full user prompt (with the H3 skills template baked in)
        model: Ollama model tag (e.g. "llava", "qwen2.5vl:7b"). Falls back to the
            API 管理器 ollama service model, then to "llava".
        base_url: Ollama endpoint. Defaults to configured/managed endpoint (or
            "http://localhost:11434/api/chat"). OpenAI-compatible "…/v1/chat/completions"
            URL also works (both response formats are accepted).
        api_key: Ollama does not require a real key; any non-empty placeholder
            is fine (default "ollama").
        seed: sampling seed, clamped into the signed 32-bit int range
            (passed through Ollama options.seed).

    Returns:
        str: the raw generated text (parsing is left to the caller)
    """
    # 按需拉起：显式传了自定义 base_url（如远端 Ollama）时不接管，直接按用户地址调用。
    # 否则未配置路径时仅探测外部 Ollama，配置后定时轮询直到 /api/tags 就绪。
    explicit_url = (base_url or "").strip()
    default_ep = "http://127.0.0.1:11434"
    if not explicit_url:
        try:
            ollama_st = _ollama_ensure_running()
            log.info("[llm] Ollama 已就绪（endpoint=%s，pid=%s）",
                     ollama_st.get("endpoint"), ollama_st.get("pid"))
            default_ep = str(ollama_st.get("endpoint") or default_ep).rstrip("/")
        except Exception as e:
            raise RuntimeError(
                "[llm] Ollama 自动启动失败：" + str(e)
                + "（也可在 ComfyUI 设置 → API 管理器（ollama 页）配置路径/端口）"
            ) from e
    resolved_url = explicit_url or (default_ep + "/api/chat")
    resolved_model = (model or "").strip()
    if not resolved_model:
        cfg = api_config_manager.get_config_for("vlm", service_id="ollama") or {}
        resolved_model = (cfg.get("model") or "").strip() or "llava"

    is_openai_compat = resolved_url.rstrip("/").endswith("/v1/chat/completions")
    messages: list[dict] = [{"role": "user", "content": prompt}]
    if has_image(image):
        b64 = tensor_to_base64(image)
        if is_openai_compat:
            messages[0]["content"] = [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": b64}},
            ]
        else:
            messages[0]["images"] = [b64]

    payload: dict = {
        "model": resolved_model,
        "messages": messages,
        "stream": False,
        "options": {"temperature": 0.1, "num_predict": normalize_max_tokens(max_tokens)},
    }
    if seed is not None:
        payload["options"]["seed"] = _clamp_seed_32(seed)

    log.info("[llm] Calling Ollama (%s) at %s ...", resolved_model, resolved_url)
    req = urllib.request.Request(
        resolved_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % ((api_key or "").strip() or "ollama"),
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"[llm] Ollama HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(
            f"[llm] Ollama request failed: {e.reason}. "
            "Is the Ollama server running (default http://localhost:11434)?"
        ) from e

    data = json.loads(body)
    generated_text = ""
    try:
        # OpenAI 兼容格式：{"choices": [{"message": {"content": ...}}]}
        generated_text = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        # Ollama 原生格式：{"message": {"content": ...}}
        try:
            generated_text = data["message"]["content"]
        except (KeyError, TypeError) as e:
            raise RuntimeError(f"[llm] Unexpected Ollama response: {body[:500]}") from e
    log.info("[llm] Ollama generated (first 200 chars): %s", str(generated_text)[:200])
    return generated_text


# ---------------------------------------------------------------------------
# deepseek-proxy：经浏览器扩展（DeepSeek Bridge）的 WS 桥接调用 chat.deepseek.com
# 网页会话完成纯文本生成，无需 API Key，也无需本地模型。
# ---------------------------------------------------------------------------
# 专用轻量锁（与 _LLM_INFER_LOCK 分离）：deepseek 不占本地模型与显存，不应把
# llama 卸载（llama_server.stop 抢占的是模块内 _LOCK）与本地推理卡在它后面；
# 但扩展侧单个 DeepSeek 页面同一时刻只能服务一次填充发送，后端并发任务必须
# 排队，否则「发送前文本快照 / 回复归属」会错乱。
_DEEPSEEK_LOCK = threading.Lock()


def generate_prompt_with_deepseek_proxy(
    prompt: str = "", image=None, seed: int = 42, timeout_s: float = 290.0,
    site: str = "deepseek",
) -> str:
    """Generate text via the web-chat bridge (browser extension over WS).

    与 generate_prompt_with_api / ollama / llama 同一契约：返回生成的原始文本
    str，出错 raise（ValueError / RuntimeError）。仅支持纯文本——image 非 None
    时抛 ValueError（网页会话无法传图，请改用 api / ollama / llama-server）。
    seed 仅为接口对齐（网页会话无法固定采样种子，忽略）。
    timeout_s 默认 290s：受扩展 MV3 Service Worker 单请求存活上限约束。
    site：桥接站点（"deepseek" / "doubao" / "qwen"，即扩展多站点适配器）。
    """
    if image is not None:
        raise ValueError(
            f"{site}-proxy 不支持图片输入（网页会话无法传图）："
            "请改用 api / ollama / llama-server 模式"
        )
    if not (prompt or "").strip():
        raise ValueError(f"[llm] {site}-proxy: prompt is empty")

    from .deepseek_bridge import deepseek_complete  # 惰性导入，规避导入顺序问题

    with _DEEPSEEK_LOCK:
        result = deepseek_complete(
            system="", prompt=prompt, expect_json=False, timeout_s=timeout_s, site=site,
        )
    if not result.get("ok"):
        raise RuntimeError(
            f"[llm] {site}-proxy bridge failed: {result.get('error') or 'unknown error'}"
        )
    generated_text = str(result.get("text") or "")
    log.info("[llm] %s-proxy generated (first 200 chars): %s", site, generated_text[:200])
    return generated_text
