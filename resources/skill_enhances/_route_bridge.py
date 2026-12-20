"""通用路由型技能包桥接（中间件内置文件，不属于任何技能包）。

背景：部分 Agent 形态技能包（如 fight-video-create）的 SKILL.md 用指令式语言
要求 LLM 自己执行 ``scripts/route_reference.py`` 做检索/读正文，这类命令在纯
聊天增强环境（api / ollama / 网页桥接）中无法执行，还会被部分后端（如 DeepSeek）
识别为指令注入直接拒答。

桥接方式（不改技能包内任何文件）：
- enhance_exec.manifest() 检测到技能包内存在 ``scripts/route_reference.py`` 且
  seed 条目未声明 context_script 时，自动把本文件登记为该技能的 context_script；
- build_context(description, ctx) 在 LLM 调用前运行：对技能包支持的各 scope
  逐一调用其检索 CLI，自动选取排名第一候选并 ``--read`` 读取正文，整理为文本
  返回；返回值由调用方拼进 system 指令，LLM 无需也不再执行任何命令。

CLI 约定（与 fight-video-create 一致的通用路由协议）：
- ``route_reference.py <scope> --query "..."`` → stdout 输出 JSON（含 primary /
  eligible / available 等字段）；
- ``route_reference.py --read <scope>/<id>`` → stdout 输出该条完整正文；
- 退出码不作为失败依据（部分实现以 SystemExit 文本承载输出）。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys

_SCOPES = ("scenes", "design", "moves", "skills", "scripts")
_QUERY_MAX = 300          # 送入检索的描述截断长度（字符）
_BODY_MAX = 6000          # 单条正文注入上限（字符）
_PROC_TIMEOUT = 20.0      # 单次 CLI 调用超时（秒）


def _script_path(ctx: dict) -> str:
    root = str(ctx.get("skill_root") or "").strip()
    if not root:
        raise RuntimeError("路由桥接缺少 skill_root（manifest 未登记技能包目录）")
    script = os.path.join(root, "scripts", "route_reference.py")
    if not os.path.isfile(script):
        raise RuntimeError(f"检索脚本不存在：{script}")
    return script


def _cli(script: str, args: list[str]) -> str:
    """跑技能包检索 CLI，合并 stdout/stderr 文本；超时/异常返回空串。"""
    try:
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", script, *args],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=_PROC_TIMEOUT, cwd=os.path.dirname(script),
        )
    except Exception:
        return ""
    out = (proc.stdout or "").strip()
    if not out:
        out = (proc.stderr or "").strip()
    return out


def _search(script: str, scope: str, query: str) -> dict | None:
    raw = _cli(script, [scope, "--query", query])
    if not raw:
        return None
    try:
        data = json.loads(raw)
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _read(script: str, ref: str) -> str:
    body = _cli(script, ["--read", ref])
    return body[:_BODY_MAX]


def _hit_words(entry: dict) -> str:
    words = entry.get("matched_keywords") or []
    return "、".join(str(w) for w in words if str(w).strip()) or "-"


def _scope_section(script: str, scope: str, query: str) -> str:
    data = _search(script, scope, query)
    if data is None:
        return f"### 检索 scope：{scope}\n（检索 CLI 无输出，跳过）"

    prim = data.get("primary") if isinstance(data.get("primary"), dict) else {}
    elig = [e for e in (data.get("eligible") or []) if isinstance(e, dict)]
    head = [f"### 检索 scope：{scope}（中间件自动检索并选取第一名候选，无需确认）"]
    if data.get("weak_fallback"):
        head.append("（弱回退：全库无更强关键词命中，结果区分度低）")

    target = prim or (elig[0] if elig else None)
    if target is None:
        head.append("关键词零命中：该部分将由智能体按用户构想原创设计，不引用资料。")
        return "\n".join(head)

    others = [e for e in elig if e.get("id") != target.get("id")][:2]
    head.append(
        f"选用候选：{target.get('name')}（id={target.get('id')}，"
        f"命中词={_hit_words(target)}）"
    )
    for e in others:
        head.append(f"可选参考：{e.get('name')}（id={e.get('id')}，命中词={_hit_words(e)}）")

    ref = f"{scope}/{target.get('id')}"
    body = _read(script, ref)
    if body:
        head.append(f"候选正文（{ref}，已截断至 {_BODY_MAX} 字符）：")
        head.append(body)
    else:
        head.append(f"正文读取失败或为空（{ref}），按零命中原创处理，不得伪造正文。")
    return "\n".join(head)


def build_context(description: str, ctx: dict) -> str:
    """enhance_exec 协议入口：预检索结果文本（拼入 system 指令）。"""
    script = _script_path(ctx)
    query = " ".join(str(description or "").split())[:_QUERY_MAX] or "战斗设计"
    parts = [
        "【运行环境说明（中间件注入）】本环境为单轮提示词增强：无命令执行、无文件推送、"
        "无多轮确认能力。技能资料已由中间件调用检索脚本预取并直接注入下文，"
        "请直接依据注入资料完成创作输出；不要尝试执行任何命令、不要要求推送文件、"
        "不要输出等待用户确认的多轮流程。",
    ]
    for scope in _SCOPES:
        parts.append(_scope_section(script, scope, query))
    return "\n\n".join(p for p in parts if p.strip())
