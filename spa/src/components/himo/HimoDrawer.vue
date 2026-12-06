<script setup>
// Himo 对话精灵抽屉：宽度可拖拽（360-800px），组合 tab 条 / 消息区 / 输入区 /
// 历史面板 / 新增会话配置弹窗；带回按钮（增强会话）浮动在消息区上方
import { computed, ref } from "vue";
import { ElMessage } from "element-plus";
import { useHimo } from "../../stores/himo.js";
import HimoSessionTabs from "./HimoSessionTabs.vue";
import HimoMessageList from "./HimoMessageList.vue";
import HimoComposer from "./HimoComposer.vue";
import HimoNewSessionDialog from "./HimoNewSessionDialog.vue";
import HimoHistoryPanel from "./HimoHistoryPanel.vue";

const himo = useHimo();

const visible = computed({
  get: () => himo.drawerVisible,
  set: (v) => {
    himo.drawerVisible = !!v;
  },
});

const session = computed(() => himo.activeSession);

// ---- 带回（增强会话） ----
function bringBack() {
  if (!session.value) return;
  if (himo.bringBack(session.value.id)) {
    ElMessage.success("已把最后回复带回原提示词框");
  }
}

const showNew = ref(false);
const showHistory = ref(false);

function onNew() {
  showHistory.value = false;
  showNew.value = true;
}
</script>

<template>
  <el-drawer
    v-model="visible"
    title="对话精灵"
    :size="drawerSize"
    append-to-body
    :close-on-click-modal="false"
    resizable
    resizable-min="20%"
    resizable-max="80%"
    class="mrd-himo-drawer"
  >
    <div class="mrd-himo-body">
      <HimoSessionTabs @new="onNew" @history="showHistory = !showHistory" />
      <div class="mrd-himo-stage">
        <!-- 带回按钮（提示词增强会话，未使用时展示） -->
        <button
          v-if="session?.bringBack && !session?.bringBackUsed"
          type="button"
          class="mrd-himo-bringback"
          @click="bringBack"
        >
          <el-icon :size="13"><Back /></el-icon>
          带回结果
        </button>
        <HimoMessageList :session="session" />
        <HimoHistoryPanel v-model="showHistory" />
      </div>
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
  border-radius: 12px;
  overflow: hidden;
  background: #10131b;
}
.mrd-himo-bringback {
  position: absolute;
  top: 10px;
  right: 14px;
  z-index: 10;
  display: flex;
  align-items: center;
  gap: 5px;
  padding: 5px 12px;
  border: none;
  border-radius: 10px;
  background: linear-gradient(135deg, #6c5ce7, #4d6bfe);
  color: #fff;
  font-size: 12px;
  cursor: pointer;
  box-shadow: 0 4px 14px rgba(108, 92, 231, 0.45);
  animation: mrd-himo-in 0.22s ease;
}
.mrd-himo-bringback:hover { box-shadow: 0 4px 18px rgba(108, 92, 231, 0.7); }
@keyframes mrd-himo-in {
  from { opacity: 0; transform: translateY(-4px); }
  to { opacity: 1; transform: none; }
}
</style>

<style>
/* el-drawer 内部：宽度拖拽把手 + 深色化 */
.mrd-himo-drawer .el-drawer__header { margin-bottom: 0; padding: 14px 18px 8px; color: #e8eaf0; }
.mrd-himo-drawer .el-drawer__body { padding: 0; background: #12151d; position: relative; }
.mrd-himo-drawer .el-drawer__body:hover::before { background: rgba(108, 92, 231, 0.25); }
.mrd-himo-pop { background: #171b26 !important; border: 1px solid #2a3042 !important; }
</style>
