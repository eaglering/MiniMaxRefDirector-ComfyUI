"""提示词增强技能池运行时（resources/skill_enhances）。

从 spa_server.py 下沉的共用实现：seed.json 清单读取、路径校验、script /
context_script 加载与链式执行。供三处复用：
- spa_server.py 的 skill_enhances 系列路由（列表 / 文档 / prompt_enhance）
- lib/skill_market.py（市场安装时生成/校验 seed.json 条目）
- lib/proxy_api.py（中间代理对回复做 script 本地后处理）

文件式管理约定（seed.json）：
- id 全局唯一；doc = md 文档（注入 system 指令）；script = py 脚本（LLM 生成后
  链式执行 run(text, ctx) -> str）；context_script = py 脚本（LLM 生成前执行
  build_context(description, ctx) -> str，返回值拼入 system）。
- 路径相对本目录，支持子目录技能包；增删技能改清单 + 放文件即可，无需重启。
"""

from __future__ import annotations

import concurrent.futures
import importlib.util
import json
import logging
import os

log = logging.getLogger(__name__)

_SKILL_ENHANCES_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "resources", "skill_enhances",
)

ENHANCE_DOC_MAX = 200_000          # md 全文上限（字符）
ENHANCE_SCRIPT_TIMEOUT = 30.0      # 单个脚本执行超时（秒）
CONTEXT_TIMEOUT = ENHANCE_SCRIPT_TIMEOUT * 2  # context_script 含预检索，超时翻倍


def skill_enhances_dir() -> str:
    """skill_enhances 根目录绝对路径。"""
    return _SKILL_ENHANCES_DIR


def enhance_rel_path(rel: str) -> str | None:
    """校验相对路径（仅允许本目录内、非绝对、无 .. 穿越），返回全路径。"""
    rel = str(rel or "").strip().replace("\\", "/")
    if not rel or os.path.isabs(rel) or ".." in rel.split("/"):
        return None
    full = os.path.join(_SKILL_ENHANCES_DIR, *rel.split("/"))
    if not os.path.realpath(full).startswith(os.path.realpath(_SKILL_ENHANCES_DIR)):
        return None
    return full


def manifest() -> list[dict]:
    """读取 seed.json 技能清单（校验 doc/script 文件存在，路径穿越条目剔除）。

    返回条目含内部字段 _doc/_script/_context（全路径），对外用 public() 剥离。
    """
    path = os.path.join(_SKILL_ENHANCES_DIR, "seed.json")
    try:
        with open(path, encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        log.warning("[SPA] skill_enhances seed.json 读取失败", exc_info=True)
        return []
    items = data if isinstance(data, list) else (data.get("skills") or [])
    out: list[dict] = []
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip()
        if not sid:
            continue
        doc_full = enhance_rel_path(str(it.get("doc") or "")) if it.get("doc") else None
        script_full = enhance_rel_path(str(it.get("script") or "")) if it.get("script") else None
        context_full = enhance_rel_path(str(it.get("context_script") or "")) if it.get("context_script") else None
        out.append({
            "id": sid,
            "name": str(it.get("name") or sid),
            "description": str(it.get("description") or ""),
            "tags": [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()],
            "hasDoc": bool(doc_full) and os.path.isfile(doc_full),
            "hasScript": bool(script_full) and os.path.isfile(script_full),
            "hasContext": bool(context_full) and os.path.isfile(context_full),
            "_doc": doc_full or "",        # 内部字段：doc 全路径（列表路由剥离）
            "_script": script_full or "",  # 内部字段：script 全路径（列表路由剥离）
            "_context": context_full or "",  # 内部字段：context_script 全路径（列表路由剥离）
        })
    return out


def public(item: dict) -> dict:
    """剥掉内部路径字段后的技能条目（返回前端）。"""
    return {k: v for k, v in item.items() if not k.startswith("_")}


def doc_content(full_path: str) -> str:
    """读取 md 全文（超出上限截断）。"""
    with open(full_path, encoding="utf-8-sig") as f:
        return f.read(ENHANCE_DOC_MAX)


def _checked_full(item: dict, key: str, label: str) -> str:
    """取清单条目的内部全路径字段，并复核确实位于 skill_enhances 目录内。"""
    full = str(item.get(key) or "")
    if not full or not os.path.isfile(full) \
            or not os.path.realpath(full).startswith(os.path.realpath(_SKILL_ENHANCES_DIR)):
        raise RuntimeError(f"技能「{item['name']}」{label} 路径非法")
    return full


def _load_script_fn(full_path: str):
    """importlib 加载脚本技能，返回 run(text, ctx) 函数（每次请求重新加载，支持热改）。"""
    spec = importlib.util.spec_from_file_location(
        f"mrd_skill_enhance_{abs(hash(full_path))}", full_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"脚本加载失败：{full_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "run", None)
    if not callable(fn):
        raise ValueError("脚本缺少 run(text, ctx) 函数")
    return fn


def run_context(item: dict, description: str, ctx: dict) -> str:
    """执行技能的 context_script（build_context(description, ctx) -> str），超时/异常即抛错。

    检索型技能（如 fight-video-create-skill）在 LLM 调用前运行，返回值拼接进
    system 指令，让单轮增强也能使用需要预检索的技能资料。
    """
    full = _checked_full(item, "_context", "context_script")
    spec = importlib.util.spec_from_file_location(
        f"mrd_skill_enhance_ctx_{abs(hash(full))}", full)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"context_script 加载失败：{full}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    fn = getattr(mod, "build_context", None)
    if not callable(fn):
        raise ValueError("context_script 缺少 build_context(description, ctx) 函数")
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(fn, description, ctx)
        try:
            return str(future.result(timeout=CONTEXT_TIMEOUT))
        except concurrent.futures.TimeoutError as exc:
            raise RuntimeError(
                f"技能「{item['name']}」检索超时（>{CONTEXT_TIMEOUT:.0f}s）") from exc


def run_scripts(scripts: list[dict], text: str, ctx: dict) -> tuple[str, list[str]]:
    """按选择顺序链式执行脚本技能；单个超时/异常即中断并抛错（消息透传前端）。"""
    applied: list[str] = []
    for item in scripts:
        full = _checked_full(item, "_script", "script")
        fn = _load_script_fn(full)
        call_ctx = {**ctx, "skill_id": item["id"], "skill_name": item["name"]}
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(fn, text, call_ctx)
            try:
                out = future.result(timeout=ENHANCE_SCRIPT_TIMEOUT)
            except concurrent.futures.TimeoutError as exc:
                raise RuntimeError(
                    f"脚本技能「{item['name']}」执行超时（>{ENHANCE_SCRIPT_TIMEOUT:.0f}s）") from exc
        text = str(out)
        applied.append(item["id"])
    return text, applied


def build_ctx(description: str, extra: dict | None = None) -> dict:
    """构造传给脚本技能的 ctx（与 spa_server prompt_enhance 语义一致）。"""
    base = {"description": str(description or "")}
    base.update(extra or {})
    return base
