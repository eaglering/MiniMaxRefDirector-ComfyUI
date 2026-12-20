<script setup>
// 历史会话面板：每项支持"还原"（切回当前对话）与"删除"（连带关闭站点会话）
import { computed } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useHimo } from "../../stores/himo.js";

const props = defineProps({
  modelValue: { type: Boolean, default: false },
});
const emit = defineEmits(["update:modelValue"]);

const himo = useHimo();

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit("update:modelValue", v),
});

function relTime(ts) {
  if (!ts) return "";
  const diff = Date.now() - Number(ts);
  const m = Math.floor(diff / 60000);
  if (m < 1) return "刚刚";
  if (m < 60) return `${m} 分钟前`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h} 小时前`;
  const d = Math.floor(h / 24);
  if (d < 30) return `${d} 天前`;
  return new Date(ts).toLocaleDateString();
}

function restore(s) {
  himo.restoreSession(s.id);
  visible.value = false;
}

function remove(s) {
  const ids = Object.keys(s.chatIds || {}).length;
  ElMessageBox.confirm(
    ids
      ? `删除会话记录将同时删除其关联的 ${ids} 个站点会话（按各自站点归属），删除后不可恢复。继续？`
      : "删除该历史会话记录？",
    "删除历史会话",
    {
      type: "warning",
      confirmButtonText: "删除",
      cancelButtonText: "取消",
      // 同步删除：确认后按钮保持 loading，站点会话删除完成才关闭提示框
      beforeClose: async (action, instance, done) => {
        if (action !== "confirm") {
          done();
          return;
        }
        instance.confirmButtonLoading = true;
        instance.confirmButtonText = "删除中…";
        try {
          await himo.deleteSession(s.id);
          ElMessage.success("已删除");
        } catch (e) {
          ElMessage.error(`删除失败：${e?.message || e}`);
        } finally {
          instance.confirmButtonLoading = false;
          done();
        }
      },
    }
  ).catch(() => {});
}
</script>

<template>
  <div v-if="visible" class="mrd-himo-history">
    <div class="mrd-himo-history-head">
      <span>历史会话</span>
      <button type="button" class="mrd-himo-history-close" @click="visible = false">×</button>
    </div>
    <div class="mrd-himo-history-list">
      <div v-if="!himo.archivedSessions.length" class="mrd-himo-history-empty">暂无历史会话</div>
      <div v-for="s in himo.archivedSessions" :key="s.id" class="mrd-himo-history-item">
        <div class="mrd-himo-history-info">
          <div class="mrd-himo-history-title">{{ s.title }}</div>
          <div class="mrd-himo-history-meta">
            {{ relTime(s.createdAt) }} · {{ himo.effectiveModeLabel(s) }} · {{ s.messages.length }} 条消息
          </div>
        </div>
        <div class="mrd-himo-history-ops">
          <el-button size="small" link type="primary" plain @click="restore(s)">还原</el-button>
          <el-button size="small" link type="danger" plain @click="remove(s)">删除</el-button>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.mrd-himo-history {
  position: absolute;
  top: 0;
  right: 12px;
  width: 300px;
  max-height: 60%;
  display: flex;
  flex-direction: column;
  border: 1px solid #2a3042;
  border-radius: 12px;
  background: #171b26;
  box-shadow: 0 8px 28px rgba(0, 0, 0, 0.5);
  z-index: 20;
}
.mrd-himo-history-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 12px;
  font-size: 12.5px;
  font-weight: 600;
  color: #cbd5e1;
  border-bottom: 1px solid #262c3d;
}
.mrd-himo-history-close {
  border: none;
  background: none;
  color: #6b7488;
  font-size: 16px;
  cursor: pointer;
}
.mrd-himo-history-close:hover { color: #e8eaf0; }
.mrd-himo-history-list { flex: 1; min-height: 0; overflow-y: auto; padding: 8px; display: flex; flex-direction: column; gap: 6px; }
.mrd-himo-history-empty { text-align: center; color: #4b5366; font-size: 12px; padding: 16px; }
.mrd-himo-history-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 10px;
  border: 1px solid #262c3d;
  border-radius: 9px;
  background: #151821;
}
.mrd-himo-history-info { flex: 1; min-width: 0; }
.mrd-himo-history-title {
  font-size: 11px;
  color: #e8eaf0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
.mrd-himo-history-meta { font-size: 10.5px; color: #6b7488; margin-top: 2px; }
.mrd-himo-history-ops { display: flex; flex: none; }
.mrd-himo-history-ops :deep(.el-button) { padding: 0; font-size: 11px; }
</style>
