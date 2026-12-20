<script setup>
// 导演台分镜页：el-splitter 三栏可拖拽/折叠分栏（分镜 | 提示词区 | 参数+预览）。
// 镜头技能 / 用户提示词 / H3 提示词 在 PromptPanel 内部亦为可折叠拖拽分栏；
// 分镜参数 / 分镜预览 为右侧纵向分栏，窄屏（<1100px）收起走抽屉。
import { computed, onBeforeUnmount, onMounted, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useWorkspace } from "../stores/workspace.js";
import { normalizeGuideStrength } from "../utils/storyContext.js";
import { convertH3 } from "../utils/excelImport.js";
import { PROXY_SITES, SITE_LABELS, LLM_MODES } from "../utils/llm.js";
import { useSplitterMemory } from "../utils/splitter.js";
import { genId, framesToSeconds, secondsToFrames } from "../utils/media.js";
import { makeSubject } from "../constants/subject.js";
import ShotList from "../components/storyboard/ShotList.vue";
import AudioTrack from "../components/storyboard/AudioTrack.vue";
import VideoTrackEditor from "../components/storyboard/VideoTrackEditor.vue";
import PromptPanel from "../components/storyboard/PromptPanel.vue";
import ExtraSubjects from "../components/storyboard/ExtraSubjects.vue";
import ShotParams from "../components/storyboard/ShotParams.vue";
import ShotPreview from "../components/storyboard/ShotPreview.vue";
import DeepseekImportDialog from "../components/storyboard/DeepseekImportDialog.vue";
import ExcelImportDialog from "../components/storyboard/ExcelImportDialog.vue";
import { setImportSyncHandler } from "../utils/importController.js";

const ws = useWorkspace();
const selectedId = ref("");
const rightTab = ref("params");
// 左栏垂直 Tab：分镜 / 音轨 / 视频
const leftTab = ref("shots");
const rightDrawer = ref(false);
const showDeepseekImport = ref(false);
const showExcelImport = ref(false);

// 窄屏（<1100px）隐藏右侧分栏，改用抽屉
const isNarrow = ref(window.matchMedia("(max-width: 1100px)").matches);
let mqHandler = null;
onMounted(() => {
  const mq = window.matchMedia("(max-width: 1100px)");
  mqHandler = (e) => (isNarrow.value = e.matches);
  mq.addEventListener("change", mqHandler);
});
onBeforeUnmount(() => {
  const mq = window.matchMedia("(max-width: 1100px)");
  if (mqHandler) mq.removeEventListener("change", mqHandler);
});

// 分栏尺寸记忆（拖拽后写 localStorage，重进页面恢复；size/min/max 数值均为百分比）
const mainSplit = useSplitterMemory("mrd-sb-split-main", [15, 70, 15]);
const rightSplit = useSplitterMemory("mrd-sb-split-right", [55, 45]);

// 分镜导入入口：网页桥接模式（DeepSeek / 豆包 / 千问代理）+ 本地引擎模式均可用。
// 本地引擎（llama-server / Strata）没有站点会话，入口打开后走「故事正文」流程。
const importSite = computed(() => PROXY_SITES[ws.llm.mode] || "");
const isLocalEngine = computed(() => ["llama-server", "strata"].includes(ws.llm.mode));
const canImport = computed(() => !!importSite.value || isLocalEngine.value);
const importLabel = computed(() =>
  SITE_LABELS[importSite.value] || (isLocalEngine.value ? "LLM" : "DeepSeek")
);

const segments = computed(() => ws.timeline.segments);

const selected = computed(() =>
  segments.value.find((s) => s.id === selectedId.value) || segments.value[0]
);

function ensureSelection() {
  if (!selected.value) {
    selectedId.value = "";
    return;
  }
  if (selected.value.id !== selectedId.value) {
    selectedId.value = selected.value.id;
  }
}
ensureSelection();

function defaultSegment() {
  const last = segments.value[segments.value.length - 1];
  const start = last ? last.start + last.length : 0;
  return {
    id: genId(),
    start,
    length: 120,
    prompt: "",
    type: "text",
    autoEndFrame: true,
    guideStrength: 22,
    h3PromptJson: { summary: "", detailed_description: "", overall_soundscape: "", non_diegetic_music: "" },
    // 镜头技能选择：{ 类别名: [key] }（类别来自技能词典，可动态扩展）
    skills: {},
    retention: {},
    additionSubject: [],
    imageFile: "",
    videoFile: "",
    lastFrameFile: "",
  };
}

const shotListRef = ref(null);

function addShot() {
  const seg = defaultSegment();
  segments.value.push(seg);
  selectedId.value = seg.id;
  ws.markDirty();
  shotListRef.value?.refreshGlobalRange();
}

async function duplicateShot(id) {
  const src = segments.value.find((s) => s.id === id);
  if (!src) return;
  const copy = JSON.parse(JSON.stringify(src));
  copy.id = genId();
  const idx = segments.value.indexOf(src);
  segments.value.splice(idx + 1, 0, copy);
  relayout();
  selectedId.value = copy.id;
  ws.markDirty();
  shotListRef.value?.refreshGlobalRange();
  ElMessage.success("已复制分镜");
}

async function removeShot(id) {
  const seg = segments.value.find((s) => s.id === id);
  if (!seg) return;
  try {
    await ElMessageBox.confirm(
      `确定删除分镜「${(seg.prompt || seg.h3PromptJson?.summary || "").slice(0, 30) || "空分镜"}」？`,
      "删除分镜",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return;
  }
  const idx = segments.value.findIndex((s) => s.id === id);
  segments.value.splice(idx, 1);
  relayout();
  if (selectedId.value === id) {
    selectedId.value = segments.value[Math.min(idx, segments.value.length - 1)]?.id || "";
  }
  ws.markDirty();
  shotListRef.value?.refreshGlobalRange();
}

function relayout() {
  let cursor = 0;
  for (const seg of segments.value) {
    seg.start = cursor;
    cursor += seg.length;
  }
}

// ---- 多选联动：全局参数 / 批量删除 ----
// 跨度计算（含未选中间隙）：Start=最早选中分镜开始；End=最晚选中分镜结束
// 全局范围更新提示节流（Ctrl 选择/增删分镜可能连续触发，避免消息刷屏）
let lastRangeToastAt = 0;
function notifyRangeUpdated(prefix, s, e) {
  const now = Date.now();
  if (now - lastRangeToastAt < 800) return;
  lastRangeToastAt = now;
  ElMessage.success(`${prefix}: Start ${s}s / End ${e}s / 时长 ${Math.round((e - s) * 100) / 100}s`);
}
// 时间范围写回：秒/帧双单位同步（节点端 start_frame/end_frame/duration_frames
// 在 display_mode=frames 时是权威输入，必须一并更新）
function syncRangeWidgets(startFrame, endFrame) {
  const fps = ws.widgets.frame_rate || 24;
  const sf = Math.round(startFrame);
  const ef = Math.max(sf + 1, Math.round(endFrame));
  const s = framesToSeconds(sf, fps);
  const e = framesToSeconds(ef, fps);
  ws.widgets.start_second = s;
  ws.widgets.end_second = e;
  ws.widgets.duration_seconds = Math.max(0, Math.round((e - s) * 100) / 100);
  ws.widgets.start_frame = sf;
  ws.widgets.end_frame = ef;
  ws.widgets.duration_frames = Math.max(1, ef - sf);
  ws.markDirty();
  return { s, e };
}
function applySpanRange({ startFrame, endFrame }) {
  const { s, e } = syncRangeWidgets(startFrame, endFrame);
  notifyRangeUpdated("已按选中分镜更新全局", s, e);
}
// 全不选：使用单个选中分镜的 Start/End
function applySegmentRange(id) {
  const seg = segments.value.find((s) => s.id === id);
  if (!seg) return;
  const { s, e } = syncRangeWidgets(seg.start || 0, (seg.start || 0) + (seg.length || 0));
  notifyRangeUpdated("已按当前分镜更新全局", s, e);
}
async function removeMany(ids) {
  const set = new Set(ids || []);
  if (!set.size) return;
  try {
    await ElMessageBox.confirm(
      `确定删除选中的 ${set.size} 个分镜？`,
      "批量删除分镜",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return;
  }
  for (let i = segments.value.length - 1; i >= 0; i--) {
    if (set.has(segments.value[i].id)) segments.value.splice(i, 1);
  }
  relayout();
  if (set.has(selectedId.value)) {
    selectedId.value = segments.value[0]?.id || "";
  }
  ws.markDirty();
  shotListRef.value?.refreshGlobalRange();
  ElMessage.success(`已删除 ${set.size} 个分镜`);
}

// ---- 多选批量转 H3 提示词 ----
const h3Batch = ref({
  visible: false, busy: false, started: false, done: 0, total: 0, label: "", mode: "",
  succeeded: 0, failed: 0, logs: [],
});
const h3PendingIds = ref([]);
const h3Cancelled = ref(false);
const h3Percent = computed(() =>
  h3Batch.value.total ? Math.round((h3Batch.value.done / h3Batch.value.total) * 100) : 0
);

function nextH3Frame() {
  return new Promise((resolve) => requestAnimationFrame(() => resolve()));
}
function closeH3Dialog(done) {
  if (h3Batch.value.busy) {
    h3Cancelled.value = true;
    return;
  }
  h3PendingIds.value = [];
  done();
}

// 多选操作菜单只负责打开确认弹窗，不立即执行转换
function convertManyH3(ids) {
  if (h3Batch.value.busy) {
    ElMessage.warning("正在进行批量转 H3，请等待完成");
    return;
  }
  const set = new Set(ids || []);
  const targets = segments.value.filter((s) => set.has(s.id));
  if (!targets.length) {
    ElMessage.warning("请先勾选需要转换的分镜");
    return;
  }
  h3Cancelled.value = false;
  h3PendingIds.value = targets.map((s) => s.id);
  h3Batch.value = {
    visible: true, busy: false, started: false, done: 0, total: targets.length,
    label: "请选择 LLM 设置后点击确认", mode: "", succeeded: 0, failed: 0, logs: [],
  };
}

async function startConvertManyH3() {
  if (h3Batch.value.busy || h3Batch.value.started || !h3PendingIds.value.length) return;
  const set = new Set(h3PendingIds.value);
  const targets = segments.value.filter((s) => set.has(s.id));
  const mode = String(h3Batch.value.mode || ws.llm.mode || "deepseek-proxy");
  const llm = { ...JSON.parse(JSON.stringify(ws.llm)), mode };
  h3Cancelled.value = false;
  h3Batch.value.busy = true;
  h3Batch.value.started = true;
  h3Batch.value.done = 0;
  h3Batch.value.succeeded = 0;
  h3Batch.value.failed = 0;
  h3Batch.value.logs = [];
  h3Batch.value.label = "准备转换";
  let chatId = "";
  for (let i = 0; i < targets.length; i++) {
    if (h3Cancelled.value) break;
    const seg = targets[i];
    h3Batch.value.label = `分镜 ${i + 1}/${targets.length}：${String(seg.prompt || "").slice(0, 24) || "空提示词"}`;
    try {
      const data = await convertH3(seg, llm, {
        chatId,
        onChatId: (id) => { chatId = id; },
      });
      seg.h3PromptJson = data;
      h3Batch.value.succeeded += 1;
    } catch (err) {
      h3Batch.value.failed += 1;
      h3Batch.value.logs.push(`分镜 ${i + 1} 转换失败：${err?.message || err}`);
    }
    h3Batch.value.done += 1;
    ws.markDirty();
    await nextH3Frame();
  }
  h3Batch.value.busy = false;
  h3PendingIds.value = [];
  if (h3Batch.value.done) ws.saveNow();
  if (h3Cancelled.value) {
    h3Batch.value.label = `已取消：完成 ${h3Batch.value.done}/${h3Batch.value.total}`;
    ElMessage.info("已取消批量转 H3");
  } else {
    h3Batch.value.label = `完成：成功 ${h3Batch.value.succeeded}，失败 ${h3Batch.value.failed}`;
    if (h3Batch.value.failed) {
      ElMessage.warning(`批量转 H3 完成：成功 ${h3Batch.value.succeeded}，失败 ${h3Batch.value.failed}`);
    } else {
      ElMessage.success(`已为 ${h3Batch.value.succeeded} 个分镜生成 H3 提示词`);
    }
  }
}

const totalSeconds = computed(() =>
  framesToSeconds(
    segments.value.reduce((a, s) => a + (s.length || 0), 0),
    ws.widgets.frame_rate
  )
);

// ---- DeepSeek 分镜导入结果写入（手动逐步「同步」）----
function emptyH3() {
  return { summary: "", detailed_description: "", overall_soundscape: "", non_diegetic_music: "" };
}

// 单个分镜 shot → segment 的公共字段映射（storyboard 同步与首次新增共用）
// 技能选择只认 seg.skills（{类别名: [技能 key]}，类别名与技能 key 均来自技能词典）
function applyShotToSegment(seg, shot) {
  seg.sourceShotId = String(shot.id || "");
  seg.prompt = String(shot.prompt || "");
  const skills = (shot.skills && typeof shot.skills === "object" && !Array.isArray(shot.skills))
    ? { ...shot.skills }
    : (seg.skills || {});
  seg.skills = skills;
  // 首/尾帧提示词：自定义字段（parseInitial 保留未知字段，供后续首尾帧图生成使用）
  if (shot.first_frame_prompt) seg.firstFramePrompt = String(shot.first_frame_prompt);
  if (shot.last_frame_prompt) seg.lastFramePrompt = String(shot.last_frame_prompt);
  // 跨镜头衔接引导强度：生成链路缺省/0/非法值统一回填 22
  seg.guideStrength = normalizeGuideStrength(shot.guide_strength);
  if (shot.h3) {
    seg.h3PromptJson = {
      summary: String(shot.h3.summary || ""),
      detailed_description: String(shot.h3.detailed_description || ""),
      overall_soundscape: String(shot.h3.overall_soundscape || ""),
      non_diegetic_music: String(shot.h3.non_diegetic_music || ""),
    };
  } else {
    seg.h3PromptJson = emptyH3();
  }
}

// 主体同名更新、否则新增（与 skills 的「同名会被更新覆盖」约定一致）
function upsertSubject(entry, type) {
  const name = String(entry.name || "").trim();
  if (!name) return false;
  const list = ws.subjects.subjects;
  let target = list.find(
    (s) => !s.ownerUid && s.type === type && String(s.name || "").trim() === name
  );
  if (!target) {
    target = makeSubject(type);
    list.push(target);
  }
  target.name = name;
  if (entry.description) target.description = String(entry.description);
  if (entry.retention) target.retention = String(entry.retention);
  if (entry.relationship) target.relationship = String(entry.relationship);
  // audioRef 仅接受 Audio 主体名引用（运行时按名绑定音频文件进 audios）；
  // 音色描述文本（character-design / audio-design 模板的演绎说明）归入新字段
  // voicePrompt（参考音频提示词，进入提示词作音色说明，不绑定音频文件）。
  if (entry.voicePrompt) {
    target.voicePrompt = String(entry.voicePrompt);
  } else if (entry.audioRef) {
    const v = String(entry.audioRef).trim();
    const isAudioName = list.some(
      (s) => s.type === "Audio" && String(s.name || "").trim() === v
    );
    if (isAudioName) target.audioRef = v;
    else if (!target.voicePrompt) target.voicePrompt = v;
  }
  return true;
}

function afterSyncWrites(firstNewId) {
  relayout();
  if (firstNewId) selectedId.value = firstNewId;
  ws.markDirty();
  shotListRef.value?.refreshGlobalRange();
  ws.saveNow();
}

// 步骤执行成功 → 经 importController 全局回调写入导演台（HimoTaskList 任务列表触发）
setImportSyncHandler(onDeepseekSync);

// DeepseekImportDialog 的分类型同步载荷：
//   { type: "storyboard", segments }   追加新分镜
//   { type: "subjects", characters, scenes }
//   { type: "firstframe", frames }     按 index 回写已有分镜的帧提示词
//   { type: "audio", audios }
//   { type: "h3", items }              按 index 回写已有分镜的 H3 提示词
function onDeepseekSync(payload) {
  const type = payload && payload.type;
  if (type === "storyboard") {
    const fps = ws.widgets.frame_rate || 24;
    let added = 0;
    let firstNewId = "";
    for (const shot of payload.segments || []) {
      const seg = defaultSegment();
      seg.length = secondsToFrames(
        Number(shot.duration_seconds) > 0 ? Number(shot.duration_seconds) : 5,
        fps
      );
      applyShotToSegment(seg, shot);
      segments.value.push(seg);
      if (!firstNewId) firstNewId = seg.id;
      added++;
    }
    // 分镜设计同时产出全片级全局提示词（场景环境/风格设计等正向约束）→ 写入
    // 全局参数（为空则保留用户已填内容）
    const gp = String(payload.global_prompt || "").trim();
    if (gp && ws.globalPrompt !== gp) {
      ws.globalPrompt = gp;
      ElMessage.success("全局提示词已写入（全局参数 → 全局提示词）");
    }
    afterSyncWrites(firstNewId);
    if (added) ElMessage.success(`已同步 ${added} 个分镜`);
  } else if (type === "subjects") {
    let added = 0;
    for (const c of payload.characters || []) if (upsertSubject(c, "Subject")) added++;
    for (const sc of payload.scenes || []) if (upsertSubject(sc, "Picture")) added++;
    afterSyncWrites("");
    if (added) ElMessage.success(`已同步 ${added} 个主体条目（主体管理页查看）`);
    else ElMessage.info("本次没有产生新的主体条目");
  } else if (type === "firstframe") {
    let updated = 0;
    for (const f of payload.frames || []) {
      const seg = segments.value[f.index - 1];
      if (!seg) continue;
      if (f.first_frame_prompt) seg.firstFramePrompt = String(f.first_frame_prompt);
      if (f.last_frame_prompt) seg.lastFramePrompt = String(f.last_frame_prompt);
      updated++;
    }
    ws.markDirty();
    ws.saveNow();
    if (updated) ElMessage.success(`已回写 ${updated} 个分镜的首/尾帧提示词`);
    else ElMessage.info("没有可回写的分镜（请先同步分镜）");
  } else if (type === "audio") {
    let added = 0;
    for (const a of payload.audios || []) if (upsertSubject(a, "Audio")) added++;
    afterSyncWrites("");
    if (added) ElMessage.success(`已同步 ${added} 条音频条目`);
    else ElMessage.info("本次没有产生新的音频条目");
  } else if (type === "h3") {
    let updated = 0;
    for (const it of payload.items || []) {
      const byId = it.shotId
        ? segments.value.find((s) => String(s.sourceShotId || "") === String(it.shotId))
        : null;
      const seg = byId || segments.value[(it.index || 0) - 1];
      if (!seg || !it.h3 || typeof it.h3 !== "object") continue;
      seg.h3PromptJson = {
        summary: String(it.h3.summary || ""),
        detailed_description: String(it.h3.detailed_description || ""),
        overall_soundscape: String(it.h3.overall_soundscape || ""),
        non_diegetic_music: String(it.h3.non_diegetic_music || ""),
      };
      updated++;
    }
    ws.markDirty();
    ws.saveNow();
    if (!payload.silent) {
      if (updated) ElMessage.success(`已写入 ${updated} 个镜头的 H3 提示词`);
      else ElMessage.info("没有可写入的分镜（请先同步分镜）");
    }
  }
}

// Excel 导入完成回写：弹窗已直接写入 ws，这里统一做布局/选中/刷新/保存。
function onExcelImported({ firstNewId } = {}) {
  afterSyncWrites(firstNewId || "");
}
</script>

<template>
  <el-splitter class="mrd-storyboard" @resize-end="mainSplit.onResizeEnd">
    <!-- 左栏：垂直 Tab（分镜 / 音轨 / 视频），分镜 Tab 内容不变 -->
    <el-splitter-panel v-model:size="mainSplit.sizes[0]" :min="240" collapsible>
      <el-tabs v-model="leftTab" tab-position="left" class="mrd-left-tabs">
        <el-tab-pane label="分镜" name="shots">
          <ShotList
            ref="shotListRef"
            :segments="segments"
            :selected-id="selected ? selected.id : ''"
            :display-mode="ws.widgets.display_mode"
            :frame-rate="ws.widgets.frame_rate"
            :show-deepseek-import="canImport"
            :import-site-label="importLabel"
            @select="id => (selectedId = id)"
            @change="ws.markDirty()"
            @add="addShot"
            @duplicate="duplicateShot"
            @remove="removeShot"
            @apply-span="applySpanRange"
            @apply-segment="applySegmentRange"
            @remove-many="removeMany"
            @convert-h3="convertManyH3"
            @deepseek-import="showDeepseekImport = true"
            @excel-import="showExcelImport = true"
          />
        </el-tab-pane>
        <el-tab-pane label="音轨" name="audio" lazy>
          <AudioTrack />
        </el-tab-pane>
        <el-tab-pane label="视频" name="video" lazy>
          <VideoTrackEditor />
        </el-tab-pane>
      </el-tabs>
    </el-splitter-panel>

    <!-- 中间：提示词区 / 额外主体 / 状态行 -->
    <el-splitter-panel v-model:size="mainSplit.sizes[1]" :min="640" collapsible>
      <div class="mrd-storyboard-center">
        <template v-if="selected">
          <PromptPanel :key="`p-${selected.id}`" :segment="selected" />
          <ExtraSubjects :key="`e-${selected.id}`" :segment="selected" />
          <div class="mrd-storyboard-meta">
            分镜 {{ segments.indexOf(selected) + 1 }}/{{ segments.length }} · 总时长约 {{ totalSeconds }}s · 保存后自动写回节点
            <el-button size="small" text type="primary" class="mrd-open-right" @click="rightDrawer = true">
              <el-icon><component :is="'Setting'" /></el-icon> 参数/预览
            </el-button>
          </div>
        </template>
        <el-empty v-else description="添加第一个分镜开始创作" />
      </div>
    </el-splitter-panel>

    <!-- 右侧：分镜参数 / 分镜预览（纵向分栏，可折叠拖拽；窄屏走抽屉） -->
    <el-splitter-panel v-if="!isNarrow" v-model:size="mainSplit.sizes[2]" :min="280" collapsible>
      <div class="mrd-storyboard-right">
        <el-tabs v-model="rightTab" type="border-card" class="mrd-right-tabs">
          <el-tab-pane label="分镜参数" name="params">
            <ShotParams v-if="selected" :key="`sp-${selected.id}`" :segment="selected" :segments="segments" />
          </el-tab-pane>
          <el-tab-pane label="分镜预览" name="preview" lazy>
            <ShotPreview v-if="selected" :key="`sv-${selected.id}`" :segment="selected" :segments="segments" />
          </el-tab-pane>
        </el-tabs>
      </div>
    </el-splitter-panel>
  </el-splitter>

  <!-- 窄屏抽屉：分镜参数 / 预览 -->
  <el-drawer v-model="rightDrawer" title="分镜参数 / 预览" size="420px" append-to-body>
    <el-tabs v-model="rightTab">
      <el-tab-pane label="分镜参数" name="params">
        <ShotParams v-if="selected" :segment="selected" :segments="segments" />
      </el-tab-pane>
      <el-tab-pane label="分镜预览" name="preview" lazy>
        <ShotPreview v-if="selected" :segment="selected" :segments="segments" />
      </el-tab-pane>
    </el-tabs>
  </el-drawer>

  <!-- 分镜导入入口（阶段一选 LLM / 会话 / 正文；逐步导入在 Himo 聊天任务列表执行） -->
  <DeepseekImportDialog v-model="showDeepseekImport" />

  <!-- Excel 分镜导入（分镜 sheet + 可选主体 sheet；自动转 H3） -->
  <ExcelImportDialog
    v-model="showExcelImport"
    mode="storyboard"
    @imported="onExcelImported"
  />

  <!-- 多选批量转 H3 进度 -->
  <el-dialog
    v-model="h3Batch.visible"
    title="批量转 H3 提示词"
    width="520px"
    :close-on-click-modal="false"
    :before-close="closeH3Dialog"
    append-to-body
  >
    <div class="mrd-h3-batch">
      <div class="mrd-h3-batch-set">
        <span class="mrd-h3-batch-label">LLM 设置</span>
        <el-select v-model="h3Batch.mode" size="small" :disabled="h3Batch.started" style="width: 190px;">
          <el-option label="跟随全局 LLM 设置" value="" />
          <el-option v-for="m in LLM_MODES" :key="m.value" :label="m.label" :value="m.value" />
        </el-select>
        <span class="mrd-h3-batch-count">共 {{ h3Batch.total }} 镜</span>
      </div>
      <template v-if="h3Batch.started">
        <div class="mrd-h3-batch-head">
          <span>第 {{ h3Batch.done }}/{{ h3Batch.total }} 镜 · {{ h3Percent }}%</span>
          <span>成功 {{ h3Batch.succeeded }} · 失败 {{ h3Batch.failed }}</span>
        </div>
        <el-progress :percentage="h3Percent" :stroke-width="8" :show-text="false" />
        <div class="mrd-h3-batch-cur">{{ h3Batch.label }}</div>
        <div v-if="h3Batch.logs.length" class="mrd-h3-batch-logs">
          <div v-for="(line, i) in h3Batch.logs" :key="i" class="mrd-h3-batch-log">{{ line }}</div>
        </div>
      </template>
      <div v-else class="mrd-h3-batch-tip">选择 LLM 设置后点击「确认」开始逐镜转换。</div>
    </div>
    <template #footer>
      <el-button v-if="!h3Batch.started" @click="h3Batch.visible = false">取消</el-button>
      <el-button v-if="!h3Batch.started" type="primary" @click="startConvertManyH3">确认</el-button>
      <el-button v-if="h3Batch.started && h3Batch.busy" @click="h3Cancelled = true">取消</el-button>
      <el-button v-if="h3Batch.started && !h3Batch.busy" type="primary" @click="h3Batch.visible = false">关闭</el-button>
    </template>
  </el-dialog>

</template>

<style scoped>
.mrd-storyboard {
  height: 100%;
  min-height: 0;
}
/* 分隔条暗色化：拖拽线 + 折叠箭头（主分栏与右侧纵向分栏共用） */
.mrd-storyboard :deep(.el-splitter-bar__dragger:before) { background-color: #2a3042; }
.mrd-storyboard :deep(.el-splitter-bar__dragger:hover:not(.is-disabled):before),
.mrd-storyboard :deep(.el-splitter-bar__dragger-active:before) { background-color: #6c5ce7; }
.mrd-storyboard :deep(.el-splitter-bar__collapse-icon) {
  background: #2a3042;
  color: #a9b1c3;
}
.mrd-storyboard :deep(.el-splitter-bar__collapse-icon:hover) { background-color: #6c5ce7; }

/* 左栏垂直 Tab（分镜/音轨）暗色化：页签条宽 30px、文字竖排、主题紫激活态 */
.mrd-left-tabs {
  height: 100%;
  background: #10131b;
}
.mrd-left-tabs :deep(.el-tabs__header),
.mrd-left-tabs :deep(.el-tabs__nav-wrap),
.mrd-left-tabs :deep(.el-tabs__nav-scroll),
.mrd-left-tabs :deep(.el-tabs__nav) {
  width: 30px;
  box-sizing: border-box;
}
.mrd-left-tabs :deep(.el-tabs__header) {
  background-color: #151821;
  border-right: solid 1px #222736;
  margin-right: 0;
}
.mrd-left-tabs :deep(.el-tabs__nav-wrap::after),
.mrd-left-tabs :deep(.el-tabs__active-bar) { display: none; }
.mrd-left-tabs :deep(.el-tabs__item) {
  width: 30px;
  height: auto;
  padding: 14px 0;
  display: flex;
  align-items: center;
  justify-content: center;
  writing-mode: vertical-rl;
  letter-spacing: 3px;
  color: #6b7488;
}
.mrd-left-tabs :deep(.el-tabs__item:hover) { color: #a9b1c3; }
.mrd-left-tabs :deep(.el-tabs__item.is-active) {
  color: #c4b5fd;
  background-color: rgba(108, 92, 231, 0.14);
  box-shadow: inset 3px 0 0 0 #6c5ce7;
}
.mrd-left-tabs :deep(.el-tabs__content) {
  height: 100%;
  min-height: 0;
  padding: 0;
  background: transparent;
}
.mrd-left-tabs :deep(.el-tab-pane) { height: 100%; min-height: 0; }

.mrd-storyboard-center {
  height: 100%;
  box-sizing: border-box;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
}
.mrd-storyboard-meta {
  flex: none;
  font-size: 11.5px;
  color: #55607a;
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 0 10px;
}
.mrd-open-right { display: none; }
.mrd-storyboard-right {
  height: 100%;
  background: #151821;
  min-height: 0;
}
.mrd-storyboard-right :deep(.el-tabs) { background-color: #151821; border: none; }
.mrd-storyboard-right :deep(.el-tabs__header) { background-color: #272a33; border-bottom: solid 1px #2a3042; }
.mrd-storyboard-right :deep(.el-tabs__item:not(.is-disabled):hover) { color: #fff; }
.mrd-storyboard-right :deep(.el-tabs__item.is-active) { background-color: #151821; border-right-color: #2a3042; border-left-color: #2a3042; margin-left: 0; color: #fff; }
.mrd-right-pane {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.mrd-right-pane-title {
  flex: none;
  font-size: 12px;
  font-weight: 600;
  color: #a9b1c3;
  padding: 2px 2px 6px;
}
.mrd-right-pane-body {
  flex: 1;
  min-height: 0;
  overflow: auto;
}
.mrd-h3-batch { display: flex; flex-direction: column; gap: 10px; }
.mrd-h3-batch-set { display: flex; align-items: center; gap: 8px; }
.mrd-h3-batch-label { font-size: 12px; color: #a9b1c3; white-space: nowrap; }
.mrd-h3-batch-count { margin-left: auto; font-size: 11px; color: #6b7488; }
.mrd-h3-batch-tip { padding: 10px 12px; background: #151821; border: 1px solid #2a3042; border-radius: 6px; font-size: 11.5px; color: #8b93a6; }
.mrd-h3-batch-head { display: flex; justify-content: space-between; font-size: 12px; color: #c4b5fd; }
.mrd-h3-batch-cur { font-size: 11.5px; color: #8b93a6; word-break: break-all; }
.mrd-h3-batch-logs { max-height: 120px; overflow: auto; background: #10131b; border: 1px solid #222736; border-radius: 6px; padding: 6px 8px; }
.mrd-h3-batch-log { font-size: 11px; color: #f59e0b; line-height: 1.6; word-break: break-all; }
.mrd-h3-batch :deep(.el-progress-bar__outer) { background-color: #262c3d; }
.mrd-h3-batch :deep(.el-progress-bar__inner) { background: linear-gradient(90deg, #6c5ce7, #4d6bfe); }

@media (max-width: 1100px) {
  .mrd-open-right { display: inline-flex; margin-left: auto; }
}
</style>
