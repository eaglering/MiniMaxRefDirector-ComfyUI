<script setup>
// 会话 tab 条：每个 tab 定宽 120px，超出横向滚动；右侧"新增会话""历史会话"
import { ElButton, ElMessage, ElMessageBox } from "element-plus";
import { useHimo } from "../../stores/himo.js";
import { Plus, Clock } from "@element-plus/icons-vue";

const himo = useHimo();

const emit = defineEmits(["new", "history"]);

function closeTab(id) {
  const session = himo.openSessions.find((s) => s.id === id);
  if (!session) return;
  const ids = Object.keys(session.chatIds || {}).length;
  // 无关联站点会话且无初始任务：直接关闭，无需确认
  if (!ids && !session.initialTask?.prompt) {
    void himo.closeSession(session.id);
    return;
  }
  ElMessageBox.confirm(
    ids
      ? `关闭会话将同时删除其关联的 ${ids} 个站点会话（按各自站点归属），删除后不可恢复。继续？`
      : "关闭该会话？",
    "关闭会话",
    {
      type: "warning",
      confirmButtonText: ids ? "关闭并删除站点会话" : "关闭",
      cancelButtonText: "取消",
      // 同步关闭：确认后按钮保持 loading，站点会话删除完成才关闭提示框
      beforeClose: async (action, instance, done) => {
        if (action !== "confirm") {
          done();
          return;
        }
        instance.confirmButtonLoading = true;
        instance.confirmButtonText = "关闭中…";
        try {
          await himo.closeSession(session.id);
        } catch (e) {
          ElMessage.error(`关闭失败：${e?.message || e}`);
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
  <div class="mrd-himo-tabs">
    <el-tabs
      v-model="himo.activeId"
      closable
      @tab-remove="closeTab"
    >
      <el-tab-pane
        v-for="s in himo.openSessions"
        :label="s.title"
        :key="s.id"
        :name="s.id"
      ></el-tab-pane>
    </el-tabs>
    <div class="mrd-himo-tab-actions">
      <el-button title="新增会话" link :icon="Plus" @click="emit('new')"></el-button>
      <el-button title="历史会话" link :icon="Clock" @click="emit('history')"></el-button>
    </div>
  </div>
</template>

<style scoped>
.mrd-himo-tabs { position: relative; padding-right: 70px; min-height: 40px; }
.mrd-himo-tabs::after {
  content: " ";
  height: 2px;
  display: block;
  background-color: #262c3d;
  position: absolute;
  bottom: -1px;
  left: 0;
  right: 0;
}
.mrd-himo-tabs :deep(.el-tabs__header) { margin: 0; }
.mrd-himo-tabs :deep(.el-tabs__item) { padding-left: 0; font-size: 11px; }
.mrd-himo-tabs :deep(.el-tabs--top>.el-tabs__header .el-tabs__item:nth-child(2), .el-tabs--bottom>.el-tabs__header .el-tabs__item:nth-child(2)) { padding-left: 16px; }
.mrd-himo-tab-actions { display: flex; position: absolute; right: 8px; top: 0; bottom: 0; align-items: center; }
</style>
