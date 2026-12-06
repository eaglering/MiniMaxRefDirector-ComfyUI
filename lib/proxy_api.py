"""OpenAI 兼容中间代理（/minimax_ref/api/spa/proxy/v1/chat/completions）。

让外部 OpenAI 客户端（网页前端 / CherryStudio 等任意工具）用一个统一端点调度
四种后端，且无需关心技能包文件位置——技能包（md/script/gif）保持只读：

- backend "webchat:<site>"：经 CDP 网页桥接（DeepSeek / 豆包 / 千问）。
  多轮：session_mode=reuse + chat_id（keep_session 保持长上下文）；首次调用
  （无 chat_id）自动新开会话并在返回中带出 chat_id。
- backend "api" / "ollama" / "llama-server"：复用 lib/prompt.generate_text。
  多轮：messages 全量拼成对话历史转写直传（本地后端无会话概念）。
- skills [id]：md 技能全文注入 system；context_script（检索）在 LLM 调用前
  执行并拼接进 system；script 技能在拿到回复后本地链式执行 run(text, ctx)——
  无论走哪种后端，脚本都在代理层落地，技能包文件不做任何改动。
- 图片：OpenAI content 数组的 image_url（base64 data URL）。本地后端取最后一
  张落临时文件经 image_path 送入（mmproj 视觉）；网页后端透传给
  webchat_cdp.complete(images=...)（CDP 上传，站点不支持时驱动层降级转述）。

同步阻塞实现统一经线程执行器（asyncio.to_thread）调用——网页生成分钟级、
本地推理可能占满显存，直接在 async handler 里调用会冻结 ComfyUI 事件循环
（项目已有此教训，见 spa_server.spa_webchat_complete 注释）。

请求契约：
{
  "messages": [{"role": "system|user|assistant",
                "content": "文本" | [{"type": "text", "text": ...},
                                     {"type": "image_url",
                                      "image_url": {"url": "data:image/png;base64,..."}}]}],
  "backend": "webchat:deepseek|doubao|qwen" | "api" | "ollama" | "llama-server",
  "skills": ["skill-id", ...],          # 可选，按选择顺序
  "chat_id": "...",                     # 可选，网页后端多轮透传（返回中带出）
  "options": {...},                     # 可选，透传 lib.prompt 选项
  "stream": false                       # 仅接受 false（暂不支持流式）
}
响应：标准 OpenAI chat.completion JSON + 扩展字段 chat_id / applied_scripts。
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import tempfile
import time
import traceback
import uuid

from aiohttp import web

from . import enhance_exec

try:
    from ..server import API_PREFIX, _routes
except ImportError:
    # 独立导入（测试脚本 / 工具）时无法到达父包：跳过路由注册，仅暴露实现函数
    API_PREFIX = "/minimax_ref/api"
    _routes = None

log = logging.getLogger(__name__)


def _route(method: str, path: str):
    """路由装饰器：_routes 不可用时退化为透传（不注册）。"""
    if _routes is None:
        return lambda fn: fn
    return getattr(_routes, method)(path)

_LOCAL_BACKENDS = {
    "api": "api",
    "ollama": "ollama",
    "llama-server": "llama-cpp",
    "llama-cpp": "llama-cpp",
    "llama-cpp-server": "llama-cpp",
    "strata": "strata",
}
_WEBCHAT_RE = re.compile(r"^webchat[:_]\s*(.+)$", re.IGNORECASE)
_DATA_URL_RE = re.compile(r"^data:image/([a-zA-Z0-9.+-]+);base64,(.+)$", re.S)

_PROXY_TIMEOUT_S = 420.0  # 网页生成含风控冷却重试，上限放宽到 7 分钟


class ProxyError(ValueError):
    """代理请求错误（400，消息透传客户端）。"""


# ---------------------------------------------------------------------------
# OpenAI messages 解析
# ---------------------------------------------------------------------------

def parse_messages(messages) -> tuple[list[str], list[dict], list[str]]:
    """解析 OpenAI messages。

    返回 (system_texts, turns[{role, text}], image_urls[data URL])。
    非字典 / 缺 role 的条目跳过；content 兼容纯文本与分段数组。
    """
    systems: list[str] = []
    turns: list[dict] = []
    images: list[str] = []
    for msg in (messages or []):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = msg.get("content")
        text_parts: list[str] = []
        if isinstance(content, str):
            text_parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                ptype = str(part.get("type") or "").strip().lower()
                if ptype == "text":
                    text_parts.append(str(part.get("text") or ""))
                elif ptype == "image_url":
                    url = ""
                    iu = part.get("image_url")
                    if isinstance(iu, dict):
                        url = str(iu.get("url") or "")
                    elif isinstance(iu, str):
                        url = iu
                    if url:
                        images.append(url)
        text = "\n".join(t for t in text_parts if t.strip()).strip()
        if role == "system":
            if text:
                systems.append(text)
        elif role in ("user", "assistant") and (text or role == "user"):
            turns.append({"role": role, "text": text})
    return systems, turns, images


def _last_user_text(turns: list[dict]) -> str:
    for t in reversed(turns):
        if t["role"] == "user" and t["text"]:
            return t["text"]
    return ""


def build_local_transcript(turns: list[dict]) -> str:
    """本地后端多轮转写：单轮直发；多轮拼「对话历史 + 当前请求」。"""
    if len(turns) <= 1:
        return turns[0]["text"] if turns else ""
    history = "\n".join(
        f"{'用户' if t['role'] == 'user' else '助手'}：{t['text']}"
        for t in turns[:-1] if t["text"]
    )
    current = _last_user_text(turns)
    if history:
        return f"【对话历史】\n{history}\n\n【当前请求】\n{current}"
    return current


def decode_image_files(image_urls: list[str]) -> list[tuple[str, str]]:
    """把 base64 data URL 解码为临时文件 [(path, mime)]。http(s) 图片不支持（需先转 base64）。"""
    out: list[tuple[str, str]] = []
    for url in image_urls:
        m = _DATA_URL_RE.match(url.strip())
        if not m:
            raise ProxyError(
                "仅支持 base64 data URL 图片（data:image/png;base64,...）；"
                "http(s) 图片请先转为 base64 后重试")
        ext = m.group(1).lower().replace("jpeg", "jpg")
        if not ext.startswith("."):
            ext = "." + ext
        try:
            raw = base64.b64decode(m.group(2))
        except Exception as e:
            raise ProxyError(f"图片 base64 解码失败：{e}") from e
        fd, path = tempfile.mkstemp(prefix="mrd_proxy_", suffix=ext)
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
        out.append((path, f"image/{m.group(1).lower()}"))
    return out


def _cleanup_images(files: list[tuple[str, str]]) -> None:
    for path, _mime in files:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------------------
# 技能装配（md 注 system / context 预检索 / script 后处理）
# ---------------------------------------------------------------------------

def _resolve_skills(skill_ids) -> tuple[list[dict], list[dict], list[dict], list[str]]:
    """按选择顺序解析技能清单 → (docs, contexts, scripts, unknown_ids)。"""
    manifest = {s["id"]: s for s in enhance_exec.manifest()}
    docs: list[dict] = []
    contexts: list[dict] = []
    scripts: list[dict] = []
    unknown: list[str] = []
    for sid in (skill_ids or []):
        item = manifest.get(str(sid or "").strip())
        if item is None:
            unknown.append(str(sid))
            continue
        if item["hasDoc"]:
            docs.append(item)
        if item["hasContext"]:
            contexts.append(item)
        if item["hasScript"]:
            scripts.append(item)
    return docs, contexts, scripts, unknown


def build_system(system_texts: list[str], docs: list[dict],
                 contexts: list[dict], description: str) -> str:
    """system = 系统消息 + 技能 md 全文 + context_script 检索结果。"""
    parts = [t for t in system_texts if t.strip()]
    for item in docs:
        try:
            # 桥接技能（Agent 形态指令式 doc）注入前转写：剥离命令代码块并附环境说明
            content = enhance_exec.doc_for_llm(item, enhance_exec.doc_content(item["_doc"]))
        except Exception:
            log.warning("[proxy] 技能文档读取失败：%s", item["_doc"], exc_info=True)
            continue
        parts.append(f"### 技能：{item['name']}\n{content}")
    if contexts:
        base_ctx = enhance_exec.build_ctx(description)
        for item in contexts:
            extra = enhance_exec.run_context(item, description, base_ctx)
            parts.append(f"### 检索资料：{item['name']}\n{extra}")
    return "\n\n---\n\n".join(p for p in parts if p.strip())


# ---------------------------------------------------------------------------
# 后端调度
# ---------------------------------------------------------------------------

def _call_local(vlm_mode: str, system: str, prompt: str,
                image_files: list[tuple[str, str]], options: dict, seed: int) -> str:
    """本地后端：复用 lib.prompt.generate_text（api / ollama / llama-server）。"""
    from .prompt import generate_text  # 惰性导入，规避加载顺序问题

    image_path = image_files[-1][0] if image_files else ""
    return generate_text(
        prompt=prompt, system=system, image_path=image_path,
        seed=seed, vlm_mode=vlm_mode, options=options,
    )


def _call_webchat(site: str, system: str, prompt: str,
                  image_urls: list[str], chat_id: str) -> tuple[str, str]:
    """网页桥接后端：webchat_cdp.complete（多轮 reuse + keep_session）。

    返回 (text, chat_id)。首次调用（无 chat_id）自动新开会话并在返回中带出。
    """
    from . import webchat_cdp  # 惰性导入

    result = webchat_cdp.complete(
        system=system if not chat_id else "",  # 新会话注入 system；reuse 时网页上下文已含
        prompt=prompt,
        expect_json=False,
        timeout_s=_PROXY_TIMEOUT_S,
        site=site,
        session_mode="reuse" if chat_id else "new",
        chat_id=chat_id,
        keep_session=True,
        images=list(image_urls) if image_urls else None,
    )
    if not result.get("ok"):
        raise RuntimeError(str(result.get("error") or "网页会话生成失败"))
    return str(result.get("text") or ""), str(result.get("chat_id") or chat_id or "")


def chat_completions_impl(data: dict) -> dict:
    """同步实现（线程执行器内调用）。返回 OpenAI 响应 dict；失败 raise。"""
    messages = data.get("messages")
    if not isinstance(messages, list) or not messages:
        raise ProxyError("messages 不能为空")

    if data.get("stream"):
        raise ProxyError("暂不支持 stream=true（恒返回完整 JSON）")

    backend_raw = str(data.get("backend") or "").strip().lower()
    model_raw = str(data.get("model") or "").strip().lower()
    backend = backend_raw or model_raw
    site = ""
    if _WEBCHAT_RE.match(backend):
        from . import webchat_cdp  # 惰性导入
        site = webchat_cdp.normalize_site(_WEBCHAT_RE.match(backend).group(1))
        vlm_mode = ""
    elif backend in _LOCAL_BACKENDS:
        vlm_mode = _LOCAL_BACKENDS[backend]
    else:
        raise ProxyError(
            f"未知 backend：「{backend or '(空)'}」；支持 api / ollama / llama-server / strata / "
            "webchat:deepseek|doubao|qwen（也可放在 model 字段）")

    options = data.get("options") if isinstance(data.get("options"), dict) else {}
    options = {
        "provider": str(options.get("provider") or "GLM"),
        "api_key": str(options.get("api_key") or ""),
        "ollama_model": str(options.get("ollama_model") or ""),
        "ollama_base_url": str(options.get("ollama_base_url") or ""),
        "gguf_path": str(options.get("gguf_path") or ""),
        "mmproj_path": str(options.get("mmproj_path") or ""),
        "strata_model": str(options.get("strata_model") or ""),
    }
    seed = int(data.get("seed") or 42)
    chat_id = str(data.get("chat_id") or data.get("chatId") or "").strip()

    systems, turns, image_urls = parse_messages(messages)
    if not turns:
        raise ProxyError("messages 中缺少 user 内容")

    docs, contexts, scripts, unknown = _resolve_skills(data.get("skills"))
    if unknown:
        raise ProxyError(f"未知增强技能 id：{', '.join(unknown)}")

    last_user = _last_user_text(turns)
    image_files: list[tuple[str, str]] = []
    try:
        if site:
            prompt = last_user
            text, chat_id = _call_webchat(site, build_system(systems, docs, contexts, last_user),
                                          prompt, image_urls, chat_id)
        else:
            if image_urls:
                image_files = decode_image_files(image_urls)
            system = build_system(systems, docs, contexts, last_user)
            text = _call_local(vlm_mode, system, build_local_transcript(turns),
                               image_files, options, seed)
            chat_id = ""
    finally:
        _cleanup_images(image_files)

    if scripts:
        ctx = enhance_exec.build_ctx(last_user)
        text, applied = enhance_exec.run_scripts(scripts, text, ctx)
    else:
        applied = []

    now = int(time.time())
    return {
        "id": f"chatcmpl-mrd-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": now,
        "model": backend or "llama-server",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "chat_id": chat_id,
        "applied_scripts": applied,
    }


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

@_route("post", f"{API_PREFIX}/spa/proxy/v1/chat/completions")
async def spa_proxy_chat_completions(request: web.Request) -> web.Response:
    """OpenAI 兼容 chat/completions 端点（见模块 docstring 请求契约）。"""
    try:
        try:
            data = await request.json()
        except Exception:
            data = {}
        if not isinstance(data, dict):
            raise ProxyError("请求体必须是 JSON 对象")
        result = await asyncio.to_thread(chat_completions_impl, data)
        return web.json_response(result)
    except ProxyError as e:
        return web.json_response({
            "error": {"message": str(e), "type": "invalid_request_error"},
            "success": False,
        }, status=400)
    except (ValueError, RuntimeError) as e:
        # 技能脚本超时 / 网页风控 / 后端连接失败等可预期错误 → 502 语义
        return web.json_response({
            "error": {"message": str(e), "type": "upstream_error"},
            "success": False,
        }, status=502)
    except Exception as e:
        traceback.print_exc()
        return web.json_response({
            "error": {"message": str(e), "type": "internal_error"},
            "success": False,
        }, status=500)


@_route("get", f"{API_PREFIX}/spa/proxy/v1/models")
async def spa_proxy_models(request: web.Request) -> web.Response:
    """模型列表（OpenAI 兼容）：一个伪模型对应一种后端，便于客户端下拉选择。"""
    now = int(time.time())
    ids = list(_LOCAL_BACKENDS.keys()) + [f"webchat:{s}" for s in ("deepseek", "doubao", "qwen")]
    return web.json_response({
        "object": "list",
        "data": [{"id": i, "object": "model", "created": now, "owned_by": "minimax-ref-director"} for i in ids],
    })
