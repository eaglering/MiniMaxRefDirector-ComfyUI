<script setup>
// Himo 对话精灵抽屉：宽度可拖拽（360-800px），组合 tab 条 / 消息区 / 输入区 /
// 历史面板 / 新增会话配置弹窗；带回按钮在 HimoComposer 顶栏（与全局提示词同级）
import { computed, ref, watch } from "vue";
import { useHimo } from "../../stores/himo.js";
import { useWorkspace } from "../../stores/workspace.js";
import { initTaskSnapshots } from "../../utils/importController.js";
import HimoSessionTabs from "./HimoSessionTabs.vue";
import HimoMessageList from "./HimoMessageList.vue";
import HimoTaskList from "./HimoTaskList.vue";
import HimoComposer from "./HimoComposer.vue";
import HimoNewSessionDialog from "./HimoNewSessionDialog.vue";
import HimoHistoryPanel from "./HimoHistoryPanel.vue";

const himo = useHimo();
const ws = useWorkspace();

const visible = computed({
  get: () => himo.drawerVisible,
  set: (v) => {
    himo.drawerVisible = !!v;
  },
});

const session = computed(() => himo.activeSession);

const showNew = ref(false);
const showHistory = ref(false);

function onNew() {
  showHistory.value = false;
  showNew.value = true;
}

watch(
  () => ws.loaded,
  (loaded) => {
    // 刷新后数据到位：还原任务列表/日志/规划表，并标记被中断的步骤
    if (loaded) initTaskSnapshots();
  },
  { immediate: true }
);
</script>

<template>
  <el-drawer
    v-model="visible"
    title="对话精灵"
    :size="drawerSize"
    append-to-body
    :close-on-click-modal="true"
    resizable
    resizable-min="20%"
    resizable-max="80%"
    class="mrd-himo-drawer"
  >
    <div class="mrd-himo-body">
      <HimoSessionTabs @new="onNew" @history="showHistory = !showHistory" />
      <div class="mrd-himo-stage">
        <!-- 按会话 id 重挂载：切换 tab 时消息区虚拟滚动、任务列表/日志、输入框一起切换 -->
        <HimoMessageList :key="session?.id || 'none'" :session="session" />
        <HimoHistoryPanel v-model="showHistory" />
      </div>
      <!-- 任务列表（timeline）：分镜导入 / 生成提示词 会话，输入框上方 -->
      <HimoTaskList
        v-if="session?.kind === 'import' || session?.kind === 'generate'"
        :key="`tasks-${session?.id}`"
        :session="session"
      />
      <!-- 输入框不按会话重挂载：草稿已存在 session.draft，重挂载反而丢失输入焦点与本地技能列表 -->
      <HimoComposer :session="session" />
    </div>
  </el-drawer>
  <HimoNewSessionDialog v-model="showNew" />
</template>

<style scoped>
.mrd-himo-body {
  height: 100%;
  display: flex;
  flex-direction: column;
  gap: 6px;
  position: relative;
}
.mrd-himo-stage {
  flex: 1;
  min-height: 0;
  position: relative;
  display: flex;
  flex-direction: column;
  overflow: hidden;
  background: #10131b;
}
</style>

<style>
/* el-drawer 内部：宽度拖拽把手 + 深色化 */
.mrd-himo-drawer .el-drawer__header { margin-bottom: 0; padding: 14px 18px 8px; color: #e8eaf0; }
.mrd-himo-drawer .el-drawer__body { padding: 0; background: #12151d; position: relative; }
.mrd-himo-drawer .el-drawer__body:hover::before { background: rgba(108, 92, 231, 0.25); }
.mrd-himo-pop { background: #171b26 !important; border: 1px solid #2a3042 !important; }
</style>
