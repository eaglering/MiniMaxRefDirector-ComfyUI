<script setup>
// 策略3：分镜规划表微调面板。规划完成后弹出，用户可增删事件镜、改事件描述/时长、
// 调整批次归属，确认后写回 ImportState，再由分镜设计步骤按规划逐批执行。
import { ref, watch } from "vue";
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
function moveBeat(idx, delta) {
  const i = beats.value.findIndex((b) => b.index === idx);
  const j = i + delta;
  if (i < 0 || j < 0 || j >= beats.value.length) return;
  const arr = beats.value.slice();
  [arr[i], arr[j]] = [arr[j], arr[i]];
  beats.value = arr;
}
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
    })),
    // 按用户选择的 batch 归属重建批次，source_text 由执行阶段从原文片段回填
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
      可改事件描述/时长、删除镜、上移下移、调整批次归属；确认后执行分镜设计。
    </div>
    <el-table :data="beats" size="small" border height="440" class="mrd-plan-table">
      <el-table-column label="镜" width="50" type="index" />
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
      <el-table-column label="操作" width="120">
        <template #default="{ row }">
          <el-button size="small" text @click="moveBeat(row.index, -1)">↑</el-button>
          <el-button size="small" text @click="moveBeat(row.index, 1)">↓</el-button>
          <el-button size="small" text type="danger" @click="removeBeat(row.index)">删</el-button>
        </template>
      </el-table-column>
    </el-table>
    <template #footer>
      <el-button @click="closePlanTable">稍后再说</el-button>
      <el-button type="primary" @click="onConfirm">确认规划并生成分镜</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-plan-meta { font-size: 12px; color: #909399; margin-bottom: 8px; line-height: 1.5; }
.mrd-plan-table { width: 100%; }
</style>
