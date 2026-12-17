<script setup>
// 策略3：分镜规划表微调面板。规划完成后弹出，用户可增删事件镜、改事件描述/时长、
// 调整批次归属，确认后写回 ImportState，再由分镜设计步骤按规划逐批执行。
import { onBeforeUnmount, ref, watch } from "vue";
import { Rank } from "@element-plus/icons-vue";
import {
  planTableVisible, getPlanTable, confirmPlan, closePlanTable,
} from "../../utils/importController.js";

const beats = ref([]);       // [{index, source_ref, event, suggested_duration, batch, origin_batch}]
const meta = ref(null);
const sourceByBatch = ref({}); // {batch_index: source_text}，微调后回填原文

watch(planTableVisible, (v) => {
  if (!v) return;
  const t = getPlanTable();
  if (!t) return;
  meta.value = t.planMeta;
  sourceByBatch.value = t.sourceByBatch || {};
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
    if (!map[key]) map[key] = { indices: [], sources: [] };
    map[key].indices.push(i + 1);
    const src = sourceByBatch.value[b.origin_batch] || "";
    if (src && !map[key].sources.includes(src)) map[key].sources.push(src);
  });
  return Object.keys(map).sort((a, b) => Number(a) - Number(b)).map((k, i) => {
    const source_text = map[k].sources.join("\n\n");
    return {
      batch_index: i + 1,
      beat_indices: map[k].indices,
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
      拖动首列手柄排序、改事件描述/时长、删除镜、调整批次归属；确认后执行分镜设计。
    </div>
    <el-table
      :data="beats" size="small" border height="440" class="mrd-plan-table"
      :row-class-name="rowClassName"
    >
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
      <el-table-column label="事件描述" min-width="260">
        <template #default="{ row }">
          <el-input v-model="row.event" size="small" />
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
