// ===== 统一任务控制器（全局单例）：分镜导入 / 生成提示词共用 =====
// 任务列表由调用方经 configureImport({ taskList }) 推入（每项含 key/label/hint
// 及可选技能文档列表 docs 或技能文档分类 docCategory），HimoTaskList 仅按配置
// 渲染 timeline；点击执行由本控制器按 runner 分派（导入步骤 / 生成提示词）。
// - 导入步骤能力与原弹窗完全一致（proxy 网页桥接 / 服务端 generateText）
// - 执行成功经 setImportSyncHandler 注册的回调写入导演台（Storyboard.vue 注册）
// - 发送提示词与回复镜像进 Himo 会话（站点正文块，不含思考）；全局提示词由配置决定展示
import { computed, reactive, ref, watch } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useWorkspace } from "../stores/workspace.js";
import { useHimo } from "../stores/himo.js";
import { fetchSkillDocs, fetchSkillDoc } from "../api/client.js";
import { deepseekAttempt, deepseekCancel, webchatLastReply, PROXY_SITES, LLM_MODES, parseH3Lenient, buildWebChatH3System } from "./llm.js";
import {
  IMPORT_STEPS,
  planPendingChunks,
  applyLastReply,
  buildSyncPayload,
  cleanupImportSessions,
  confirmBeatPlan,
  createImportState,
  createImportToken,
  runAudioStep,
  runBeatPlanning,
  runFirstframeStep,
  runH3Step,
  runOutlineStep,
  runStoryImport,
  runStoryboardStep,
  runSubjectsStep,
  splitStoryChunks,
} from "./deepseekImport.js";
import { ensureImportSession, registerImportClose, setImportContext } from "./himoImportBridge.js";
import { prepareStoryContext } from "./storyContext.js";

// ---- 响应式状态（模块级单例；HimoTaskList 与入口弹窗共享） ----
const stepState = reactive({}); // key → { status, synced, summary }
// 每个 task 独立的技能文档选择（来自 configureImport 推入的 docs / docCategory）
const taskDocs = reactive({}); // key → [{ id, title, key, category }]
// key → [docId, ...]（空数组 = 未选；task.multiple === false 时仅保留一个）
const taskSelectedDocs = reactive({});
const taskSettings = reactive({}); // key → { dialogueIntensity }（每任务技能参数）
const promptImporting = ref(false); // 提示词导入进行中（防止与后续任务并发）
const logs = ref([]);
const runningStep = ref("");
const runError = ref("");
const stateRef = ref(null); // ImportState（站点会话 / 大纲 / 分镜缓存）
const tokenRef = ref(null);
const storyboardSynced = ref(false);
const storyboardFailures = ref([]); // 分镜逐批失败记录 [{batch_index, label, error}]
export const autoRunning = ref(false);
const autoCancelled = ref(false);
const elapsed = ref(0);
const stageText = ref("");
const debugTail = ref([]);
// 最近一次网页步骤的上下文：失败后可只拉取站点最后回复，不重复发送
const lastAttempt = ref(null); // { key, site, chatId, error, recoverable }
const recoveringLast = ref(false);
// H3 回复解析失败决策对话框（HimoTaskList 渲染）
const h3Fail = reactive({ visible: false, info: null, resolve: null });
export const planTableVisible = ref(false); // 策略3：规划完成后弹出可微调表格
// 规划表已生成但尚未确认：用于任务行显示「处理规划表」入口（稍后再说后仍可 reopen）
const planPending = computed(() => {
  const s = stateRef.value;
  return !!(s && (s.planBatches || []).length && !s.planReady);
});

// 统一任务配置（由 configureImport 设置）
const config = reactive({
  site: "", // 空 = 服务端 LLM 模式
  mode: "", // 空 = 跟随全局 LLM
  llm: null, // 服务端 LLM 配置快照（generateText 用）
  sessionId: "", // 站点会话 id（导入步骤使用）
  himoSessionId: "", // Himo 任务会话 id（由 configureImport 创建/绑定）
  prompt: "", // 通用输入（故事正文 / 生成提示词描述）
  sceneStyleOverview: "", // 固定场景与风格概述（视觉基调约束，不写入故事正文）
  cdp: "",
  taskList: [], // [{ key, label, hint, docs?, docCategory?, runner? }]
  useGlobalPrompt: false, // 是否展示 / 注入全局提示词
  subject: null,
  getPrompt: null, // 实时读取输入字段（生成场景取最新值）
  onBringBack: null,
  onShotH3: null, // 单镜转 H3：解析后的四段 JSON 写回 H3 输出框
  kind: "", // "generate" = 生成提示词（由 configureImport 创建会话）
  compactImport: true, // 正文导入使用本地故事索引与最小上下文包
  chunkSize: 4000,
  maxShotsPerBatch: 3,
  maxTokens: 32768,
  writebackTarget: null, // 可序列化的带回目标（刷新后重建 onBringBack/onShotH3）
});

let onSync = null; // Storyboard.vue 注册：payload → 写入导演台

export function setImportSyncHandler(fn) {
  onSync = typeof fn === "function" ? fn : null;
}

// ---- 每会话任务快照：切 tab 隔离 + 刷新后恢复 ----
// runtime 快照（含函数引用/AbortController）只存内存；持久化快照只含 JSON 安全字段。
const SNAPSHOT_VERSION = 1;
const SNAPSHOT_MAX_CHARS = 2_000_000;
const sessionSnapshots = new Map(); // sessionId → runtime snapshot
const writebackMissing = ref(false); // 恢复后无法重绑带回回调时提示
let hydrating = false;
let snapshotsLoaded = false;

function jsonClone(value) {
  try { return JSON.parse(JSON.stringify(value ?? null)); } catch { return null; }
}

function plainConfig() {
  return jsonClone({
    site: config.site, mode: config.mode, llm: config.llm, sessionId: config.sessionId,
    himoSessionId: config.himoSessionId, prompt: config.prompt, cdp: config.cdp,
    sceneStyleOverview: config.sceneStyleOverview,
    taskList: config.taskList, useGlobalPrompt: config.useGlobalPrompt, subject: config.subject,
    kind: config.kind, compactImport: config.compactImport, chunkSize: config.chunkSize,
    maxShotsPerBatch: config.maxShotsPerBatch, maxTokens: config.maxTokens,
    writebackTarget: config.writebackTarget || null,
  });
}

const STATE_PLAIN_KEYS = [
  "cdp", "site", "llm", "sessionId", "storyText", "sceneStyleOverview", "compactImport", "chunkSize",
  "maxShotsPerBatch", "maxTokens", "stepChatIds", "lastContextChars", "timelineDigest",
  "frameRate", "existingSubjects", "createdSessions", "storyboardChatId", "storyImported",
  "storyboardDone", "storyboardFailures", "expandSelected", "expandDoc", "expandedDone", "dialogueIntensity",
  "planChatId", "planReady", "beatPlan", "planBatches",
  "planCursor", "planSessionChars", "planChunkIndex", "planSourceText", "planRespChatId",
  "planSessionsUsed", "planMeta", "localMessages", "outline", "shots",
  "globalPrompt", "characters", "audios", "systemExtra",
];

function plainState() {
  const out = {};
  const src = stateRef.value || {};
  for (const k of STATE_PLAIN_KEYS) out[k] = jsonClone(src[k]);
  return out;
}

function buildPlainSnapshot() {
  const p = {
    version: SNAPSHOT_VERSION,
    savedAt: Date.now(),
    config: plainConfig(),
    stepState: jsonClone(stepState),
    taskDocs: jsonClone(taskDocs),
    taskSelectedDocs: jsonClone(taskSelectedDocs),
    taskSettings: jsonClone(taskSettings),
    logs: jsonClone(logs.value.slice(-300)),
    runError: runError.value,
    state: plainState(),
    storyboardSynced: storyboardSynced.value,
    storyboardFailures: jsonClone(storyboardFailures.value),
    autoRunning: autoRunning.value,
    autoCancelled: autoCancelled.value,
    elapsed: elapsed.value,
    stageText: stageText.value,
    debugTail: [],
    lastAttempt: jsonClone(lastAttempt.value),
    recoveringLast: false,
    promptImporting: false,
    planTableVisible: planTableVisible.value,
  };
  const size = () => JSON.stringify(p)?.length || 0;
  if (size() > SNAPSHOT_MAX_CHARS) {
    p.logs = (p.logs || []).slice(-60);
    p.state.localMessages = (p.state.localMessages || []).slice(-8);
  }
  if (size() > SNAPSHOT_MAX_CHARS && p.state) {
    p.state.existingSubjects = [];
    p.state.timelineDigest = "";
  }
  return p;
}

// localStorage 是 workspace 存档之外的同步兜底：F5 / beforeunload 时
// workspace 的 500ms 防抖保存来不及发出，但 localStorage 可以同步写完。
const LS_SNAPSHOT_PREFIX = "mrd.taskSnapshot.";
function readLocalSnapshot(id) {
  try {
    const text = localStorage.getItem(`${LS_SNAPSHOT_PREFIX}${id}`);
    if (!text) return null;
    const p = JSON.parse(text);
    return p?.version === SNAPSHOT_VERSION ? p : null;
  } catch { return null; }
}
function writeLocalSnapshot(id, plain) {
  try {
    const text = JSON.stringify(plain);
    if (text.length > 1_500_000) return; // localStorage 配额保守上限
    localStorage.setItem(`${LS_SNAPSHOT_PREFIX}${id}`, text);
  } catch { /* 隐私模式 / 配额满时忽略，workspace 存档仍是主路径 */ }
}

function persistPlain(id = config.himoSessionId) {
  if (!id || hydrating) return;
  try {
    const himo = useHimo();
    const session = himo.sessionOf(String(id));
    if (!session) return;
    const plain = buildPlainSnapshot();
    session.taskSnapshot = plain;
    himo.markDirty();
    writeLocalSnapshot(String(id), plain);
  } catch (e) {
    console.warn("[importController] 任务快照持久化失败", e);
  }
}

let persistTimer = null;
function schedulePersist() {
  if (hydrating) return;
  clearTimeout(persistTimer);
  persistTimer = setTimeout(() => {
    persistTimer = null;
    persistPlain();
  }, 700);
}
function flushPersist() {
  if (persistTimer) {
    clearTimeout(persistTimer);
    persistTimer = null;
  }
  persistPlain();
}

function hydrateState(plain) {
  const p = plain || {};
  const s = createImportState({
    cdpEndpoint: p.cdp, site: p.site, llm: p.llm, sessionId: p.sessionId,
    storyText: p.storyText, sceneStyleOverview: p.sceneStyleOverview,
    compactImport: p.compactImport, chunkSize: p.chunkSize,
    maxShotsPerBatch: p.maxShotsPerBatch, maxTokens: p.maxTokens,
    timelineDigest: p.timelineDigest, frameRate: p.frameRate,
    existingSubjects: p.existingSubjects,
  });
  for (const k of STATE_PLAIN_KEYS) {
    if (k in p) s[k] = jsonClone(p[k]);
  }
  // 派生索引不落盘，按 storyText 重建，避免快照体积膨胀
  const ctx = prepareStoryContext(s.storyText, splitStoryChunks(s.storyText, s.chunkSize));
  s.storyChunks = ctx.storyChunks;
  s.storyBible = ctx.storyBible;
  s.contextStats = ctx.contextStats;
  s.mirror = {
    user: (t) => mirrorToHimo("user", t),
    assistant: (t) => mirrorToHimo("assistant", t),
  };
  return s;
}

function findWritebackTarget(target) {
  if (!target || typeof target !== "object") return null;
  try {
    const ws = useWorkspace();
    if (target.type === "subject.field") {
      return (ws.subjects?.subjects || []).find((s) => String(s?.id) === String(target.subjectId)) || null;
    }
    if (target.type === "segment.field" || target.type === "segment.h3") {
      return (ws.timeline?.segments || []).find((s) => String(s?.id) === String(target.segmentId)) || null;
    }
  } catch { /* pinia 未就绪 */ }
  return null;
}

function applyWriteback(target, payload, lang = "") {
  const obj = findWritebackTarget(target);
  if (!obj) return false;
  try {
    const ws = useWorkspace();
    if (target.type === "subject.field") {
      obj[target.field] = String(payload || "");
    } else if (target.type === "segment.field") {
      obj[target.field] = String(payload || "");
    } else if (target.type === "segment.h3") {
      const h3 = obj.h3PromptJson && typeof obj.h3PromptJson === "object" ? obj.h3PromptJson : {};
      for (const k of ["summary", "detailed_description", "overall_soundscape", "non_diegetic_music"]) {
        if (payload && k in payload) h3[k] = payload[k];
      }
      obj.h3PromptJson = h3;
      ElMessage.success(lang === "en" ? "英文 H3 提示词已写入（可从来源重新打开继续调整）" : "中文 H3 提示词已写入（可从来源重新打开继续调整）");
    }
    ws.markDirty();
    return true;
  } catch { return false; }
}

function rebindCallbacks(id, plain) {
  const target = plain?.config?.writebackTarget;
  writebackMissing.value = false;
  if (!target) return;
  if (!findWritebackTarget(target)) {
    writebackMissing.value = true;
    return;
  }
  const himo = useHimo();
  const isH3 = (plain.config.taskList || []).some((t) => t?.runner === "shotH3");
  config.getPrompt = () => String(useHimo().sessionOf(String(id))?.initialTask?.prompt || plain.config.prompt || "");
  config.onBringBack = isH3 ? null : (text) => applyWriteback(target, text);
  config.onShotH3 = isH3 ? (data, lang) => applyWriteback(target, data, lang) : null;
  himo.registerCallbacks(String(id), { onBringBack: config.onBringBack });
}

function safeHydrateState(plain) {
  try { return hydrateState(plain); } catch (e) {
    console.warn("[importController] 导入上下文重建失败，退化为基础状态", e);
    const s = createImportState({ storyText: plain?.storyText || "" });
    for (const k of STATE_PLAIN_KEYS) {
      if (k in (plain || {})) s[k] = jsonClone(plain[k]);
    }
    s.chunkSize = Math.max(500, Number(s.chunkSize) || 4000);
    s.storyChunks = splitStoryChunks(s.storyText, s.chunkSize);
    s.storyBible = null;
    s.contextStats = null;
    s.mirror = {
      user: (t) => mirrorToHimo("user", t),
      assistant: (t) => mirrorToHimo("assistant", t),
    };
    return s;
  }
}

function hydrateRuntimeSnapshot(plain) {
  const snap = {
    config: { ...(plain.config || {}) },
    stepState: jsonClone(plain.stepState) || {},
    taskDocs: jsonClone(plain.taskDocs) || {},
    taskSelectedDocs: jsonClone(plain.taskSelectedDocs) || {},
    taskSettings: jsonClone(plain.taskSettings) || {},
    logs: jsonClone(plain.logs) || [],
    runError: plain.runError || "",
    state: safeHydrateState(plain.state),
    token: null,
    storyboardSynced: !!plain.storyboardSynced,
    storyboardFailures: jsonClone(plain.storyboardFailures) || [],
    autoRunning: false,
    autoCancelled: false,
    elapsed: Number(plain.elapsed) || 0,
    stageText: plain.stageText || "",
    debugTail: jsonClone(plain.debugTail) || [],
    lastAttempt: jsonClone(plain.lastAttempt),
    recoveringLast: false,
    promptImporting: false,
    h3Fail: { visible: false, info: jsonClone(plain.h3Fail?.info) || null, resolve: null },
    planTableVisible: !!plain.planTableVisible,
    plain,
    hydrated: true,
  };
  // 刷新会断开进行中的 HTTP 请求，不能假装仍在跑：改成可续跑的中断态
  for (const st of Object.values(snap.stepState)) {
    if (st?.status === "running") st.status = "interrupted";
  }
  snap.config.taskList = Array.isArray(snap.config.taskList) ? snap.config.taskList : [];
  return snap;
}

function captureSnapshot(id) {
  if (!id) return;
  sessionSnapshots.set(String(id), {
    config: { ...config },
    stepState: { ...stepState },
    taskDocs: { ...taskDocs },
    taskSelectedDocs: { ...taskSelectedDocs },
    taskSettings: { ...taskSettings },
    logs: logs.value.slice(),
    runError: runError.value,
    state: stateRef.value,
    token: tokenRef.value,
    storyboardSynced: storyboardSynced.value,
    storyboardFailures: storyboardFailures.value.slice(),
    autoRunning: autoRunning.value,
    autoCancelled: autoCancelled.value,
    elapsed: elapsed.value,
    stageText: stageText.value,
    debugTail: debugTail.value.slice(),
    lastAttempt: lastAttempt.value ? { ...lastAttempt.value } : null,
    recoveringLast: recoveringLast.value,
    promptImporting: promptImporting.value,
    h3Fail: { visible: h3Fail.visible, info: h3Fail.info, resolve: h3Fail.resolve },
    planTableVisible: planTableVisible.value,
    hydrated: false,
  });
  persistPlain(String(id));
}

function restoreSnapshot(id) {
  resetRun(); // 清空为默认态（不动 config 字段本身）
  config.himoSessionId = String(id || "");
  planTableVisible.value = false;
  h3Fail.visible = false;
  h3Fail.info = null;
  h3Fail.resolve = null;
  const snap = sessionSnapshots.get(String(id));
  if (!snap) return; // 该会话没跑过任务 → 保持空任务列表
  Object.assign(config, snap.config);
  config.himoSessionId = String(id || ""); // 防止旧快照覆盖当前绑定
  Object.assign(stepState, snap.stepState);
  Object.assign(taskDocs, snap.taskDocs);
  Object.assign(taskSelectedDocs, snap.taskSelectedDocs);
  Object.assign(taskSettings, snap.taskSettings || {});
  logs.value = snap.logs.slice();
  runError.value = snap.runError;
  stateRef.value = snap.state;
  tokenRef.value = snap.token;
  storyboardSynced.value = snap.storyboardSynced;
  storyboardFailures.value = snap.storyboardFailures.slice();
  autoRunning.value = snap.autoRunning;
  autoCancelled.value = snap.autoCancelled;
  elapsed.value = snap.elapsed;
  stageText.value = snap.stageText;
  debugTail.value = snap.debugTail.slice();
  lastAttempt.value = snap.lastAttempt ? { ...snap.lastAttempt } : null;
  recoveringLast.value = snap.recoveringLast;
  promptImporting.value = snap.promptImporting;
  h3Fail.visible = snap.h3Fail.visible;
  h3Fail.info = snap.h3Fail.info;
  h3Fail.resolve = snap.h3Fail.resolve;
  planTableVisible.value = snap.planTableVisible;
  if (snap.hydrated) rebindCallbacks(String(id), snap.plain);
}

let activeSwitchWatchRegistered = false;
function ensureActiveSwitchWatch() {
  if (activeSwitchWatchRegistered) return;
  activeSwitchWatchRegistered = true;
  const himo = useHimo();
  watch(() => himo.activeId, (newId, oldId) => {
    if (!newId || newId === oldId) return;
    // 当前控制器绑定的会话就是离开的 tab → 保存它的任务态
    if (oldId === config.himoSessionId) captureSnapshot(oldId);
    // 进入的 tab 若不是刚配置好的绑定会话，则恢复它自己的任务态
    if (newId !== config.himoSessionId) restoreSnapshot(newId);
  });
}

/** 页面加载后调用一次：把会话里持久化的快照还原到内存，并恢复当前激活会话 */
export function initTaskSnapshots() {
  if (snapshotsLoaded) return;
  // 抽屉比 workspace 加载更早挂载；数据未到位时不标记已加载，等 loaded 后再调
  if (!useWorkspace().loaded) return;
  snapshotsLoaded = true;
  hydrating = true;
  try {
    const himo = useHimo();
    for (const s of himo.sessions || []) {
      const plain = s?.taskSnapshot || readLocalSnapshot(String(s.id));
      if (!plain || plain.version !== SNAPSHOT_VERSION) continue;
      try {
        const snap = hydrateRuntimeSnapshot(plain);
        sessionSnapshots.set(String(s.id), snap);
        console.info("[importController] 已恢复任务快照", {
          id: s.id, steps: (snap.config.taskList || []).length, from: s?.taskSnapshot ? "workspace" : "localStorage",
        });
      } catch (e) {
        console.warn("[importController] 任务快照恢复失败", s.id, e);
      }
    }
  } finally {
    hydrating = false;
  }
  ensureActiveSwitchWatch();
  const active = String(useHimo().activeId || "");
  if (active && active !== config.himoSessionId && sessionSnapshots.has(active)) {
    restoreSnapshot(active);
  }
}

/** 刷新中断后继续：把 interrupted 步骤归位，复用一键导入跳过已完成步骤 */
export function resumeInterrupted() {
  const keys = (config.taskList || [])
    .filter((t) => stepState[t.key]?.status === "interrupted")
    .map((t) => t.key);
  if (!keys.length) return;
  hydrating = false;
  for (const k of keys) {
    stepState[k].status = "idle";
    stepState[k].summary = "已从刷新中断处恢复，等待继续";
  }
  runError.value = "";
  autoCancelled.value = false;
  schedulePersist();
  void runAllSteps();
}

if (typeof window !== "undefined") {
  window.addEventListener("beforeunload", flushPersist);
}
// 每个 task 的技能文档选择：multiple !== false 时多选切换；false 时单选（radio 语义）
export function selectTaskDoc(key, id) {
  const sid = String(id || "");
  if (!sid) return;
  const task = (config.taskList || []).find((t) => t?.key === key);
  if (task?.multiple === false) {
    const current = Array.isArray(taskSelectedDocs[key]) ? taskSelectedDocs[key].map(String) : [];
    if (current.length === 1 && current[0] === sid) return;
    taskSelectedDocs[key] = [sid];
    schedulePersist();
    return;
  }
  const arr = Array.isArray(taskSelectedDocs[key]) ? taskSelectedDocs[key] : [];
  const idx = arr.map(String).indexOf(sid);
  if (idx >= 0) arr.splice(idx, 1);
  else arr.push(sid);
  taskSelectedDocs[key] = arr;
  schedulePersist();
}

/** 每任务技能参数：分镜扩写对话强度（0-100） */
export function getTaskDialogueIntensity(key) {
  const v = Number(taskSettings[key]?.dialogueIntensity);
  return Number.isFinite(v) ? Math.min(100, Math.max(0, v)) : 70;
}
export function setTaskDialogueIntensity(key, value) {
  const v = Math.min(100, Math.max(0, Math.round(Number(value) || 0)));
  taskSettings[key] = { ...(taskSettings[key] || {}), dialogueIntensity: v };
  schedulePersist();
}
export function getImportState() {
  return stateRef.value;
}

// ---- 策略3：规划表微调 UI 接口 ----
export function getPlanTable() {
  const s = stateRef.value;
  if (!s) return null;
  const sourceByBatch = {};
  (s.planBatches || []).forEach((bt) => {
    sourceByBatch[bt.batch_index] = String(bt.source_text || "");
  });
  return {
    visible: planTableVisible.value,
    beatPlan: (s.beatPlan || []).map((b) => ({ ...b })),
    planBatches: (s.planBatches || []).map((bt) => ({ ...bt })),
    planMeta: s.planMeta ? { ...s.planMeta } : null,
    sourceByBatch,
  };
}
export function confirmPlan(edited) {
  const s = stateRef.value;
  if (!s) throw new Error("导入上下文不存在");
  const meta = confirmBeatPlan(s, edited);
  planTableVisible.value = false;
  addLog("success", `规划已确认：${meta.total_beats} 镜 / ${meta.total_batches} 批，可执行分镜设计`);
  return meta;
}
export function closePlanTable() {
  planTableVisible.value = false;
}
// 「稍后再说」后重新打开规划表：规划结果仍在 ImportState，确认前随时可处理
export function openPlanTable() {
  const s = stateRef.value;
  if (!s || !(s.planBatches || []).length) {
    ElMessage.info("暂无可处理的分镜规划表，请先执行「分镜规划」");
    return;
  }
  planTableVisible.value = true;
}

// {{key}} 占位符替换（命中替换，未提供清空）
function fillTemplate(tpl, vars) {
  return String(tpl).replace(/\{\{(\w+)\}\}/g, (m, key) =>
    key in vars ? String(vars[key] ?? "") : ""
  );
}

// 解析任务可选技能文档：docs 可为文档标题 / 文档对象；docCategory 为分类名
async function resolveTaskDocs(task) {
  const explicit = Array.isArray(task.docs) ? task.docs : [];
  const objects = explicit.filter((x) => x && typeof x === "object" && x.id);
  const titles = explicit.filter((x) => typeof x === "string" && x.trim());
  if (task.docCategory) {
    try {
      const res = await fetchSkillDocs(String(task.docCategory));
      return res?.docs || [];
    } catch (e) {
      console.error("[importController] 技能文档分类加载失败", e);
      return [];
    }
  }
  if (titles.length) {
    try {
      const res = await fetchSkillDocs();
      const all = res?.docs || [];
      for (const t of titles) {
        const hit = all.find((d) =>
          d.title === t || String(d.title || "").includes(t) || d.key === t
        );
        const byKey = all.find((d) => String(d.builtinKey || d.key || "") === t);
        const found = hit || byKey;
        if (found && !objects.some((x) => String(x.id) === String(found.id))) objects.push(found);
      }
    } catch (e) {
      console.error("[importController] 技能文档列表加载失败", e);
    }
  }
  return objects;
}

// 当前输入（生成场景实时读取来源字段）
function currentPrompt() {
  return String((typeof config.getPrompt === "function" ? config.getPrompt() : config.prompt) || "").trim();
}

// 本任务所选技能文档（多选）的 md → system 指令块
// 按任务文档池顺序输出（勾选先后不影响注入顺序，保证「分镜设计」在前）；
// 每篇带【技能文档：标题】头，供 deepseekImport.withExtraSystem 按块去重
async function resolveTaskSystem(task, prompt) {
  const ids = Array.isArray(taskSelectedDocs[task.key]) ? taskSelectedDocs[task.key] : [];
  const blocks = [];
  const picked = (taskDocs[task.key] || [])
    .filter((d) => ids.some((id) => String(id) === String(d.id)));
  for (const doc of picked) {
    let content = String(doc.content || "");
    if (!content) {
      try {
        const res = await fetchSkillDoc({ id: doc.id });
        if (res?.success) content = String(res?.doc?.content || "");
      } catch (e) {
        console.warn("[importController] 技能文档读取失败", e);
      }
    }
    if (!content.trim()) continue;
    const body = fillTemplate(content, {
      description: prompt,
      retention: config.subject?.retention || "",
      type: config.subject?.type || "",
      duration: "",
    });
    blocks.push(`【技能文档：${doc.title || doc.name || doc.id}】\n${body.trim()}`);
  }
  return blocks.join("\n\n");
}

// 当前任务会话（配置指定优先；兼容旧的「导入专用会话」查找）
function taskSession(himo) {
  return himo.sessions.find((x) => x.id === config.himoSessionId && !x.archived)
    || himo.sessions.find((x) => x.kind === "import" && !x.archived)
    || himo.sessions.find((x) => x.kind === "generate" && !x.archived);
}

// 关键日志镜像写入 Himo 任务会话（system 提示；运行时调用，pinia 已就绪）
function logToHimo(level, msg) {
  try {
    const himo = useHimo();
    const s = taskSession(himo);
    if (s) himo.addMessage(s, "system", msg);
  } catch { /* pinia 未就绪 / 会话不存在时静默 */ }
}

// 发送/回复镜像写入 Himo 任务会话（用户消息 + 助手回复，对话可追溯；
// 超长内容截断展示，原文已完整发送到站点会话）
const MIRROR_MAX = 6000;
function mirrorToHimo(role, text) {
  try {
    const himo = useHimo();
    const s = taskSession(himo);
    if (!s) return;
    const full = String(text || "");
    let t = full;
    if (t.length > MIRROR_MAX) {
      t = `${t.slice(0, MIRROR_MAX)}\n…（已完整发送到站点会话，共 ${full.length} 字）`;
      himo.addMessage(s, role, t, { fullText: full });
      return;
    }
    himo.addMessage(s, role, t);
  } catch { /* 镜像失败不阻塞导入 */ }
}

function addLog(level, msg) {
  logs.value.push({ level, msg, time: new Date().toLocaleTimeString() });
  logToHimo(level, msg);
  schedulePersist();
}

// 导入状态（懒建）：自动导入提示词与各步骤共用同一份上下文
function ensureState() {
  if (stateRef.value) return stateRef.value;
  const ws = useWorkspace();
  const segs = ws.timeline.segments || [];
  const fps = ws.widgets.frame_rate || 24;
  const digest = segs.length
    ? segs
        .map(
          (s, i) =>
            `${i + 1}. [约${Math.round((s.length || 0) / fps)}s] ${(
              s.prompt || s.h3PromptJson?.summary || ""
            ).slice(0, 60)}`
        )
        .join("\n")
    : "（当前时间线为空）";
  stateRef.value = createImportState({
    cdpEndpoint: config.cdp,
    site: config.site,
    llm: config.llm || { ...ws.llm },
    sessionId: config.sessionId,
    timelineDigest: digest,
    frameRate: fps,
    existingSubjects: ws.subjects.subjects || [],
    storyText: config.prompt,
    sceneStyleOverview: config.sceneStyleOverview,
    compactImport: config.compactImport,
    chunkSize: config.chunkSize,
    maxShotsPerBatch: config.maxShotsPerBatch,
    maxTokens: config.maxTokens,
  });
  stateRef.value.mirror = {
    user: (t) => mirrorToHimo("user", t),
    assistant: (t) => mirrorToHimo("assistant", t),
  };
  return stateRef.value;
}

/**
 * 自动导入提示词（配置完成后立即执行，不占任务列表的执行按钮）：
 * - 分镜导入：建立本地故事索引或按旧模式注入会话
 * - 生成提示词：在 Himo 会话内分片注入，超长文本按「每片只回已收到」分批
 */
async function autoImportPrompt() {
  const prompt = String(config.prompt || "").trim();
  if (!prompt) return;
  const st = stepState.promptImport;
  const chunks = splitStoryChunks(prompt, config.chunkSize);
  promptImporting.value = true;
  let ok = false;
  try {
    if (config.kind !== "generate" && config.compactImport) {
      addLog("info", `建立本地故事索引：${prompt.length} 字，切片 ${chunks.length} 片（不占用模型上下文）`);
    }
    if (config.kind === "generate") {
      const himo = useHimo();
      const session = himo.sessions.find((s) => s.id === config.himoSessionId && !s.archived);
      if (!session) return;
      const total = chunks.length;
      const sys = config.useGlobalPrompt && (useWorkspace().globalPrompt || "").trim()
        ? `【全局提示词】\n${useWorkspace().globalPrompt.trim()}`
        : "";
      for (let i = 0; i < total; i++) {
        const text = total === 1
          ? `我给你一段描述，请记住它，不要分析、不要总结；后续我会基于它给出任务指令。\n\n【描述】\n${chunks[i]}`
          : i === 0
            ? `我接下来会分 ${total} 条消息发送一段描述。每收到一条只回复「已收到」，不要分析、不要总结；等我明确说发送完毕并给出任务指令后，再开始正式任务。\n\n【第 1/${total} 部分】\n${chunks[i]}`
            : `【第 ${i + 1}/${total} 部分】\n${chunks[i]}\n（收到后只回复「已收到」，继续等待）`;
        await himo.askOnce(session, text, { system: sys, expectJson: false });
      }
      if (total > 1) {
        await himo.askOnce(session, `以上 ${total} 条消息就是完整描述，现已发送完毕。请只回复「已收到」，后续任务指令马上发出。`, { system: sys, expectJson: false });
      }
    } else {
      await runStoryImport(ensureState(), prompt, { token: tokenRef.value, onLog: addLog });
    }
    if (st) {
      st.status = "done";
      st.synced = true;
      st.summary = `已导入 ${prompt.length} 字（分 ${chunks.length} 批）`;
    }
    ok = true;
  } catch (e) {
    const msg = e?.message || String(e);
    if (st) {
      st.status = "error";
      st.summary = msg;
    }
    addLog("error", `提示词导入失败：${msg}`);
    ElMessage.error(`提示词导入失败：${msg}`);
  } finally {
    promptImporting.value = false;
    schedulePersist();
  }
  // 分镜导入流程：索引建立成功后自动执行首个 task「分镜规划」（generate 流程无该 task，不触发）
  if (ok && config.kind !== "generate") {
    const planTask = config.taskList.find((t) => t.key === "plan");
    if (planTask) void runStep(planTask);
  }
}

/**
 * 统一任务配置（导入弹窗「下一步」/ 生成提示词按钮共用；重置既有步骤状态）。
 * taskList: [{ key, label, hint, docs?（技能文档标题/对象列表）, docCategory?（分类名）,
 *              multiple?（默认 true = 技能多选；false = 技能单选）,
 *              runner?（"generate" = 生成提示词任务；"shotH3" = 单镜转 H3） }]
 * kind="generate" 时由本函数创建 Himo 会话、注册回调并打开抽屉；onShotH3
 * 用于把单镜 H3 结果直接写回输出框（不经过带回按钮）。
 */
export function configureImport({
  site = "", mode = "", llm = null, sessionId = "", prompt = "", cdpEndpoint = "",
  sceneStyleOverview = "", taskList = [], useGlobalPrompt = false, subject = null, getPrompt = null,
  onBringBack = null, onShotH3 = null, writebackTarget = null,
  title = "", kind = "", modeLocked = true,
  compactImport = true, chunkSize = 4000, maxShotsPerBatch = 3, maxTokens = 32768,
} = {}) {
  // 切 tab 后任务态按会话隔离：先保存上一次绑定会话的任务态，再重置为本次任务
  initTaskSnapshots();
  ensureActiveSwitchWatch();
  captureSnapshot(config.himoSessionId);
  writebackMissing.value = false;
  // mode 必须来自 LLM_MODES：split-button 的主按钮 click 会把 PointerEvent
  // 传给 goRun，若不清洗会把 "[object PointerEvent]" 写进会话 LLM 设置。
  const explicitMode = LLM_MODES.some((m) => m.value === mode) ? String(mode) : "";
  const wsMode = String(useWorkspace().llm.mode || "");
  const fallbackMode = LLM_MODES.some((m) => m.value === wsMode) ? wsMode : "deepseek-proxy";
  const effMode = explicitMode || fallbackMode;
  config.site = String(site || PROXY_SITES[effMode] || "");
  config.mode = explicitMode;
  config.llm = llm ? { ...llm, mode: effMode } : { ...useWorkspace().llm, mode: effMode };
  if (Number(maxTokens) > 0) config.llm.maxTokens = Number(maxTokens);
  config.sessionId = String(sessionId || "");
  config.prompt = String(prompt || "").trim();
  config.sceneStyleOverview = String(sceneStyleOverview || "").trim();
  config.cdp = String(cdpEndpoint || "").trim();
  config.useGlobalPrompt = !!useGlobalPrompt;
  config.subject = subject || null;
  config.getPrompt = typeof getPrompt === "function" ? getPrompt : null;
  config.onBringBack = typeof onBringBack === "function" ? onBringBack : null;
  config.onShotH3 = typeof onShotH3 === "function" ? onShotH3 : null;
  config.writebackTarget = writebackTarget ? jsonClone(writebackTarget) : null;
  config.kind = String(kind || "");
  config.compactImport = compactImport !== false;
  config.chunkSize = Math.max(500, Number(chunkSize) || 4000);
  config.maxShotsPerBatch = Math.max(1, Number(maxShotsPerBatch) || 6);
  config.maxTokens = Math.max(0, Number(maxTokens) || 0);
  resetRun();
  const tasks = (Array.isArray(taskList) ? taskList : []).map((t) => ({
    ...t,
    multiple: t?.multiple !== false, // 默认技能多选；显式 false 才是单选
  }));
  if (config.prompt && config.kind === "generate") {
    // 生成提示词流程：第一步仍是「提示词导入」（自动完成态），保持原逻辑不变，
    // 不受分镜规划改造影响。
    const chunks = splitStoryChunks(config.prompt, config.chunkSize);
    const sub = `已导入 ${config.prompt.length} 字（分 ${chunks.length} 批）· 自动完成`;
    config.taskList = [{
      key: "promptImport",
      label: "提示词导入",
      hint: sub,
      runner: "promptImport",
      auto: true,
    }, ...tasks];
    stepState.promptImport = { status: "done", synced: true, summary: sub };
  } else if (config.prompt) {
    // 分镜导入流程：入口步骤改为「分镜规划」（plan 已是 tasks 首项）。
    // 底层故事索引仍由 autoImportPrompt 静默建立（plan 依赖 state.storyText），
    // 但不再显示「提示词导入 / 故事大纲」任务卡——用户第一步看到的就是分镜规划。
    config.taskList = tasks.filter((t) => t.key !== "outline");
  } else {
    config.taskList = tasks;
  }
  // 可选技能文档池（配置阶段解析；HimoTaskList 仅渲染结果）
  // 所有 task 的技能文档默认全部选中（用户可在任务行技能按钮中取消任意项）
  for (const task of config.taskList) {
    taskDocs[task.key] = [];
    taskSelectedDocs[task.key] = [];
    if (taskSettings[task.key] == null) taskSettings[task.key] = { dialogueIntensity: 70 };
    // 分镜规划由内置 storyboard-plan 文档驱动，无可选技能、不解析技能文档
    if (task.auto || task.key === "plan") continue;
    void resolveTaskDocs(task).then((docs) => {
      if (!config.taskList.some((t) => t.key === task.key)) return;
      taskDocs[task.key] = docs || [];
      // 单选任务只默认选中第一个技能；多选任务保持默认全选
      taskSelectedDocs[task.key] = task.multiple === false
        ? (docs?.[0] ? [docs[0].id] : [])
        : (docs || []).map((d) => d.id);
    });
  }
  // 统一在此创建 / 绑定 Himo 任务会话并打开抽屉（导入 / 生成提示词同一入口）：
  // - 生成提示词：每次新建会话；LLM 显式指定才锁定
  // - 分镜导入：每次新建导入会话（全程一个对话），LLM 锁定为显式所选模式
  try {
    const himo = useHimo();
    let s;
    if (config.kind === "generate") {
      s = himo.createSession({
        title: title || "生成提示词",
        kind: "generate",
        mode: config.mode,
        modeLocked: !!config.mode && !!modeLocked,
        useGlobalPrompt: config.useGlobalPrompt,
        bringBack: !!config.onBringBack,
      });
      if (config.onBringBack) himo.registerCallbacks(s.id, { onBringBack: config.onBringBack });
    } else {
      s = ensureImportSession({
        mode: config.mode,
        modeLocked: !!config.mode && !!modeLocked,
        sourceSite: config.site,
        sourceChatId: config.sessionId,
      });
      registerImportClose(s.id, { site: config.site, chatId: config.sessionId });
    }
    config.himoSessionId = String(s.id || "");
    // 立刻落一份骨架快照：刷新发生在规划开始前也能保住任务列表
    persistPlain(config.himoSessionId);
    himo.activeId = config.himoSessionId;
    himo.drawerVisible = true;
  } catch (e) {
    console.error("[importController] 创建 Himo 任务会话失败", e);
    ElMessage.error(`创建 Himo 会话失败：${e?.message || e}`);
  }
  setImportContext({ getState: () => stateRef.value, log: logToHimo });
  // 提示词导入异步进行（长正文分批），任务列表首项已置为完成态
  if (config.prompt) void autoImportPrompt();
}

function resetRun() {
  for (const k of Object.keys(stepState)) delete stepState[k];
  for (const k of Object.keys(taskDocs)) delete taskDocs[k];
  for (const k of Object.keys(taskSelectedDocs)) delete taskSelectedDocs[k];
  for (const k of Object.keys(taskSettings)) delete taskSettings[k];
  config.taskList = []; // 避免切到未配置任务的 tab 时残留上一个会话的步骤
  logs.value = [];
  runError.value = "";
  debugTail.value = [];
  runningStep.value = "";
  storyboardSynced.value = false;
  storyboardFailures.value = [];
  stateRef.value = null;
  autoRunning.value = false;
  autoCancelled.value = false;
  promptImporting.value = false;
  lastAttempt.value = null;
  recoveringLast.value = false;
}

function stepOf(key) {
  if (!stepState[key]) stepState[key] = { status: "idle", synced: false, summary: "" };
  return stepState[key];
}

const STEP_RUNNERS = {
  outline: (state, ctx) => runOutlineStep(state, ctx),
  plan: (state, ctx) => runBeatPlanning(state, ctx),
  storyboard: (state, ctx) => runStoryboardStep(state, ctx),
  subjects: (state, ctx) => runSubjectsStep(state, ctx),
  firstframe: (state, ctx) => runFirstframeStep(state, ctx),
  audio: (state, ctx) => runAudioStep(state, ctx),
  h3: (state, ctx) => runH3Step(state, ctx),
};

function canRun(task) {
  const key = typeof task === "string" ? task : task?.key;
  if (runningStep.value || promptImporting.value) return false;
  if (key === "promptImport") return false; // 自动完成，无需手动执行
  if (typeof task === "object" && (task?.runner === "generate" || task?.runner === "shotH3")) {
    return !!currentPrompt();
  }
  const st = (k) => stepState[k]?.status;
  // 规划与分镜都需要在大纲/提示词之后
  if (key === "plan") return !!config.prompt || st("outline") === "done";
  // 提示词非空时大纲步骤已被自动导入取代
  if (key === "storyboard" || key === "subjects" || key === "audio") {
    return !!config.prompt || st("outline") === "done";
  }
  // 首帧 / H3 均按分镜序号回写，必须已有分镜写入导演台
  if (key === "firstframe" || key === "h3") return st("storyboard") === "done" && storyboardSynced.value;
  return true;
}

function runHint(task) {
  const key = typeof task === "string" ? task : task?.key;
  if (runningStep.value) return "有步骤执行中";
  if (promptImporting.value) return "提示词导入进行中…";
  if (autoRunning.value) return "一键导入进行中";
  if (key === "promptImport") return stepState.promptImport?.summary || "自动完成";
  if (config.prompt && config.compactImport) {
    if (key === "plan") return "智能体分批分析故事，产出可微调的分镜规划表";
    if (key === "storyboard") return "按规划表逐批生成（策略3）";
    if (key === "subjects") return "依据故事索引与分镜引用设计主体";
    if (key === "audio") return "依据台词 / 音效索引设计音频";
    if (key === "h3") return `每镜独立上下文包，输出上限 ${config.maxTokens || "默认"} tokens`;
  }
  if (typeof task === "object" && task?.runner === "generate") {
    return currentPrompt() ? "点击执行：按所选技能文档生成并写回来源字段" : "请先填写描述";
  }
  if (typeof task === "object" && task?.runner === "shotH3") {
    return currentPrompt() ? "点击执行：转换为 H3 提示词并写入右侧四栏" : "请先输入用户提示词";
  }
  const st = (k) => stepState[k]?.status;
  if ((key === "storyboard" || key === "subjects" || key === "audio") && !config.prompt && st("outline") !== "done")
    return "请先执行「故事大纲」";
  if (key === "firstframe" || key === "h3") {
    if (st("storyboard") !== "done") return "请先执行「分镜设计」";
    if (!storyboardSynced.value) return "分镜尚未写入导演台（执行成功会自动写入）";
  }
  if (key === "outline") {
    return !config.site && !config.prompt
      ? "服务端 LLM 模式请先在导入入口填写故事正文"
      : "大纲仅缓存，作为后续步骤输入，不写入导演台";
  }
  return "";
}

// ---- 已用时 / 阶段轮询（让「长时间等待」可见） ----
let elapsedTimer = null;
let stageTimer = null;
const STAGE_LABELS = {
  queued: "已排队",
  tab_ready: "已连接站点标签页",
  tab_alive: "已确保页面可见（小窗）",
  go_home: "正在回到首页开新会话",
  home_ready: "已回到首页",
  navigating: "正在打开会话页面",
  nav_done: "会话页面已就绪",
  content_ready: "页面脚本已就绪",
  content_stale: "页面脚本过旧，已刷新",
  input_probe: "等待输入框就绪",
  write_start: "正在写入输入框",
  write_done: "写入完成，核对回读",
  enter_sent: "已回车提交",
  sent_check: "核对用户消息是否出现",
  send_retry: "重试发送（点击发送按钮）",
  send_ok: "已确认消息出现在页面，等待回复",
  stream_start: "回复生成中",
  stream_done: "回复生成完毕",
  replied: "已取回回复",
  reply_via_sse: "已取回回复（SSE 通道）",
  reply_via_dom: "已取回回复（DOM 兜底）",
  reply_not_json_yet: "回复未含 JSON，等待更完整正文",
  reply_not_json_timeout: "回复始终不含 JSON，交由前端追问",
  reply_error: "调用失败",
  no_signal: "90s 内无回复信号",
  no_input: "未找到输入框",
  write_failed: "写入输入框失败",
  send_failed: "发送失败",
  timeout: "等待超时",
  cancelled: "已取消",
  exception: "页面执行异常",
};

function startElapsed() {
  elapsed.value = 0;
  stageText.value = "";
  clearInterval(elapsedTimer);
  elapsedTimer = setInterval(() => {
    elapsed.value += 1;
  }, 1000);
  clearInterval(stageTimer);
  stageTimer = setInterval(async () => {
    try {
      const d = await deepseekAttempt();
      const stages = (d && d.lastAttempt && d.lastAttempt.stages) || [];
      const last = stages[stages.length - 1];
      if (last) stageText.value = STAGE_LABELS[last.stage] || last.stage;
      else if (d && d.version) stageText.value = `扩展 v${d.version}（暂无阶段上报）`;
      debugTail.value = (d && d.debugTail) || [];
    } catch {
      // 忽略轮询失败
    }
  }, 3000);
}

function stopElapsed() {
  clearInterval(elapsedTimer);
  elapsedTimer = null;
  clearInterval(stageTimer);
  stageTimer = null;
}

// ---- H3 回复解析失败决策对话框（不自动追问，防站点风控封号） ----
function askH3Fail(info) {
  return new Promise((resolve) => {
    h3Fail.info = info;
    h3Fail.resolve = resolve;
    h3Fail.visible = true;
  });
}
function h3FailDecide(decision) {
  h3Fail.visible = false;
  const resolve = h3Fail.resolve;
  h3Fail.resolve = null;
  h3Fail.info = null;
  if (resolve) resolve(decision);
}
function h3FailClosed() {
  if (h3Fail.resolve) h3FailDecide("skip");
}

function summarize(key, result) {
  if (key === "plan") {
    const m = result || {};
    return `规划 ${m.total_beats || 0} 镜 / ${m.total_batches || 0} 批 / ${m.sessions_used || 0} 会话（待确认）`;
  }
  if (key === "outline") {
    // 正文模式（故事导入）：无大纲 JSON，展示导入结果；会话模式展示大纲摘要
    if (config.prompt) {
      const stats = stateRef.value?.contextStats;
      if (config.compactImport && stats) {
        return `已建立故事索引：${stats.chunks} 片 / ${stats.chars} 字`;
      }
      const cid = stateRef.value ? String(stateRef.value.sessionId || "") : "";
      return cid ? `故事已导入（会话 ${cid.slice(0, 8)}…）` : "故事已导入";
    }
    const o = result || {};
    return `${o.title || "(未命名)"} · 主体 ${(o.subjects || []).length} · 场景 ${(o.scenes || []).length}`;
  }
  if (key === "storyboard") return `${(result || []).length} 个镜头`;
  if (key === "subjects") return `${(result || []).length} 个主体`;
  if (key === "firstframe") return `更新 ${(result || []).length} 个镜头的帧提示词`;
  if (key === "audio") return `${(result || []).length} 条音频`;
  if (key === "h3") return `${(result || []).length} 个镜头已转 H3 提示词`;
  return "";
}

// 单镜转 H3 任务：描述已由「提示词导入」注入会话，此处只发转换指令；
// 解析出的四段 JSON 直接写回 H3 输出框（不走带回结果按钮）。
async function runShotH3Task(task) {
  const himo = useHimo();
  const session = himo.sessions.find((s) => s.id === config.himoSessionId && !s.archived);
  if (!session) {
    ElMessage.warning("Himo 任务会话不存在，请重新点击转H3提示词");
    return;
  }
  if (!currentPrompt()) {
    ElMessage.warning(task.emptyHint || "请先输入用户提示词");
    return;
  }
  runningStep.value = task.key;
  const st = stepOf(task.key);
  st.status = "running";
  st.summary = "";
  runError.value = "";
  startElapsed();
  try {
    // 优先用 task 技能文档作为 system；文档异步未就绪时回退到同一份 H3 技能文档
    let system = await resolveTaskSystem(task, currentPrompt());
    if (!system) system = await buildWebChatH3System();
    await himo.askOnce(session, String(task.h3Prompt || ""), {
      system,
      expectJson: false,
    });
    const data = parseH3Lenient(himo.lastAssistantText(session));
    if (!data) {
      himo.addMessage(session, "system",
        "未能从回复中解析出 H3 JSON：请重新输出仅含 JSON 对象的回复；完成后可再次点击「转H3提示词」任务。");
      throw new Error("未能解析 H3 JSON，请在会话内追问后重试该任务");
    }
    if (typeof config.onShotH3 === "function") config.onShotH3(data, String(task.lang || "zh"));
    st.status = "done";
    st.summary = "已写入 H3 提示词四栏";
  } catch (e) {
    st.status = "error";
    runError.value = e?.message || String(e);
    addLog("error", runError.value);
  } finally {
    runningStep.value = "";
    stopElapsed();
    schedulePersist();
  }
}

// 生成提示词任务：所选技能文档（多选）模板 + 描述 → LLM → 写回来源字段
async function runGenerateTask(task) {
  const himo = useHimo();
  const session = himo.sessions.find((s) => s.id === config.himoSessionId && !s.archived);
  if (!session) {
    ElMessage.warning("Himo 任务会话不存在，请重新点击生成提示词");
    return;
  }
  const prompt = currentPrompt();
  if (!prompt) {
    ElMessage.warning(task.emptyHint || "请先填写描述");
    return;
  }
  runningStep.value = task.key;
  const st = stepOf(task.key);
  st.status = "running";
  st.summary = "";
  runError.value = "";
  startElapsed();
  try {
    let system = await resolveTaskSystem(task, prompt);
    // 配置决定会话是否展示 / 注入全局提示词
    const gp = (useWorkspace().globalPrompt || "").trim();
    if (config.useGlobalPrompt && gp) {
      system = `${system ? `${system}\n\n` : ""}【全局提示词】\n${gp}`;
    }
    // 描述已在「提示词导入」步骤注入会话：此处只发生成指令，避免重复发送
    await himo.askOnce(session, "请依据上面已导入的描述和所选技能文档生成最终提示词，只输出提示词正文。", { system, expectJson: false });
    if (task.bringBack) {
      const ok = himo.bringBack(session.id);
      st.status = ok ? "done" : "error";
      const ids = Array.isArray(taskSelectedDocs[task.key]) ? taskSelectedDocs[task.key] : [];
      const names = ids
        .map((id) => (taskDocs[task.key] || []).find((d) => String(d.id) === String(id)))
        .filter(Boolean)
        .map((d) => d.title || d.name || d.id);
      st.summary = ok
        ? `已写回来源字段${names.length ? `（技能：${names.join(" + ")}）` : ""}`
        : "生成完成但未能写回（无可用回复）";
    } else {
      st.status = "done";
      st.summary = "生成完成";
    }
  } catch (e) {
    st.status = "error";
    runError.value = e?.message || String(e);
    addLog("error", runError.value);
  } finally {
    runningStep.value = "";
    stopElapsed();
    schedulePersist();
  }
}

// 单步执行入口（任务列表点击）：守卫后按 runner 分派
async function runStep(step) {
  if (autoRunning.value || runningStep.value) return;
  if (!canRun(step)) return;
  if (step.runner === "generate") {
    await runGenerateTask(step);
    return;
  }
  if (step.runner === "shotH3") {
    await runShotH3Task(step);
    return;
  }
  if (!config.site && step.key === "outline" && !config.prompt) return;
  await execStep(step);
}

// 真实执行（单步与一键导入共用；前置校验由调用方保证）
async function execStep(step) {
  const key = step.key;
  ensureState();
  // 本步骤所选技能文档（任务行技能按钮，单选）的 md → system 注入本步骤全部 LLM 调用
  const state0 = stateRef.value;
  const extra = await resolveTaskSystem(step, config.prompt);
  if (key === "storyboard") state0.dialogueIntensity = getTaskDialogueIntensity("storyboard");
  // 策略3 分镜设计：勾选「分镜扩写」时把扩写文档拆出来供前置扩写阶段使用，
  // 设计调用只保留其余文档，避免扩写文档在设计阶段二次生效（先扩写、后设计）
  if (key === "storyboard" && state0.compactImport && state0.planReady) {
    const blocks = String(extra || "").split(/(?=【技能文档：)/).map((s) => s.trim()).filter(Boolean);
    const expandBlocks = blocks.filter((b) => b.startsWith("【技能文档：分镜扩写】"));
    state0.expandSelected = expandBlocks.length > 0;
    state0.expandDoc = expandBlocks.map((b) => b.replace(/^【技能文档：分镜扩写】\s*/, "")).join("\n\n");
    state0.systemExtra = blocks.filter((b) => !b.startsWith("【技能文档：分镜扩写】")).join("\n\n");
  } else {
    state0.expandSelected = false;
    state0.expandDoc = "";
    state0.systemExtra = extra;
  }
  if (config.prompt && key === "outline") {
    addLog("info", config.compactImport
      ? "故事导入模式：正文已建立本地故事索引，后续步骤按最小上下文包执行"
      : "故事导入模式：将忽略所选会话，自动新建会话分片注入全文（后续步骤在此会话内继续）");
  }
  const state = stateRef.value;
  const token = createImportToken();
  tokenRef.value = token;
  runningStep.value = key;
  const st = stepOf(key);
  st.status = "running";
  runError.value = "";
  schedulePersist();
  // 记录本次网页步骤的会话上下文：调用失败但站点已产出时用于补救读取
  lastAttempt.value = {
    key,
    site: config.site,
    chatId: state.stepChatIds?.[key]
      || state.storyboardChatId
      || state.sessionId
      || state.createdSessions?.[state.createdSessions.length - 1]
      || "",
    error: "",
    recoverable: !!config.site
      && ["plan", "outline", "storyboard", "subjects", "firstframe", "audio"].includes(key)
      && !(state.compactImport && key === "storyboard"),
  };
  startElapsed();
  // 逐条/逐批即时写入导演台回调：分镜只追加本批新镜头，H3 每转出一镜立即写入
  const onBatchSync = !onSync ? null
    : key === "storyboard" && state.compactImport
      ? (newShots) => onSync({ type: "storyboard", segments: newShots.map((s) => ({ ...s })), global_prompt: "" })
      : key === "h3"
        ? (item) => onSync({
            type: "h3",
            items: [{ index: item.index, shotId: item.shotId, h3: item.h3 }],
            silent: true,
          })
        : null;
  const retryIndices = key === "storyboard" && Array.isArray(state.storyboardFailures)
    ? state.storyboardFailures.map((f) => f.batch_index).filter((n) => Number.isFinite(n))
    : [];
  try {
    const result = await STEP_RUNNERS[key](state, { token, onLog: addLog, askH3Fail, onBatchSync, retryIndices });
    lastAttempt.value = null;
    // 分镜失败批次记录 → UI 展示「重试失败批次」
    if (key === "storyboard") storyboardFailures.value = (state.storyboardFailures || []).slice();
    st.status = "done";
    st.synced = false;
    st.summary = summarize(key, result);
    schedulePersist();
    // 分镜逐批已写入导演台：这里只补齐全局提示词并标记，避免整批重复追加
    if (key === "storyboard" && state.compactImport && onBatchSync) {
      const gp = String(state.globalPrompt || "").trim();
      if (gp && onSync) onSync({ type: "storyboard", segments: [], global_prompt: gp });
      if (onSync) {
        stepOf(key).synced = true;
        storyboardSynced.value = true;
        stepOf("firstframe").synced = false;
      }
      if (storyboardFailures.value.length) {
        addLog("warn", `分镜部分完成：${storyboardFailures.value.length} 批失败，可点「重试失败批次」继续`);
      } else {
        addLog("success", `「${step.label}」已自动写入导演台`);
      }
      st.summary = `${(result || []).length} 个镜头${storyboardFailures.value.length ? ` · ${storyboardFailures.value.length} 批失败` : ""}`;
    } else if (key === "h3" && onBatchSync) {
      // H3 已逐条写入导演台：不再等整批结束后重复覆盖
      stepOf(key).synced = true;
      addLog("success", `「${step.label}」已逐条写入导演台`);
    } else {
      // 执行成功即自动写入导演台（大纲仅缓存，作为后续步骤输入）
      await autoSync(key, step);
    }
  } catch (e) {
    st.status = "error";
    runError.value = e.message || String(e);
    if (lastAttempt.value) {
      lastAttempt.value.error = runError.value;
      if (e?.chatId) lastAttempt.value.chatId = e.chatId;
    }
    addLog("error", runError.value);
  } finally {
    runningStep.value = "";
    stopElapsed();
    tokenRef.value = null;
    schedulePersist();
  }
}

// 站点已有输出、但本次调用失败时：只读取最后一次回复并解析，绝不重新发送
async function recoverLastOutput() {
  const a = lastAttempt.value;
  if (!a || !a.recoverable || recoveringLast.value || runningStep.value || autoRunning.value) return;
  if (!stateRef.value) {
    ElMessage.warning("本次导入上下文已重置，请重新执行该步骤");
    return;
  }
  const chatId = a.chatId
    || stateRef.value.stepChatIds?.[a.key]
    || stateRef.value.storyboardChatId
    || stateRef.value.sessionId
    || "";
  recoveringLast.value = true;
  try {
    addLog("info", chatId
      ? `读取站点最后回复（${a.key} · 会话 ${chatId.slice(0, 8)}…），不重新发送…`
      : `未记录会话 id，尝试直接读取当前站点页面的最后回复（${a.key}），不重新发送…`);
    const r = await webchatLastReply({ site: a.site || config.site, chatId, cdpEndpoint: config.cdp });
    if (!r.ok || !r.text) throw new Error(r.error || "未获取到站点最后回复");
    applyLastReply(stateRef.value, a.key, r.text, addLog);
    const st = stepOf(a.key);
    st.status = "done";
    st.synced = false;
    st.summary = `已从站点最后回复恢复（${r.text.length} 字，未重复发送）`;
    runError.value = "";
    lastAttempt.value = null;
    // 规划按片段推进：恢复失败片段后若还有剩余片段，自动续跑（不重发已恢复内容）
    const pending = a.key === "plan" ? planPendingChunks(stateRef.value) : 0;
    if (pending > 0) {
      st.status = "idle";
      st.summary = `已恢复规划片段，剩余 ${pending} 片待续跑`;
      addLog("warn", `规划还有 ${pending} 片未产出，自动继续（不重复发送已恢复内容）`);
      ElMessage.success("已获取最后回复，继续规划剩余片段");
      setTimeout(() => { void runStep(st); }, 600);
      return;
    }
    await autoSync(a.key, stepOf(a.key));
    ElMessage.success("已获取最后一次输出并写入缓存");
  } catch (e) {
    runError.value = `获取最后一次输出失败：${e?.message || e}`;
    addLog("error", runError.value);
  } finally {
    recoveringLast.value = false;
  }
}

// 执行成功后自动写入导演台（大纲仅缓存不写入；分镜重复写入前确认，避免追加重复镜头）
async function autoSync(key, step) {
  if (key === "outline") return; // 大纲仅缓存，作为后续步骤输入
  if (key === "plan") { // 规划表先给用户微调，不写导演台
    planTableVisible.value = true;
    return;
  }
  if (!stateRef.value) return;
  if (key === "storyboard" && storyboardSynced.value) {
    try {
      await ElMessageBox.confirm(
        "分镜已写入过一次。重新执行后将把本次缓存的全部分镜作为新分镜追加到时间线（可能产生重复镜头）。继续？",
        "重复写入确认",
        { type: "warning", confirmButtonText: "继续追加", cancelButtonText: "取消" }
      );
    } catch {
      addLog("warn", "已取消写入：分镜仅缓存，可稍后手动处理");
      return;
    }
  }
  const payload = buildSyncPayload(stateRef.value, key);
  if (!payload) return;
  if (onSync) {
    onSync(payload);
  } else {
    addLog("warn", "导演台写入回调未注册（仅在分镜页面导入时可用），结果仅缓存");
  }
  stepOf(key).synced = true;
  if (key === "storyboard") {
    storyboardSynced.value = true;
    stepOf("firstframe").synced = false;
  }
  addLog("success", `「${step.label}」已自动写入导演台`);
}

async function cleanupSessions() {
  if (!config.site) {
    ElMessage.info("服务端 LLM 模式无站点会话，无需清理");
    return;
  }
  if (!stateRef.value || !stateRef.value.createdSessions.length) {
    ElMessage.info("本次导入尚未新建会话（大纲复用你选定的会话）");
    return;
  }
  try {
    await ElMessageBox.confirm(
      `删除本次导入新建的 ${stateRef.value.createdSessions.length} 个会话？删除后不可恢复。`,
      "清理会话",
      { type: "warning", confirmButtonText: "删除", cancelButtonText: "保留" }
    );
  } catch {
    return;
  }
  const n = await cleanupImportSessions(stateRef.value, addLog);
  ElMessage.success(n ? `已清理 ${n} 个会话` : "没有会话被删除（见日志）");
}

async function cancelStep() {
  if (tokenRef.value) tokenRef.value.cancelled = true;
  addLog("warn", "已请求取消，正在中止当前请求…");
  try {
    const n = await deepseekCancel();
    addLog("warn", `已向后端发送取消${n ? "，正在中止当前网页会话任务" : "（当前无进行中任务）"}`);
  } catch {
    addLog("warn", "取消指令发送失败，将在当前请求结束后中止");
  }
}

// ---- 一键导入：自动依次执行全部步骤 ----
// 步骤间随机等待 2-6 秒模拟人为操作节奏，降低站点风控风险；
// 任一步失败（或用户取消）立即停止，失败原因/原文见日志。
const sleepMs = (ms) => new Promise((r) => setTimeout(r, ms));

async function interruptibleSleep(ms) {
  const step = 200;
  for (let t = 0; t < ms; t += step) {
    if (autoCancelled.value) return true;
    await sleepMs(step);
  }
  return autoCancelled.value;
}

async function runAllSteps() {
  if (runningStep.value || autoRunning.value) return;
  if (!config.site && !config.prompt) {
    ElMessage.warning("服务端 LLM 模式请先在导入入口填写故事正文");
    return;
  }
  autoRunning.value = true;
  autoCancelled.value = false;
  addLog("info", `一键导入开始：将依次执行 ${config.taskList.length} 个步骤，步骤间随机等待 2-6 秒模拟人为节奏`);
  try {
    for (const step of config.taskList) {
      // 已完成的步骤直接跳过（不重新生成；需要重跑某一步时点击该步骤）
      if (stepState[step.key]?.status === "done") {
        addLog("info", `「${step.label}」已完成，一键导入跳过该步`);
        continue;
      }
      const delay = 2000 + Math.floor(Math.random() * 4000); // 2-6s 随机
      addLog("info", `等待 ${Math.round(delay / 1000)}s 后执行「${step.label}」…`);
      if (await interruptibleSleep(delay)) {
        addLog("warn", "一键导入已取消");
        return;
      }
      await execStep(step);
      if (stepOf(step.key).status !== "done") {
        addLog("warn", `「${step.label}」未成功，一键导入已停止（原因见日志，确认后可点击该步骤重新执行）`);
        return;
      }
    }
    addLog("success", "一键导入完成：全部步骤已执行并写入导演台");
  } finally {
    autoRunning.value = false;
    autoCancelled.value = false;
  }
}

// 取消：步骤执行中 → 中止当前请求；步骤间等待 → 直接停止整批
async function cancelRun() {
  if (autoRunning.value && !runningStep.value) {
    autoCancelled.value = true;
    addLog("warn", "已请求取消一键导入（当前处于步骤间等待）");
    return;
  }
  autoCancelled.value = true;
  await cancelStep();
}

// 重试分镜失败批次：复用常规执行入口，runner 会按 storyboardFailures 只重跑失败批
async function retryStoryboard() {
  if (!stateRef.value || !storyboardFailures.value.length) return;
  const step = (config.taskList || []).find((t) => t.key === "storyboard");
  if (!step) return;
  addLog("info", `重试 ${storyboardFailures.value.length} 个失败批次…`);
  await runStep(step);
}

function stepBadge(st) {
  if (st.status === "running") return { text: "执行中", cls: "running" };
  if (st.status === "interrupted") return { text: "已中断", cls: "error" };
  if (st.status === "error") return { text: "失败", cls: "error" };
  if (st.status === "done" && st.synced) return { text: "已写入", cls: "synced" };
  if (st.status === "done" || st.status === "warn") return { text: "已完成", cls: "done" };
  return { text: "未执行", cls: "idle" };
}

// 兼容旧调用：正文模式下步骤标签/提示改为「故事导入」语义（配置已预置时优先用配置）
function stepLabel(st) {
  if (st.key === "outline" && config.prompt) return "故事导入";
  return st.label;
}
function stepHint(st) {
  if (st.key === "outline" && config.prompt) {
    const chunks = Math.max(1, Math.ceil(config.prompt.length / config.chunkSize));
    return config.compactImport
      ? `建立本地故事索引：${chunks} 片（不占用模型上下文）`
      : `自动新建会话，${chunks} 条消息分片注入全文即完成（后续步骤在此会话内继续）`;
  }
  if (st.key === "storyboard" && config.prompt) {
    return config.compactImport
      ? "按故事片段分批生成分镜，并记录原文引用"
      : "在故事会话内依据全文做分镜设计（不再依赖大纲）";
  }
  return st.hint;
}

function hhmmss(ts) {
  const d = new Date(Number(ts) || Date.now());
  const p = (n) => String(n).padStart(2, "0");
  return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
}

export {
  // 状态
  stepState, logs, runningStep, runError, storyboardSynced, storyboardFailures,
  autoCancelled, elapsed, stageText, debugTail, h3Fail, promptImporting,
  lastAttempt, recoveringLast, taskDocs, taskSelectedDocs, taskSettings, planPending, writebackMissing,
  config as importConfig,
  // 步骤
  IMPORT_STEPS, canRun, runHint, runStep, runAllSteps, cancelRun, recoverLastOutput,
  retryStoryboard, cleanupSessions, stepBadge, stepLabel, stepHint, hhmmss,
  // H3 失败决策
  askH3Fail, h3FailDecide, h3FailClosed,
};
