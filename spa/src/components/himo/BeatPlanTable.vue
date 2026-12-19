<script setup>
// 策略3：分镜规划表微调面板。规划完成后弹出，用户可增删事件镜、改事件描述/时长、
// 调整批次归属，确认后写回 ImportState，再由分镜设计步骤按规划逐批执行。
import { onBeforeUnmount, ref, watch } from "vue";
import { Rank } from "@element-plus/icons-vue";
import {
  planTableVisible, getPlanTable, confirmPlan, closePlanTable,
} from "../../utils/importController.js";

const beats = ref([]);       // [{index, source_ref, event, suggested_duration, source_text, batch, origin_batch}]
const meta = ref(null);
const selectedRows = ref([]); // 多选行，用于手动合并规划

watch(planTableVisible, (v) => {
  if (!v) return;
  const t = getPlanTable();
  if (!t) return;
  meta.value = t.planMeta;
  selectedRows.value = [];
  // 把 batch 归属反查到每个 beat，并记下原始批次用于回填原文
  const beatBatch = {};
  (t.planBatches || []).forEach((bt) => {
    (bt.beat_indices || []).forEach((idx) => { beatBatch[idx] = bt.batch_index; });
  });
  beats.value = (t.beatPlan || []).map((b) => ({
    ...b,
    batch: beatBatch[b.index] || 1,
    origin_batch: beatBatch[b.index] || 1,
  }));
});

function removeBeat(idx) {
  beats.value = beats.value.filter((b) => b.index !== idx);
  selectedRows.value = selectedRows.value.filter((b) => b.index !== idx);
}

function onSelectionChange(rows) {
  selectedRows.value = rows || [];
}

/** 手动合并：按表格顺序把所选镜的故事正文/事件并入第一镜，删除其余镜 */
function mergeSelected() {
  const picked = new Set(selectedRows.value.map((b) => Number(b.index)));
  const ordered = beats.value.filter((b) => picked.has(Number(b.index)));
  if (ordered.length < 2) return;
  const first = ordered[0];
  const pos = beats.value.findIndex((b) => b.index === first.index);
  const source_text = ordered
    .map((b) => String(b.source_text || "").trim())
    .filter(Boolean)
    .join("\n\n");
  const event = ordered
    .map((b) => String(b.event || "").trim())
    .filter(Boolean)
    .join("；")
    .slice(0, 60);
  const suggested_duration = Math.min(
    15,
    ordered.reduce((sum, b) => sum + (Number(b.suggested_duration) || 10), 0)
  );
  const starts = ordered.map((b) => (b.source_start == null ? NaN : Number(b.source_start))).filter((n) => Number.isInteger(n));
  const ends = ordered.map((b) => (b.source_end == null ? NaN : Number(b.source_end))).filter((n) => Number.isInteger(n));
  const merged = {
    ...first,
    event,
    source_text,
    source_mode: ordered.some((b) => b.source_mode === "char") ? "char" : "line",
    source_start: starts.length ? Math.min(...starts) : null,
    source_end: ends.length ? Math.max(...ends) : null,
    suggested_duration,
  };
  beats.value = beats.value.filter((b) => !picked.has(Number(b.index)));
  beats.value.splice(pos < 0 ? 0 : pos, 0, merged);
  beats.value = beats.value.map((b, i) => ({ ...b, index: i + 1 }));
  selectedRows.value = [];
  if (meta.value) {
    meta.value = { ...meta.value, total_beats: beats.value.length, total_batches: maxBatch() };
  }
}

// 仅手柄可拖：pointer 事件自绘图标 ghost + 插入线，不触发浏览器原生行占位拖拽
const dragState = ref(null);     // { from, x, y, pointerId }
const dragIndicator = ref(null); // { top, left, width }
function rowClassName({ row }) { return `mrd-plan-row mrd-plan-row-${row.index}`; }

function clearDrag() {
  dragState.value = null;
  dragIndicator.value = null;
  document.body.style.userSelect = "";
  document.body.style.cursor = "";
  window.removeEventListener("pointermove", onPointerMove);
  window.removeEventListener("pointerup", onPointerUp);
  window.removeEventListener("pointercancel", onPointerCancel);
}
onBeforeUnmount(clearDrag);

function startDrag(e, row) {
  if (e.button != null && e.button !== 0) return;
  const from = beats.value.findIndex((b) => b.index === row.index);
  if (from < 0) return;
  e.preventDefault();
  dragState.value = { from, x: e.clientX, y: e.clientY, pointerId: e.pointerId };
  dragIndicator.value = null;
  document.body.style.userSelect = "none";
  document.body.style.cursor = "grabbing";
  window.addEventListener("pointermove", onPointerMove);
  window.addEventListener("pointerup", onPointerUp);
  window.addEventListener("pointercancel", onPointerCancel);
}

function onPointerMove(e) {
  const d = dragState.value;
  if (!d || (d.pointerId != null && e.pointerId !== d.pointerId)) return;
  d.x = e.clientX;
  d.y = e.clientY;
  const el = document.elementFromPoint(e.clientX, e.clientY);
  const tr = el?.closest?.("tr.mrd-plan-row");
  if (!tr) { dragIndicator.value = null; return; }
  const m = String(tr.className || "").match(/mrd-plan-row-(\d+)/);
  if (!m) return;
  const rect = tr.getBoundingClientRect();
  const before = e.clientY < rect.top + rect.height / 2;
  dragIndicator.value = {
    top: before ? rect.top : rect.bottom,
    left: rect.left,
    width: rect.width,
    to: beats.value.findIndex((b) => b.index === Number(m[1])) + (before ? 0 : 1),
  };
}

function onPointerUp(e) {
  const d = dragState.value;
  if (!d || (d.pointerId != null && e.pointerId !== d.pointerId)) return;
  const to = dragIndicator.value?.to;
  const from = d.from;
  clearDrag();
  if (to == null || to < 0 || to > beats.value.length) return;
  // 落到原位或紧邻后方均视为不变；splice 前移后目标索引需 -1
  if (to === from || to === from + 1) return;
  const arr = beats.value.slice();
  const [moved] = arr.splice(from, 1);
  arr.splice(to > from ? to - 1 : to, 0, moved);
  // 拖拽后重新编号，保持 index 与显示顺序一致（source_ref / origin_batch 不变）
  beats.value = arr.map((b, i) => ({ ...b, index: i + 1 }));
}
function onPointerCancel() { clearDrag(); }

function maxBatch() {
  return Math.max(1, ...beats.value.map((b) => Number(b.batch) || 1));
}
function onConfirm() {
  const edited = {
    beat_plan: beats.value.map((b, i) => ({
      index: i + 1,
      source_ref: b.source_ref,
      source_mode: b.source_mode || "line",
      source_start: b.source_start ?? null,
      source_end: b.source_end ?? null,
      event: b.event,
      suggested_duration: b.suggested_duration,
      source_text: b.source_text || "", // P0：每镜独占原文片段，随行一起写回
    })),
    // 按用户选择的 batch 归属重建批次；每批 source_text 由 applyPlanEdits 从上述片段拼接
    batches: groupBatches(),
  };
  confirmPlan(edited);
}
function groupBatches() {
  const map = {};
  beats.value.forEach((b, i) => {
    const key = Number(b.batch) || 1;
    if (!map[key]) map[key] = { indices: [], sources: [], starts: [], ends: [] };
    map[key].indices.push(i + 1);
    const src = String(b.source_text || "").trim();
    if (src && !map[key].sources.includes(src)) map[key].sources.push(src);
    const start = b.source_start == null ? NaN : Number(b.source_start);
    const end = b.source_end == null ? NaN : Number(b.source_end);
    if (Number.isInteger(start)) map[key].starts.push(start);
    if (Number.isInteger(end)) map[key].ends.push(end);
  });
  return Object.keys(map).sort((a, b) => Number(a) - Number(b)).map((k, i) => {
    const source_text = map[k].sources.join("\n\n");
    const isChar = beats.value.some((b) => (Number(b.batch) || 1) === Number(k) && b.source_mode === "char");
    return {
      batch_index: i + 1,
      beat_indices: map[k].indices,
      source_mode: isChar ? "char" : "line",
      source_start: map[k].starts.length ? Math.min(...map[k].starts) : 0,
      source_end: map[k].ends.length ? Math.max(...map[k].ends) : 0,
      source_text,
      context_chars: source_text.length,
    };
  });
}
</script>

<template>
  <el-dialog
    :model-value="planTableVisible"
    title="分镜规划表 · 微调确认"
    width="860px"
    :close-on-click-modal="false"
    @update:model-value="closePlanTable"
  >
    <div class="mrd-plan-meta" v-if="meta">
      共 {{ meta.total_beats }} 镜 · {{ meta.total_batches }} 批 · {{ meta.sessions_used }} 会话 —
      拖动首列手柄排序、改事件描述/时长、删除镜、调整批次归属；点「原文」气泡查看/修改该镜故事正文，
      勾选多行可手动合并规划；确认后执行分镜设计。
    </div>
    <div class="mrd-plan-toolbar">
      <el-button size="small" :disabled="selectedRows.length < 2" @click="mergeSelected">合并所选</el-button>
      <span class="mrd-plan-toolbar-hint">已选 {{ selectedRows.length }} 镜</span>
    </div>
    <el-table
      :data="beats" size="small" border height="420" class="mrd-plan-table"
      :row-class-name="rowClassName"
      @selection-change="onSelectionChange"
    >
      <el-table-column type="selection" width="40" />
      <el-table-column label="排序" width="56">
        <template #default="{ row }">
          <span
            class="mrd-plan-handle"
            title="按住图标拖拽排序"
            @pointerdown="startDrag($event, row)"
          ><el-icon><Rank /></el-icon></span>
        </template>
      </el-table-column>
      <el-table-column label="镜" width="46" type="index" />
      <el-table-column label="事件描述" min-width="230">
        <template #default="{ row }">
          <el-input v-model="row.event" size="small" />
        </template>
      </el-table-column>
      <el-table-column label="故事正文" width="88">
        <template #default="{ row }">
          <el-popover placement="top-start" :width="460" trigger="click">
            <template #reference>
              <el-button size="small" text type="primary">原文</el-button>
            </template>
            <div class="mrd-plan-src-head">镜 {{ row.index }} 对应故事正文（字符 {{ row.source_start }}–{{ row.source_end }}，可手动修改/合并）</div>
            <el-input
              v-model="row.source_text"
              type="textarea"
              :rows="8"
              placeholder="该镜对应的故事正文片段"
            />
            <div class="mrd-plan-src-foot">确认后随规划写入；合并多选时按表格顺序拼接。</div>
          </el-popover>
        </template>
      </el-table-column>
      <el-table-column label="时长(秒)" width="90">
        <template #default="{ row }">
          <el-input-number v-model="row.suggested_duration" :min="5" :max="15" size="small" controls-position="right" />
        </template>
      </el-table-column>
      <el-table-column label="批次" width="80">
        <template #default="{ row }">
          <el-select v-model="row.batch" size="small">
            <el-option v-for="n in maxBatch()" :key="n" :value="n" :label="`批${n}`" />
          </el-select>
        </template>
      </el-table-column>
      <el-table-column label="操作" width="56">
        <template #default="{ row }">
          <el-button size="small" text type="danger" @click="removeBeat(row.index)">删</el-button>
        </template>
      </el-table-column>
    </el-table>
    <div
      v-if="dragState"
      class="mrd-plan-drag-ghost"
      :style="{ left: `${dragState.x + 12}px`, top: `${dragState.y + 12}px` }"
    ><el-icon><Rank /></el-icon></div>
    <div
      v-if="dragIndicator"
      class="mrd-plan-drop-line"
      :style="{ top: `${dragIndicator.top}px`, left: `${dragIndicator.left}px`, width: `${dragIndicator.width}px` }"
    ></div>
    <template #footer>
      <el-button @click="closePlanTable">稍后再说</el-button>
      <el-button type="primary" @click="onConfirm">确认规划并生成分镜</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-plan-meta { font-size: 12px; color: #909399; margin-bottom: 8px; line-height: 1.5; }
.mrd-plan-toolbar { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
.mrd-plan-toolbar-hint { font-size: 12px; color: #909399; }
.mrd-plan-src-head { font-size: 12px; font-weight: 600; color: #cdd6f4; margin-bottom: 6px; }
.mrd-plan-src-foot { font-size: 11px; color: #8b93a6; margin-top: 6px; line-height: 1.5; }
.mrd-plan-table { width: 100%; }
.mrd-plan-handle {
  display: inline-flex; align-items: center; justify-content: center;
  width: 22px; height: 22px; cursor: grab; user-select: none; touch-action: none;
  color: #909399; font-size: 16px; line-height: 1; border-radius: 4px;
}
.mrd-plan-handle:hover { color: #409eff; background: rgba(64, 158, 255, 0.12); }
.mrd-plan-handle:active { cursor: grabbing; }
.mrd-plan-drag-ghost {
  position: fixed; z-index: 3000; pointer-events: none;
  width: 26px; height: 26px; display: flex; align-items: center; justify-content: center;
  background: #409eff; color: #fff; border-radius: 6px; font-size: 15px;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.32);
}
.mrd-plan-drop-line {
  position: fixed; z-index: 2999; pointer-events: none;
  height: 2px; background: #409eff; box-shadow: 0 0 6px rgba(64, 158, 255, 0.85);
}
:deep(.mrd-plan-row) { transition: background 0.15s; }
</style>
