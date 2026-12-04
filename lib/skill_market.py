"""技能市场：market.json 清单 + zip 手动安装/卸载 + seed.json 注入。

分发模式：download 字段为网盘地址，用户在浏览器自行下载 zip 后经 SPA 上传安装
（multipart file + id，或自定义导入表单），服务端不做网络下载。

安装流程：
1. 校验 id（市场模式须在 market.json 中；自定义模式须符合 [A-Za-z0-9_-]{1,64}）
2. zip 安全校验（条目不得绝对路径 / .. 穿越；总大小上限）
3. 解压到 resources/skill_enhances/<id>/（zip 内单一顶层目录时自动剥离）
4. 生成 seed.json 条目：优先读包内 meta.json（id/name/description/tags/doc/
   script/context_script），缺省扫描包内 md/py 自动推导相对路径
5. 原子写回 seed.json（保留 note 与既有条目；id 重复报错）

卸载流程：仅允许删除「子目录技能包」条目（doc/script 路径含目录层级），防止
误删 general-enhance.md / upper_case_demo.py 等内置顶层文件技能。
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import zipfile

from . import enhance_exec

log = logging.getLogger(__name__)

_SKILL_ROOT = enhance_exec.skill_enhances_dir()
_MARKET_PATH = os.path.join(_SKILL_ROOT, "market.json")
_SEED_PATH = os.path.join(_SKILL_ROOT, "seed.json")

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ZIP_MAX_BYTES = 512 * 1024 * 1024   # zip 上限 512MB
_ZIP_MAX_ENTRIES = 20_000

# 官方市场清单远端地址（SPA「更新插件」按钮的数据源）
_MARKET_REMOTE_URL = (
    "https://raw.githubusercontent.com/eaglering/MiniMaxRefDirector-ComfyUI/"
    "refs/heads/main/resources/skill_enhances/market.json"
)
_MARKET_DOWNLOAD_MAX = 5 * 1024 * 1024  # 远端 market.json 上限 5MB
_MARKET_TIMEOUT = 30.0


class MarketError(ValueError):
    """安装/卸载失败（消息直接透传前端）。"""


# ---------------------------------------------------------------------------
# seed.json 读写（原子替换）
# ---------------------------------------------------------------------------

def _read_seed() -> tuple[dict | list, list]:
    """读 seed.json，返回 (原始顶层结构, skills 列表)。读失败视为空池。"""
    try:
        with open(_SEED_PATH, encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        return {"note": "", "skills": []}, []
    items = data if isinstance(data, list) else (data.get("skills") or [])
    return data, [it for it in items if isinstance(it, dict)]


def _write_seed(top: dict | list, skills: list[dict]) -> None:
    """原子写回 seed.json（临时文件 + os.replace，防写入中断损坏）。"""
    if isinstance(top, list):
        out = skills
    else:
        out = {**(top or {}), "skills": skills}
    tmp = _SEED_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, _SEED_PATH)


def seed_entry_paths(entry: dict) -> list[str]:
    """seed 条目中登记的相对路径列表（doc/script/context_script）。"""
    return [str(entry.get(k) or "") for k in ("doc", "script", "context_script")
            if str(entry.get(k) or "").strip()]


# ---------------------------------------------------------------------------
# 市场清单
# ---------------------------------------------------------------------------

def _installed_manifest() -> list[dict]:
    return [s for s in enhance_exec.manifest()
            if s["hasDoc"] or s["hasScript"] or s["hasContext"]]


def _entry_is_packaged(entry: dict) -> bool:
    """条目是否为子目录技能包（任一路径含目录层级）→ 可卸载。"""
    return any("/" in p.replace("\\", "/") for p in seed_entry_paths(entry))


def read_market() -> dict:
    """市场清单：market.json 条目 + installed 状态；seed.json 中不在 market.json
    的子目录技能包作为「自定义」条目追加。"""
    installed = _installed_manifest()
    installed_ids = {s["id"] for s in installed}

    market_skills: list[dict] = []
    try:
        with open(_MARKET_PATH, encoding="utf-8-sig") as f:
            data = json.load(f)
    except Exception:
        log.warning("[SPA] market.json 读取失败（不存在或非法）", exc_info=True)
        data = {}
    items = data if isinstance(data, list) else (data.get("skills") or [])
    for it in items:
        if not isinstance(it, dict):
            continue
        sid = str(it.get("id") or "").strip()
        if not sid:
            continue
        market_skills.append({
            "id": sid,
            "name": str(it.get("name") or sid),
            "thumbnail": str(it.get("thumbnail") or ""),
            "description": str(it.get("description") or ""),
            "tags": [str(t).strip() for t in (it.get("tags") or []) if str(t).strip()],
            "download": str(it.get("download") or ""),
            "installed": sid in installed_ids,
            "source": "market",
        })

    market_ids = {s["id"] for s in market_skills}
    custom_skills: list[dict] = []
    for s in installed:
        if s["id"] in market_ids:
            continue
        raw_entry = _seed_entry_by_id(s["id"])
        if raw_entry is not None and not _entry_is_packaged(raw_entry):
            continue  # 顶层文件技能（内置示例），不进市场列表
        custom_skills.append({
            "id": s["id"],
            "name": s["name"],
            "thumbnail": "",
            "description": s["description"],
            "tags": s["tags"],
            "download": "",
            "installed": True,
            "source": "custom",
        })

    return {
        "note": str(data.get("note") or "") if isinstance(data, dict) else "",
        "skills": market_skills + custom_skills,
    }


def _seed_entry_by_id(sid: str) -> dict | None:
    _, skills = _read_seed()
    return next((e for e in skills if str(e.get("id") or "").strip() == sid), None)


# ---------------------------------------------------------------------------
# 安装
# ---------------------------------------------------------------------------

def _validate_zip(zf: zipfile.ZipFile) -> None:
    """zip 安全校验：条目路径不得穿越；数量/大小上限。"""
    names = zf.namelist()
    if not names:
        raise MarketError("zip 内没有文件")
    if len(names) > _ZIP_MAX_ENTRIES:
        raise MarketError(f"zip 内文件数超过上限（>{_ZIP_MAX_ENTRIES}）")
    total = 0
    for info in zf.infolist():
        norm = info.filename.replace("\\", "/")
        if os.path.isabs(norm) or norm.startswith("/") or ".." in norm.split("/"):
            raise MarketError(f"zip 条目路径非法（疑似路径穿越）：{info.filename}")
        total += info.file_size
        if total > _ZIP_MAX_BYTES:
            raise MarketError(f"zip 解压总大小超过上限（>{_ZIP_MAX_BYTES // (1024 * 1024)}MB）")


def _strip_common_root(names: list[str]) -> str:
    """所有条目共享单一顶层目录时返回该目录名（含尾 /），否则返回空串。"""
    tops = {n.replace("\\", "/").split("/", 1)[0] for n in names if n.strip()}
    if len(tops) == 1:
        top = next(iter(tops))
        if any("/" in n.replace("\\", "/") for n in names if n.strip()):
            return top + "/"
    return ""


def _scan_package_entry(root: str) -> dict:
    """扫描解压后的技能包目录，自动推导 seed.json 条目（meta.json 优先）。"""
    meta_path = os.path.join(root, "meta.json")
    if os.path.isfile(meta_path):
        try:
            with open(meta_path, encoding="utf-8-sig") as f:
                meta = json.load(f)
            if isinstance(meta, dict) and meta.get("id"):
                return meta
        except Exception:
            log.warning("[SPA] 技能包 meta.json 解析失败，回落自动扫描", exc_info=True)

    md_files: list[str] = []
    py_files: list[str] = []
    for dirpath, _dirnames, filenames in os.walk(root):
        for fn in filenames:
            rel = os.path.relpath(os.path.join(dirpath, fn), root).replace("\\", "/")
            low = fn.lower()
            if low.endswith(".md"):
                md_files.append(rel)
            elif low.endswith(".py"):
                py_files.append(rel)

    entry: dict = {}
    # doc：SKILL.md 优先，其次浅层 md
    md_files.sort(key=lambda p: (p.count("/"), 0 if p.lower().endswith("skill.md") else 1, p))
    if md_files:
        entry["doc"] = md_files[0]
    # script / context_script：扫描 py 内容
    for rel in py_files:
        try:
            with open(os.path.join(root, rel), encoding="utf-8-sig", errors="ignore") as f:
                src = f.read(200_000)
        except Exception:
            continue
        if "def build_context(" in src and not entry.get("context_script"):
            entry["context_script"] = rel
        if "def run(" in src and not entry.get("script"):
            entry["script"] = rel
    return entry


def install_zip(file_bytes: bytes, sid: str, *, custom: bool = False,
                name: str = "", description: str = "", tags: str = "") -> dict:
    """安装技能包 zip：解压到 <id>/ 并注入 seed.json。返回生成的 seed 条目。

    custom=False（市场模式）：id 必须在 market.json 中，name/description/tags
    取 market.json 值（入参仅作缺省）。
    custom=True（自定义导入）：id 由用户填写并校验，name 必填。
    """
    file_bytes = file_bytes or b""
    if not file_bytes:
        raise MarketError("缺少 zip 文件内容")
    if len(file_bytes) > _ZIP_MAX_BYTES:
        raise MarketError(f"zip 超过大小上限（{_ZIP_MAX_BYTES // (1024 * 1024)}MB）")

    sid = str(sid or "").strip()
    if not custom:
        market = read_market()
        market_item = next((s for s in market["skills"]
                            if s["source"] == "market" and s["id"] == sid), None)
        if market_item is None:
            raise MarketError(f"市场清单中不存在技能 id：{sid or '(空)'}")
        name = name or market_item["name"]
        description = description or market_item["description"]
        tags = tags or ",".join(market_item["tags"])
    else:
        if not _ID_RE.match(sid):
            raise MarketError("技能 id 只能包含字母/数字/下划线/连字符（1-64 位）")
        if not str(name or "").strip():
            raise MarketError("自定义导入必须填写技能名称")

    existing = _seed_entry_by_id(sid)
    if existing is not None:
        raise MarketError(f"技能 id「{sid}」已存在于 seed.json，请先卸载或更换 id")
    target = os.path.join(_SKILL_ROOT, sid)
    if os.path.exists(target):
        raise MarketError(f"目录已存在：{sid}/，请先卸载该技能或手动清理目录")

    # 读 seed 顶层结构（安装失败时不落盘）
    top, skills = _read_seed()

    import tempfile
    try:
        zf = zipfile.ZipFile(io.BytesIO(file_bytes))
        _validate_zip(zf)
        prefix = _strip_common_root(zf.namelist())
        os.makedirs(target, exist_ok=True)
        for info in zf.infolist():
            norm = info.filename.replace("\\", "/")
            if norm.endswith("/"):
                continue
            rel = norm[len(prefix):] if prefix and norm.startswith(prefix) else norm
            if not rel or rel.startswith("/"):
                continue
            dst = os.path.realpath(os.path.join(target, *rel.split("/")))
            if not dst.startswith(os.path.realpath(target) + os.sep):
                raise MarketError(f"zip 条目路径非法：{info.filename}")
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            with zf.open(info) as src, open(dst, "wb") as out:
                shutil.copyfileobj(src, out)
    except zipfile.BadZipFile as e:
        raise MarketError("文件不是合法的 zip 压缩包") from e
    except MarketError:
        shutil.rmtree(target, ignore_errors=True)
        raise
    except Exception as e:
        shutil.rmtree(target, ignore_errors=True)
        raise MarketError(f"解压失败：{e}") from e

    # 生成 seed 条目：扫描结果相对 skill_enhances 目录（<id>/...）
    scanned = _scan_package_entry(target)
    entry: dict = {
        "id": sid,
        "name": str(name or "").strip() or str(scanned.get("name") or sid),
        "description": str(description or "").strip() or str(scanned.get("description") or ""),
        "tags": [t.strip() for t in str(tags or "").split(",") if t.strip()]
                or [str(t).strip() for t in (scanned.get("tags") or []) if str(t).strip()],
    }
    if not entry["tags"]:
        entry.pop("tags")
    for key in ("doc", "script", "context_script"):
        val = str(scanned.get(key) or "").strip().replace("\\", "/")
        if val:
            full = enhance_exec.enhance_rel_path(f"{sid}/{val}")
            if full is None or not os.path.isfile(full):
                log.warning("[SPA] 技能包 %s 的 %s 文件缺失：%s（跳过该字段）", sid, key, val)
                continue
            entry[key] = f"{sid}/{val}"
    if not any(k in entry for k in ("doc", "script", "context_script")):
        shutil.rmtree(target, ignore_errors=True)
        raise MarketError("技能包内未找到可用的 md 文档或 py 脚本（至少需要一个）")

    skills.append(entry)
    try:
        _write_seed(top, skills)
    except Exception as e:
        raise MarketError(f"seed.json 写入失败：{e}") from e
    log.info("[SPA] 技能市场安装成功：%s（%s）", sid, entry["name"])
    return entry


# ---------------------------------------------------------------------------
# 卸载
# ---------------------------------------------------------------------------

def uninstall(sid: str) -> str:
    """卸载技能包：删目录 + seed.json 移除条目。返回被删除的目录相对路径。"""
    sid = str(sid or "").strip()
    top, skills = _read_seed()
    entry = next((e for e in skills if str(e.get("id") or "").strip() == sid), None)
    if entry is None:
        raise MarketError(f"seed.json 中不存在技能 id：{sid}")

    paths = seed_entry_paths(entry)
    if not _entry_is_packaged(entry):
        raise MarketError(
            f"技能「{entry.get('name') or sid}」是内置顶层文件技能，不支持市场卸载")

    # 包目录 = 首个路径的首段目录；必须真实存在于 skill_enhances 内
    pkg_dir = ""
    for p in paths:
        parts = p.replace("\\", "/").split("/")
        if len(parts) > 1 and parts[0]:
            pkg_dir = parts[0]
            break
    if not pkg_dir:
        raise MarketError("无法定位技能包目录")
    pkg_full = os.path.realpath(os.path.join(_SKILL_ROOT, pkg_dir))
    if not pkg_full.startswith(os.path.realpath(_SKILL_ROOT) + os.sep) \
            or not os.path.isdir(pkg_full):
        raise MarketError(f"技能包目录不存在或非法：{pkg_dir}/")

    skills = [e for e in skills if e is not entry]
    shutil.rmtree(pkg_full, ignore_errors=True)
    _write_seed(top, skills)
    log.info("[SPA] 技能市场卸载完成：%s（%s/）", sid, pkg_dir)
    return f"{pkg_dir}/"


# ---------------------------------------------------------------------------
# 市场清单更新（远端 market.json 覆盖本地）
# ---------------------------------------------------------------------------

def update_market() -> dict:
    """从官方仓库下载最新 market.json 覆盖本地文件。

    - 下载前校验：内容必须为合法 JSON，且为顶层 dict（含 skills 列表）或列表；
    - 覆盖前旧文件备份为 market.json.bak；写入用临时文件 + os.replace 原子替换；
    - 返回 {note, count, added, removed}：added/removed 为与本地清单的 id 差集。
    """
    import urllib.request

    last_err: Exception | None = None
    raw = b""
    for attempt in (1, 2):  # GitHub raw 直连易被重置：失败重试一次
        req = urllib.request.Request(
            _MARKET_REMOTE_URL,
            headers={"User-Agent": "MiniMaxRefDirector-ComfyUI"},
        )
        try:
            with urllib.request.urlopen(req, timeout=_MARKET_TIMEOUT) as resp:
                raw = resp.read(_MARKET_DOWNLOAD_MAX + 1)
            break
        except Exception as e:
            last_err = e
    if not raw:
        raise MarketError(
            "下载远端 market.json 失败（已重试）："
            f"{last_err}。GitHub raw 直连常被网络重置，"
            "可设置环境变量 HTTPS_PROXY 后重启 ComfyUI 再试。"
        ) from last_err
    if len(raw) > _MARKET_DOWNLOAD_MAX:
        raise MarketError("远端 market.json 超出大小上限（5MB）")
    try:
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise MarketError(f"远端 market.json 不是合法 JSON：{e}") from e
    if isinstance(data, dict):
        items = data.get("skills") or []
    elif isinstance(data, list):
        items = data
    else:
        items = None
    if not isinstance(items, list):
        raise MarketError("远端 market.json 结构非法：缺少 skills 列表")
    clean = [it for it in items if isinstance(it, dict) and str(it.get("id") or "").strip()]
    if not clean:
        raise MarketError("远端 market.json 中没有任何有效技能条目")

    # 与本地清单的差集（供前端展示更新摘要）
    _, old_skills = _read_seed()
    old_ids = {str(s.get("id") or "").strip() for s in old_skills}
    new_ids = {str(s.get("id") or "").strip() for s in clean}

    # 备份旧文件 + 原子替换
    if os.path.isfile(_MARKET_PATH):
        shutil.copy2(_MARKET_PATH, _MARKET_PATH + ".bak")
    tmp = _MARKET_PATH + ".tmp"
    out = data if isinstance(data, dict) else clean
    if isinstance(out, dict):
        out = {**out, "skills": clean}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, _MARKET_PATH)
    log.info("[SPA] 市场清单已从远端更新：%d 条（新增 %s / 移除 %s）",
             len(clean), sorted(new_ids - old_ids), sorted(old_ids - new_ids))
    return {
        "note": str(data.get("note") or "") if isinstance(data, dict) else "",
        "count": len(clean),
        "added": sorted(new_ids - old_ids),
        "removed": sorted(old_ids - new_ids),
    }
