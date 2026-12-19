// Excel 分镜/主体导入：模板生成、SheetJS 解析、媒体按路径登记、H3 逐镜转换、共享写入。
// 模板与解析共用同一份列定义（表头别名），保证「下载模板 → 填写 → 导入」闭环一致。

import { postJSON, importMediaByPath } from "../api/client.js";
import { normalizeH3Json } from "./llm.js";
import { genId, secondsToFrames } from "./media.js";
import {
  makeSubject, nextChildName, REF_CHILD_CAP, REF_TYPE_RELATIONSHIPS,
  SUBJECT_TYPES, refDefaultRelationship, isChildSubject,
} from "../constants/subject.js";

export const SHOT_SHEET_ALIASES = ["分镜", "storyboard", "timeline"];
export const SUBJECT_SHEET_ALIASES = ["主体", "subjects"];

// 分镜列定义：分镜参数全部展开为独立列（不使用 JSON 文本）。
// media 标记则该列按服务器路径登记；field 为写入 segment 的键。
export const SHOT_COLUMNS = [
  { key: "prompt", header: "提示词", aliases: ["提示词", "prompt", "用户提示词", "正文"], sample: "中景，50mm标准焦段，侧45度平视机位，缓慢推近，<@琼娜>抬手施法" },
  { key: "firstFramePrompt", header: "首帧提示词", aliases: ["首帧提示词", "首帧图提示词", "first_frame_prompt"], sample: "" },
  { key: "lastFramePrompt", header: "尾帧提示词", aliases: ["尾帧提示词", "尾帧图提示词", "last_frame_prompt"], sample: "" },
  { key: "imageFile", header: "首帧图路径", aliases: ["首帧图路径", "首帧图", "首帧参考图"], sample: "", media: "image", field: "imageFile" },
  { key: "firstFrameVideo", header: "首帧视频路径", aliases: ["首帧视频路径", "首帧引导视频"], sample: "", media: "video", field: "firstFrameVideo" },
  { key: "lastFrameFile", header: "尾帧图路径", aliases: ["尾帧图路径", "尾帧图", "尾帧参考图"], sample: "", media: "image", field: "lastFrameFile" },
  { key: "lastFrameVideo", header: "尾帧视频路径", aliases: ["尾帧视频路径", "尾帧引导视频"], sample: "", media: "video", field: "lastFrameVideo" },
  { key: "durationSeconds", header: "时长(秒)", aliases: ["时长(秒)", "时长", "duration", "duration_seconds"], sample: 5 },
  { key: "guideStrength", header: "引导强度", aliases: ["引导强度", "guide_strength", "guidestrength"], sample: 22 },
  { key: "firstFrameSource", header: "首帧来源", aliases: ["首帧来源", "first_frame_source"], sample: "" },
  { key: "lastFrameSource", header: "尾帧来源", aliases: ["尾帧来源", "last_frame_source"], sample: "" },
  { key: "autoEndFrame", header: "自动生成尾帧", aliases: ["自动生成尾帧", "autoendframe"], sample: "是" },
  { key: "denoiseEnabled", header: "降噪启用", aliases: ["降噪启用", "denoise.enabled"], sample: "" },
  { key: "denoiseAlpha", header: "降噪Alpha", aliases: ["降噪alpha", "denoise.alpha"], sample: "" },
  { key: "denoiseAlphaEnd", header: "降噪Alpha终点", aliases: ["降噪alpha终点", "denoise.alpha_end"], sample: "" },
  { key: "denoiseRamp", header: "降噪Ramp", aliases: ["降噪ramp", "denoise.ramp"], sample: "" },
  { key: "denoiseSeed", header: "降噪Seed", aliases: ["降噪seed", "denoise.seed"], sample: "" },
  { key: "denoisePattern", header: "降噪Pattern", aliases: ["降噪pattern", "denoise.pattern"], sample: "" },
  { key: "denoiseGridMode", header: "降噪网格模式", aliases: ["降噪网格模式", "denoise.grid_mode"], sample: "" },
  { key: "denoiseBlockSize", header: "降噪块大小", aliases: ["降噪块大小", "denoise.block_size"], sample: "" },
];

export const SUBJECT_COLUMNS = [
  { key: "type", header: "类型", aliases: ["类型", "type", "主体类型"], sample: "Subject" },
  { key: "relationship", header: "关联关系", aliases: ["关联关系", "relationship", "关系"], sample: "fully_preserved" },
  { key: "name", header: "名称", aliases: ["名称", "name", "主体名称"], sample: "琼娜" },
  { key: "description", header: "描述", aliases: ["描述", "主体描述", "description"], sample: "身着法袍的年轻魔法师，<@魔法书>悬浮于身侧" },
  { key: "retention", header: "保持度", aliases: ["保持度", "保留描述", "retention"], sample: "" },
  { key: "references", header: "引用资源", aliases: ["引用资源", "引用", "references"], sample: "" },
];

const H3_KEYS = ["summary", "detailed_description", "overall_soundscape", "non_diegetic_music"];
const norm = (s) => String(s ?? "").trim().toLowerCase();

function columnIndex(headerRow, defs) {
  const map = {};
  for (const def of defs) {
    const aliases = def.aliases.map(norm);
    const idx = headerRow.findIndex((cell) => aliases.includes(norm(cell)));
    if (idx >= 0) map[def.key] = idx;
  }
  return map;
}

function findHeaderRow(rows, defs) {
  const allAliases = new Set(defs.flatMap((d) => d.aliases.map(norm)));
  for (let i = 0; i < Math.min(rows.length, 8); i++) {
    const row = rows[i] || [];
    const hits = row.filter((cell) => allAliases.has(norm(cell))).length;
    if (hits >= 2) return { rowIndex: i, map: columnIndex(row, defs) };
  }
  return { rowIndex: -1, map: {} };
}

function rowsToObjects(rows, defs) {
  const { rowIndex, map } = findHeaderRow(rows, defs);
  if (rowIndex < 0) return [];
  const out = [];
  for (let i = rowIndex + 1; i < rows.length; i++) {
    const row = rows[i] || [];
    if (row.every((c) => String(c ?? "").trim() === "")) continue;
    const obj = {};
    for (const def of defs) {
      const idx = map[def.key];
      obj[def.key] = idx === undefined ? "" : String(row[idx] ?? "").trim();
    }
    out.push(obj);
  }
  return out;
}

function findSheetRows(wb, aliases) {
  const names = wb.SheetNames || [];
  const targets = aliases.map(norm);
  const name = names.find((n) => targets.includes(norm(n)));
  if (!name) return null;
  const XLSX = wb.__XLSX;
  return XLSX.utils.sheet_to_json(wb.Sheets[name], { header: 1, defval: "", raw: false, blankrows: false });
}

export async function loadWorkbook(file) {
  const XLSX = await import("xlsx");
  const buf = await file.arrayBuffer();
  const wb = XLSX.read(buf, { type: "array" });
  wb.__XLSX = XLSX;
  return wb;
}

export function parseWorkbook(wb) {
  const shotRows = findSheetRows(wb, SHOT_SHEET_ALIASES);
  const subjectRows = findSheetRows(wb, SUBJECT_SHEET_ALIASES);
  return {
    shots: shotRows ? rowsToObjects(shotRows, SHOT_COLUMNS) : [],
    subjects: subjectRows ? rowsToObjects(subjectRows, SUBJECT_COLUMNS) : [],
    hasShotSheet: !!shotRows,
    hasSubjectSheet: !!subjectRows,
  };
}

function toBool(v, def = false) {
  const s = String(v ?? "").trim().toLowerCase();
  if (!s) return def;
  if (["是", "true", "1", "yes", "y", "开", "启用"].includes(s)) return true;
  if (["否", "false", "0", "no", "n", "关", "关闭"].includes(s)) return false;
  return def;
}

function toNumber(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n : undefined;
}

// 从一行分镜数据构造 segment（分镜参数已展开，逐字段写入，无 JSON 列）。
export function buildSegmentFromShot(raw, fps = 24, startFrames = 0) {
  const seg = {
    id: genId(), start: startFrames,
    length: Math.max(1, secondsToFrames(toNumber(raw.durationSeconds) ?? 5, fps)),
    prompt: String(raw.prompt || ""), type: "text", autoEndFrame: true,
    h3PromptJson: { summary: "", detailed_description: "", overall_soundscape: "", non_diegetic_music: "" },
    skills: {}, retention: {}, additionSubject: [],
    imageFile: "", videoFile: "", lastFrameFile: "",
  };
  seg.autoEndFrame = toBool(raw.autoEndFrame, true);
  if (raw.firstFramePrompt) seg.firstFramePrompt = String(raw.firstFramePrompt);
  if (raw.lastFramePrompt) seg.lastFramePrompt = String(raw.lastFramePrompt);
  const gs = toNumber(raw.guideStrength);
  seg.guideStrength = gs !== undefined && gs > 0 ? gs : 22;
  if (raw.firstFrameSource) seg.firstFrameSource = String(raw.firstFrameSource);
  if (raw.lastFrameSource) seg.lastFrameSource = String(raw.lastFrameSource);

  const d = {};
  const dNum = {
    alpha: toNumber(raw.denoiseAlpha), alpha_end: toNumber(raw.denoiseAlphaEnd),
    ramp: toNumber(raw.denoiseRamp), seed: toNumber(raw.denoiseSeed),
    block_size: toNumber(raw.denoiseBlockSize),
  };
  for (const [k, v] of Object.entries(dNum)) if (v !== undefined) d[k] = v;
  if (raw.denoisePattern) d.pattern = String(raw.denoisePattern);
  if (raw.denoiseGridMode) d.grid_mode = String(raw.denoiseGridMode);
  if (Object.keys(d).length || toBool(raw.denoiseEnabled, false)) {
    seg.denoise = { enabled: toBool(raw.denoiseEnabled, false), alpha: 0.45, alpha_end: 0.10, ramp: 3, seed: 0, pattern: "poc_chroma_blocks", grid_mode: "poc_36x64", block_size: 16, ...d };
  }
  return seg;
}

// 媒体登记：对每列标记 media 的路径调用后端按路径导入，失败项记录但不中断。
export async function registerShotMedia(raw, seg, stats, log, subfolder = "minimaxrefdirector") {
  for (const def of SHOT_COLUMNS) {
    if (!def.media) continue;
    const path = String(raw[def.key] || "").trim();
    if (!path) continue;
    try {
      const resp = await importMediaByPath(path, subfolder, def.media);
      if (resp?.success && resp.fileKey) {
        seg[def.field] = resp.fileKey;
        stats.mediaUploaded++;
      } else {
        stats.mediaFailed++;
        log.push(`${def.header}：${resp?.error || "登记失败"}`);
      }
    } catch (err) {
      stats.mediaFailed++;
      log.push(`${def.header}：${err?.message || err}`);
    }
  }
}

function validType(type) {
  const t = SUBJECT_TYPES.find((x) => norm(x) === norm(type));
  return t || "Subject";
}

function validRelationship(type, rel) {
  const list = REF_TYPE_RELATIONSHIPS[type] || [];
  const hit = list.find((r) => norm(r.value) === norm(rel));
  return hit ? hit.value : refDefaultRelationship(type);
}

// 把一行主体写入列表：同名顶层主体更新，否则新增；引用资源拆分为子主体（名称作子主体名）。
export function upsertSubjectEntry(subjects, entry) {
  const type = validType(entry.type);
  const name = String(entry.name || "").trim();
  if (!name) return { added: false, children: 0, errors: ["主体名称为空（已跳过）"] };
  let parent = subjects.find((s) => !isChildSubject(s) && s.type === type && String(s.name || "").trim() === name);
  if (!parent) {
    parent = makeSubject(type);
    subjects.push(parent);
  }
  parent.name = name;
  parent.relationship = validRelationship(type, entry.relationship);
  if (entry.description) parent.description = String(entry.description);
  if (entry.retention) parent.retention = String(entry.retention);

  const errors = [];
  let children = 0;
  const refs = String(entry.references || "")
    .split(/[,，、;；\n]+/).map((s) => s.trim()).filter(Boolean);
  const allowedChildTypes = (type === "Subject") ? ["Picture", "Video", "Audio"] : [];
  if (refs.length && !allowedChildTypes.length) {
    errors.push(`类型「${type}」不支持引用资源子主体`);
  }
  const counts = {};
  for (const ref of refs) {
    let childType = "Picture";
    const m = ref.match(/^(Picture|Video|Audio)\s*[:：]\s*(.+)$/i);
    const childName = m ? m[2].trim() : ref;
    if (m) childType = validType(m[1]);
    if (!allowedChildTypes.includes(childType)) childType = "Picture";
    counts[childType] = counts[childType] || 0;
    if (counts[childType] >= (REF_CHILD_CAP[childType] ?? 9)) {
      errors.push(`引用资源「${childName}」超出 ${childType} 上限`);
      continue;
    }
    counts[childType]++;
    const child = makeSubject(childType);
    child.name = childName;
    child.uid = `c${Date.now().toString(36)}${Math.random().toString(36).slice(2, 7)}`;
    child.ownerUid = parent.uid;
    subjects.push(child);
    children++;
    if (childType === "Audio" && type === "Subject") parent.audioRef = childName;
  }
  return { added: true, children, errors };
}

// 单镜 H3 转换：直接走 generate_prompt_json（不经网页桥接），返回 4 键对象或抛错。
export async function convertH3(seg, llm) {
  const mode = String(llm?.mode || "llama-server");
  let vlmMode = "llama-server";
  if (mode === "api") vlmMode = "api";
  else if (mode === "ollama") vlmMode = "ollama";
  else if (mode === "strata") vlmMode = "strata";
  else if (["deepseek-proxy", "doubao-proxy", "qwen-proxy"].includes(mode) && llm?.provider) vlmMode = "api";
  const body = {
    prompt: String(seg.prompt || seg.h3PromptJson?.summary || ""),
    duration_seconds: (seg.length || 120) / 24,
    lang: "auto",
    vlm_mode: vlmMode,
    gguf_path: llm?.gguf_path || "",
    mmproj_path: llm?.mmproj_path || "",
    provider: llm?.provider || "",
    api_key: llm?.api_key || "",
    ollama_model: llm?.ollama_model || "",
    ollama_base_url: llm?.ollama_base_url || "",
    strata_model: llm?.strata_model || "",
  };
  const resp = await postJSON("/llm/generate_prompt_json", body);
  if (!resp?.success || !resp.json_data) throw new Error(resp?.error || "未返回 H3 结果");
  const data = normalizeH3Json(resp.json_data);
  const out = {};
  for (const k of H3_KEYS) out[k] = String(data?.[k] ?? "");
  return out;
}

// 生成并下载 Excel 模板（分镜 + 主体 + 说明三 sheet）。
export async function downloadTemplate() {
  const XLSX = await import("xlsx");
  const wb = XLSX.utils.book_new();
  const shotAoa = [SHOT_COLUMNS.map((c) => c.header), SHOT_COLUMNS.map((c) => c.sample)];
  const subjAoa = [SUBJECT_COLUMNS.map((c) => c.header), SUBJECT_COLUMNS.map((c) => c.sample)];
  XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(shotAoa), "分镜");
  XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(subjAoa), "主体");
  const guide = [
    ["列", "说明"],
    ["提示词", "必填，分镜正文描述；用 <@名称> 引用主体"],
    ["首帧/尾帧提示词", "选填，用于生成首尾帧图/视频"],
    ["首帧/尾帧图路径、视频路径", "服务器本地文件路径或 input 内相对路径，导入时自动登记；支持 png/jpg/webp/gif/bmp 与 mp4/mov/mkv/webm/avi/m4v"],
    ["时长(秒)", "分镜时长，默认 5 秒"],
    ["引导强度", "guideStrength，默认 22"],
    ["首帧来源/尾帧来源", "选填：image / prevVideo / nextVideo"],
    ["降噪*", "展开的降噪参数；降噪启用填「是」才生效"],
    ["类型", "Subject / Picture / Video / Audio"],
    ["关联关系", "Subject/Picture/Video: fully_preserved 等；Audio: fully_copy 等"],
    ["引用资源", "多个名称用逗号/顿号分隔；可写「Picture:名称」指定类型；名称即子主体名称"],
    ["自动转H3", "导入弹窗勾选后，导入完成会逐镜转换并显示进度"],
  ];
  XLSX.utils.book_append_sheet(wb, XLSX.utils.aoa_to_sheet(guide), "说明");
  XLSX.writeFile(wb, "Excel导入模板.xlsx");
}

function boolText(v, def = "否") {
  return v === true || (typeof v === "string" && ["是", "true", "1", "yes"].includes(v.trim().toLowerCase())) ? "是" : def;
}

function segmentToShotRow(seg, fps = 24) {
  const d = seg?.denoise || {};
  const seconds = (Number(seg?.length) || 120) / (Number(fps) || 24);
  return {
    prompt: String(seg?.prompt || ""),
    firstFramePrompt: String(seg?.firstFramePrompt || ""),
    lastFramePrompt: String(seg?.lastFramePrompt || ""),
    imageFile: String(seg?.imageFile || ""),
    firstFrameVideo: String(seg?.firstFrameVideo || ""),
    lastFrameFile: String(seg?.lastFrameFile || ""),
    lastFrameVideo: String(seg?.lastFrameVideo || ""),
    durationSeconds: Math.round(seconds * 100) / 100,
    guideStrength: (Number(seg?.guideStrength) > 0 ? Number(seg.guideStrength) : 22),
    firstFrameSource: String(seg?.firstFrameSource || ""),
    lastFrameSource: String(seg?.lastFrameSource || ""),
    autoEndFrame: seg?.autoEndFrame === false ? "否" : "是",
    denoiseEnabled: boolText(d.enabled),
    denoiseAlpha: d.alpha ?? "",
    denoiseAlphaEnd: d.alpha_end ?? "",
    denoiseRamp: d.ramp ?? "",
    denoiseSeed: d.seed ?? "",
    denoisePattern: d.pattern ?? "",
    denoiseGridMode: d.grid_mode ?? "",
    denoiseBlockSize: d.block_size ?? "",
  };
}

function subjectToRow(s, all) {
  const children = (Array.isArray(all) ? all : [])
    .filter((x) => x && x.ownerUid && x.ownerUid === s.uid)
    .map((x) => `${x.type || "Picture"}:${x.name || ""}`);
  return {
    type: String(s.type || "Subject"),
    relationship: String(s.relationship || ""),
    name: String(s.name || ""),
    description: String(s.description || ""),
    retention: String(s.retention || ""),
    references: children.join("，"),
  };
}

function exportStamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}${p(d.getMonth() + 1)}${p(d.getDate())}_${p(d.getHours())}${p(d.getMinutes())}`;
}

/** 把当前时间线的分镜（及顶层主体）导出为可再次导入的 Excel */
export async function exportStoryboardExcel(segments = [], subjects = [], fps = 24) {
  const XLSX = await import("xlsx");
  const wb = XLSX.utils.book_new();
  const shots = (Array.isArray(segments) ? segments : []).map((seg) => {
    const row = segmentToShotRow(seg, fps);
    return SHOT_COLUMNS.map((c) => row[c.key] ?? "");
  });
  XLSX.utils.book_append_sheet(
    wb,
    XLSX.utils.aoa_to_sheet([SHOT_COLUMNS.map((c) => c.header), ...shots]),
    "分镜"
  );

  const tops = (Array.isArray(subjects) ? subjects : []).filter((s) => s && !isChildSubject(s));
  const rows = tops.map((s) => {
    const row = subjectToRow(s, subjects);
    return SUBJECT_COLUMNS.map((c) => row[c.key] ?? "");
  });
  XLSX.utils.book_append_sheet(
    wb,
    XLSX.utils.aoa_to_sheet([SUBJECT_COLUMNS.map((c) => c.header), ...rows]),
    "主体"
  );
  XLSX.writeFile(wb, `分镜导出_${exportStamp()}.xlsx`);
  return shots.length;
}
