<script setup>
// Excel 导入弹窗：文件选择 + 模板下载 + 自动转H3勾选 + 两阶段进度 + 结果汇总。
// mode=storyboard：导入分镜（及可选主体）；mode=subjects：仅导入主体。
import { computed, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import { excelTemplateUrl } from "../../api/client.js";
import {
  loadWorkbook, parseWorkbook, buildSegmentFromShot, registerShotMedia,
  upsertSubjectEntry, convertH3, downloadTemplate, exportStoryboardExcel,
} from "../../utils/excelImport.js";

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  mode: { type: String, default: "storyboard" }, // storyboard | subjects
});
const emit = defineEmits(["update:modelValue", "imported"]);

const ws = useWorkspace();
const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit("update:modelValue", v),
});

const file = ref(null);
const dragging = ref(false);
const autoH3 = ref(false);
const busy = ref(false);
const cancelled = ref(false);
const fileInput = ref(null);

const phase = ref(0); // 0 未开始 1 解析/上传/写入 2 H3 转换 3 完成
const stage1 = ref({ done: 0, total: 0, label: "" });
const stage2 = ref({ done: 0, total: 0, label: "" });
const result = ref(null);
const log = ref([]);

const isSubjectsMode = computed(() => props.mode === "subjects");
const title = computed(() => (isSubjectsMode.value ? "主体 Excel 导入" : "分镜 Excel 导入"));
const stage1Percent = computed(() => stage1.value.total ? Math.round((stage1.value.done / stage1.value.total) * 100) : 0);
const stage2Percent = computed(() => stage2.value.total ? Math.round((stage2.value.done / stage2.value.total) * 100) : 0);

watch(visible, (open) => {
  if (open) reset();
});

function reset() {
  file.value = null;
  dragging.value = false;
  autoH3.value = false;
  busy.value = false;
  cancelled.value = false;
  phase.value = 0;
  stage1.value = { done: 0, total: 0, label: "" };
  stage2.value = { done: 0, total: 0, label: "" };
  result.value = null;
  log.value = [];
  if (fileInput.value) fileInput.value.value = "";
}

function onFileChange(e) {
  const f = e.target.files?.[0];
  if (f) pickFile(f);
}
function pickFile(f) {
  const name = String(f.name || "").toLowerCase();
  if (!/\.(xlsx|xls)$/.test(name)) {
    ElMessage.warning("请选择 .xlsx 或 .xls 文件");
    return;
  }
  file.value = f;
  result.value = null;
}
function onDrop(e) {
  dragging.value = false;
  const f = e.dataTransfer?.files?.[0];
  if (f) pickFile(f);
}
function onDragOver() { dragging.value = true; }
function onDragLeave() { dragging.value = false; }

async function onDownloadTemplate() {
  // 优先走后端静态链接（仓库内模板文件）；失败时回退前端 SheetJS 即时生成。
  try {
    const resp = await fetch(excelTemplateUrl, { method: "GET" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    const ct = resp.headers.get("content-type") || "";
    if (ct.includes("application/json")) throw new Error("模板文件不可用");
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "Excel导入模板.xlsx";
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  } catch (err) {
    try {
      await downloadTemplate();
    } catch (err2) {
      ElMessage.error(`模板下载失败：${err2?.message || err2}`);
    }
  }
}

async function onExportStoryboard() {
  if (busy.value) return;
  if (!ws.timeline.segments.length) {
    ElMessage.warning("当前没有可导出的分镜");
    return;
  }
  try {
    const fps = Number(ws.widgets.frame_rate) || 24;
    const n = await exportStoryboardExcel(ws.timeline.segments, ws.subjects.subjects, fps);
    ElMessage.success(`已导出 ${n} 个分镜（含主体表）`);
  } catch (err) {
    ElMessage.error(`导出失败：${err?.message || err}`);
  }
}

function checkCancel() {
  if (cancelled.value) throw new Error("__CANCELLED__");
}

function close() {
  if (busy.value) {
    cancelled.value = true;
    return;
  }
  visible.value = false;
}

async function runImport() {
  if (!file.value) {
    ElMessage.warning("请先选择 Excel 文件");
    return;
  }
  busy.value = true;
  cancelled.value = false;
  phase.value = 1;
  log.value = [];
  const stats = { shotRows: 0, subjectRows: 0, mediaUploaded: 0, mediaFailed: 0, h3Done: 0, h3Failed: 0 };
  const newSegments = [];
  let subjectsAdded = 0;
  let childrenAdded = 0;
  try {
    const wb = await loadWorkbook(file.value);
    const parsed = parseWorkbook(wb);

    if (isSubjectsMode.value) {
      const rows = parsed.subjects;
      stats.subjectRows = rows.length;
      stage1.value = { done: 0, total: rows.length, label: "解析主体" };
      for (let i = 0; i < rows.length; i++) {
        checkCancel();
        const r = upsertSubjectEntry(ws.subjects.subjects, rows[i]);
        if (r.added) subjectsAdded++;
        childrenAdded += r.children;
        log.value.push(...r.errors.map((m) => `主体第 ${i + 1} 行：${m}`));
        stage1.value = { done: i + 1, total: rows.length, label: `主体「${rows[i].name || "未命名"}」` };
        await nextTickFrame();
      }
    } else {
      const rows = parsed.shots;
      stats.shotRows = rows.length;
      const fps = Number(ws.widgets.frame_rate) || 24;
      let start = 0;
      const last = ws.timeline.segments[ws.timeline.segments.length - 1];
      if (last) start = (last.start || 0) + (last.length || 0);
      stage1.value = { done: 0, total: rows.length, label: "解析分镜" };
      for (let i = 0; i < rows.length; i++) {
        checkCancel();
        const seg = buildSegmentFromShot(rows[i], fps, start);
        start += seg.length;
        await registerShotMedia(rows[i], seg, stats, log.value);
        ws.timeline.segments.push(seg);
        // 保留响应式代理引用：H3 转出一个就立即写入，UI 不用等整批结束才刷新
        newSegments.push(ws.timeline.segments[ws.timeline.segments.length - 1]);
        stage1.value = { done: i + 1, total: rows.length, label: `分镜 ${i + 1}` };
        await nextTickFrame();
      }
      // 主体 sheet（可选）
      if (parsed.subjects.length) {
        for (let i = 0; i < parsed.subjects.length; i++) {
          checkCancel();
          const r = upsertSubjectEntry(ws.subjects.subjects, parsed.subjects[i]);
          if (r.added) subjectsAdded++;
          childrenAdded += r.children;
          log.value.push(...r.errors.map((m) => `主体第 ${i + 1} 行：${m}`));
        }
        stats.subjectRows = parsed.subjects.length;
      }
    }

    if (!stats.shotRows && !stats.subjectRows) {
      ElMessage.info("未找到可导入的分镜或主体数据（检查 sheet 名与表头）");
    }

    // 阶段二：H3 转换（仅分镜模式 + 勾选）
    if (!isSubjectsMode.value && autoH3.value && newSegments.length) {
      checkCancel();
      phase.value = 2;
      stage2.value = { done: 0, total: newSegments.length, label: "开始转换" };
      for (let i = 0; i < newSegments.length; i++) {
        checkCancel();
        const seg = newSegments[i];
        try {
          const h3 = await convertH3(seg, ws.llm);
          seg.h3PromptJson = h3;
          ws.markDirty();
          stats.h3Done++;
        } catch (err) {
          stats.h3Failed++;
          log.value.push(`分镜 ${i + 1} H3 转换失败：${err?.message || err}`);
        }
        stage2.value = { done: i + 1, total: newSegments.length, label: `分镜 ${i + 1}` };
        await nextTickFrame();
      }
    }

    // 写入收尾
    if (stats.shotRows || stats.subjectRows) {
      ws.markDirty();
      emit("imported", { mode: props.mode, firstNewId: newSegments[0]?.id || "" });
    }
    phase.value = 3;
    result.value = { ...stats, subjectsAdded, childrenAdded };

  } catch (err) {
    if (String(err?.message) === "__CANCELLED__") {
      ElMessage.info("已取消导入");
    } else {
      ElMessage.error(`导入失败：${err?.message || err}`);
    }
    phase.value = 0;
  } finally {
    busy.value = false;
    cancelled.value = false;
  }
}

function nextTickFrame() {
  return new Promise((r) => requestAnimationFrame(() => r()));
}
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="title"
    width="640px"
    class="mrd-excel-dialog"
    :close-on-click-modal="false"
    :before-close="close"
    append-to-body
  >
    <div class="mrd-excel-body">
      <!-- 文件选择 -->
      <div
        class="mrd-excel-drop"
        :class="{ dragging }"
        @click="!busy && fileInput?.click()"
        @drop.prevent="onDrop"
        @dragover.prevent="onDragOver"
        @dragleave.prevent="onDragLeave"
      >
        <el-icon class="mrd-excel-drop-icon"><UploadFilled /></el-icon>
        <div class="mrd-excel-drop-title">
          {{ file ? file.name : (isSubjectsMode ? '点击或拖放主体 Excel 文件（.xlsx/.xls）' : '点击或拖放分镜 Excel 文件（.xlsx/.xls）') }}
        </div>
        <div class="mrd-excel-drop-sub">读取「{{ isSubjectsMode ? '主体' : '分镜' }}」sheet，按模板表头映射列</div>
        <input
          ref="fileInput"
          type="file"
          accept=".xlsx,.xls"
          class="mrd-excel-file-input"
          :disabled="busy"
          @change="onFileChange"
        />
      </div>

      <!-- 模板下载 / 导出当前分镜 + 勾选 -->
      <div class="mrd-excel-options">
        <div class="mrd-excel-options-left">
          <el-button size="small" link type="primary" :icon="'Download'" :disabled="busy" @click="onDownloadTemplate">下载模板</el-button>
          <el-button
            v-if="!isSubjectsMode"
            size="small"
            link
            type="primary"
            :icon="'Upload'"
            :disabled="busy || !ws.timeline.segments.length"
            @click="onExportStoryboard"
          >导出当前分镜</el-button>
        </div>
        <el-checkbox v-model="autoH3" :disabled="busy || isSubjectsMode">
          自动转 H3 提示词（导入完成后逐镜转换）
        </el-checkbox>
      </div>

      <!-- 阶段一进度 -->
      <div v-if="phase >= 1" class="mrd-excel-progress">
        <div class="mrd-excel-progress-head">
          <span>阶段一 · 解析 / 上传 / 写入</span>
          <span>{{ stage1.done }}/{{ stage1.total }} · {{ stage1Percent }}%</span>
        </div>
        <el-progress :percentage="stage1Percent" :stroke-width="8" :show-text="false" />
        <div class="mrd-excel-progress-cur">{{ stage1.label }}</div>
      </div>

      <!-- 阶段二进度 -->
      <div v-if="phase >= 2" class="mrd-excel-progress fade-in">
        <div class="mrd-excel-progress-head">
          <span>阶段二 · H3 提示词转换</span>
          <span>{{ stage2.done }}/{{ stage2.total }} · {{ stage2Percent }}%</span>
        </div>
        <el-progress :percentage="stage2Percent" :stroke-width="8" :show-text="false" status="success" />
        <div class="mrd-excel-progress-cur">{{ stage2.label }}</div>
      </div>

      <!-- 结果汇总 -->
      <el-alert
        v-if="phase === 3 && result"
        class="mrd-excel-result"
        type="success"
        :closable="false"
        show-icon
      >
        <template #title>
          导入完成：分镜 {{ result.shotRows }} · 主体 {{ result.subjectsAdded }}（引用资源 {{ result.childrenAdded }}）
          <template v-if="!isSubjectsMode && autoH3"> · H3 成功 {{ result.h3Done }} / 失败 {{ result.h3Failed }}</template>
          · 媒体登记 {{ result.mediaUploaded }} / 失败 {{ result.mediaFailed }}
        </template>
      </el-alert>
      <div v-if="log.length" class="mrd-excel-log">
        <div class="mrd-excel-log-title">处理详情</div>
        <div v-for="(line, i) in log" :key="i" class="mrd-excel-log-line">{{ line }}</div>
      </div>
    </div>

    <template #footer>
      <el-button :disabled="busy && !cancelled" @click="close">{{ busy ? '取消' : '关闭' }}</el-button>
      <el-button v-if="!busy || cancelled" type="primary" :disabled="!file" @click="runImport">开始导入</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-excel-body { display: flex; flex-direction: column; gap: 14px; }
.mrd-excel-drop {
  position: relative; border: 1.5px dashed rgba(167, 139, 250, 0.5); border-radius: 10px;
  padding: 22px 16px; text-align: center; cursor: pointer; transition: all 0.15s ease;
  background: rgba(108, 92, 231, 0.05);
}
.mrd-excel-drop:hover, .mrd-excel-drop.dragging {
  border-color: #a78bfa; background: rgba(108, 92, 231, 0.12);
}
.mrd-excel-drop-icon { font-size: 30px; color: #a78bfa; }
.mrd-excel-drop-title { margin-top: 8px; font-size: 13px; color: #edeef5; font-weight: 600; word-break: break-all; }
.mrd-excel-drop-sub { margin-top: 4px; font-size: 11.5px; color: #6b7488; }
.mrd-excel-file-input { position: absolute; inset: 0; opacity: 0; width: 100%; pointer-events: none; }
.mrd-excel-options { display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap; }
.mrd-excel-options-left { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.mrd-excel-options :deep(.el-checkbox__label) { color: #a9b1c3; font-size: 12px; }
.mrd-excel-progress { padding: 10px 12px; background: #151821; border: 1px solid #2a3042; border-radius: 8px; }
.mrd-excel-progress-head { display: flex; justify-content: space-between; font-size: 12px; color: #c4b5fd; margin-bottom: 6px; }
.mrd-excel-progress-cur { margin-top: 6px; font-size: 11px; color: #6b7488; word-break: break-all; }
.mrd-excel-progress :deep(.el-progress-bar__outer) { background-color: #262c3d; }
.mrd-excel-progress :deep(.el-progress-bar__inner) { background: linear-gradient(90deg, #6c5ce7, #4d6bfe); }
.mrd-excel-result :deep(.el-alert__title) { line-height: 1.6; font-size: 12px; }
.mrd-excel-log { max-height: 120px; overflow: auto; background: #10131b; border: 1px solid #222736; border-radius: 8px; padding: 8px 10px; }
.mrd-excel-log-title { font-size: 11.5px; color: #a9b1c3; margin-bottom: 4px; }
.mrd-excel-log-line { font-size: 11px; color: #f59e0b; line-height: 1.6; word-break: break-all; }
.fade-in { animation: mrd-fade-in 0.25s ease; }
@keyframes mrd-fade-in { from { opacity: 0; transform: translateY(-4px); } to { opacity: 1; transform: translateY(0); } }
</style>
