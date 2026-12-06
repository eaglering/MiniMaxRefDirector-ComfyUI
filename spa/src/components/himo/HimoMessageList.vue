<script setup>
// 消息区：用户右对齐紫色气泡 / 助手左对齐深灰气泡 / system 提示居中灰字
import { nextTick, ref, watch } from "vue";
import { useHimo } from "../../stores/himo.js";

const props = defineProps({
  session: { type: Object, default: null },
});

const himo = useHimo();
const boxRef = ref(null);

watch(
  () => [props.session?.id, props.session?.messages?.length],
  async () => {
    await nextTick();
    if (boxRef.value) boxRef.value.scrollTop = boxRef.value.scrollHeight;
  },
  { immediate: true }
);

function isJsonish(text) {
  return /^\s*[{[]/.test(String(text || ""));
}
</script>

<template>
  <div ref="boxRef" class="mrd-himo-msgs">
    <template v-if="session">
      <!-- 待发送任务（提示词生成/增强等入口预置的 initialTask）：展示在对话最上面，
           由用户点击「发送」才发给 LLM，不自动发出 -->
      <div v-if="session.initialTask?.prompt && !session.taskSent" class="mrd-himo-pending">
        <div class="mrd-himo-pending-head">
          <span class="mrd-himo-pending-title">待发送任务（点击发送后才开始生成）</span>
          <el-button
            size="small"
            type="primary"
            :disabled="session.busy"
            @click="himo.sendPendingTask(session.id)"
          >发送</el-button>
        </div>
        <pre class="mrd-himo-pending-text">{{ session.initialTask.prompt }}</pre>
      </div>
      <div v-for="m in session.messages" :key="m.id" class="mrd-himo-row" :class="`row-${m.role}`">
        <div v-if="m.role === 'system'" class="mrd-himo-sys">{{ m.text }}</div>
        <div v-else class="mrd-himo-bubble" :class="`bubble-${m.role}`">
          <pre v-if="isJsonish(m.text)" class="mrd-himo-pre">{{ m.text }}</pre>
          <template v-else>{{ m.text }}</template>
        </div>
        <div v-if="m.role !== 'system'" class="mrd-himo-time">{{ m.time }}</div>
      </div>
      <div v-if="session.busy" class="mrd-himo-row">
        <div class="mrd-himo-bubble bubble-assistant mrd-himo-waiting">思考中…</div>
      </div>
      <div v-if="!session.messages.length && !(session.initialTask?.prompt && !session.taskSent)" class="mrd-himo-empty">
        输入消息开始对话
      </div>
    </template>
    <div v-else class="mrd-himo-empty">
      暂无会话：点右上「+」新增，或从「历史会话」还原
    </div>
  </div>
</template>

<style scoped>
.mrd-himo-msgs {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  background: #10131b;
}
.mrd-himo-row { display: flex; flex-direction: column; gap: 2px; animation: mrd-himo-in 0.22s ease; }
.row-user { align-items: flex-end; }
.row-assistant { align-items: flex-start; }
@keyframes mrd-himo-in {
  from { opacity: 0; transform: translateY(6px); }
  to { opacity: 1; transform: none; }
}
.mrd-himo-bubble {
  font-size: 12.5px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}
.bubble-user {
  background: linear-gradient(135deg, rgba(108, 92, 231, 0.85), rgba(77, 107, 254, 0.75));
  color: #fff;
  border-bottom-right-radius: 4px;
}
.bubble-assistant {
  color: #a9b1c3;
}
.mrd-himo-pre {
  margin: 0;
  font-family: "Cascadia Mono", Consolas, "Courier New", monospace;
  font-size: 11.5px;
  white-space: pre-wrap;
  word-break: break-word;
}
.mrd-himo-sys {
  align-self: center;
  max-width: 90%;
  font-size: 11px;
  color: #6b7488;
  text-align: center;
  padding: 3px 10px;
  border-radius: 10px;
  background: rgba(127, 127, 127, 0.08);
}
.mrd-himo-time { font-size: 10px; color: #4b5366; }
.mrd-himo-waiting { color: #6b7488; animation: mrd-himo-pulse 1.2s infinite; }
@keyframes mrd-himo-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.4; }
}
.mrd-himo-empty {
  flex: 1;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #4b5366;
  font-size: 12px;
}
.mrd-himo-pending {
  flex: none;
  border: 1px dashed rgba(108, 92, 231, 0.55);
  border-radius: 10px;
  background: rgba(108, 92, 231, 0.08);
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 6px;
}
.mrd-himo-pending-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}
.mrd-himo-pending-title { font-size: 11px; color: #a78bfa; }
.mrd-himo-pending-text {
  margin: 0;
  max-height: 160px;
  overflow-y: auto;
  font-size: 11.5px;
  line-height: 1.6;
  color: #c3c9d6;
  white-space: pre-wrap;
  word-break: break-word;
  font-family: inherit;
}
</style>
