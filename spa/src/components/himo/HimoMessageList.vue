<script setup>
// 消息区：用户右对齐紫色气泡 / 助手左对齐深灰气泡 / system 提示居中灰字
import { nextTick, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { Back, Connection, CopyDocument, HelpFilled, Share } from "@element-plus/icons-vue";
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

function copyText(text) {
  navigator.clipboard.writeText(text || "").then(
    () => ElMessage.success("已复制到剪贴板"),
    () => ElMessage.error("复制失败")
  );
}
function bringBackMessage(m) {
  if (!props.session || !props.session.bringBack) return;
  if (himo.bringBack(props.session.id, m.text)) {
    ElMessage.success("已带回该条回复");
  } else {
    ElMessage.info("该会话暂无带回目标");
  }
}
</script>

<template>
  <div ref="boxRef" class="mrd-himo-msgs">
    <template v-if="session">
      <!-- 待发送任务（提示词生成/增强等入口预置的 initialTask）由 composer 预填
           进输入框，用户点击「发送」才发给 LLM，不在此处展示 -->
      <div v-for="m in session.messages" :key="m.id" class="mrd-himo-row" :class="`row-${m.role}`">
        <div v-if="m.role === 'system'" class="mrd-himo-sys">{{ m.text }}</div>
        <div v-else class="mrd-himo-bubble" :class="`bubble-${m.role}`">
          <pre v-if="isJsonish(m.text)" class="mrd-himo-pre">{{ m.text }}</pre>
          <template v-else>{{ m.text }}</template>
          <details v-if="m.fullText" class="mrd-himo-fold">
            <summary>展开完整内容（{{ m.fullText.length }} 字）</summary>
            <pre class="mrd-himo-pre">{{ m.fullText }}</pre>
          </details>
        </div>
        <div v-if="m.role !== 'system'" class="mrd-himo-time">
          <span>{{ m.time }}</span>
          <el-button
            class="mrd-himo-bringback-icon"
            link
            title="复制"
            @click.stop="copyText(m.fullText || m.text)"
          >
            <el-icon :size="14"><CopyDocument /></el-icon>
          </el-button>
          <el-button
            v-if="m.role === 'assistant' && session?.bringBack"
            class="mrd-himo-bringback-icon"
            link
            title="把这条回复带回原提示词框"
            @click.stop="bringBackMessage(m)"
          >
            <el-icon :size="14"><Connection /></el-icon>
          </el-button>
        </div>
      </div>
      <div v-if="session.busy" class="mrd-himo-row">
        <div class="mrd-himo-bubble bubble-assistant mrd-himo-waiting">思考中…</div>
      </div>
      <div v-if="!session.messages.length" class="mrd-himo-empty">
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
  font-size: 12px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
}
.bubble-user {
  background: linear-gradient(135deg, rgba(108, 92, 231, 0.85), rgba(77, 107, 254, 0.75));
  color: #fff;
  border-radius: 4px;
  padding: 6px 10px;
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
.mrd-himo-fold { margin-top: 5px; font-size: 11px; }
.mrd-himo-fold > summary {
  cursor: pointer;
  color: #8b93a7;
  user-select: none;
}
.mrd-himo-fold[open] > summary { margin-bottom: 4px; }
.mrd-himo-fold .mrd-himo-pre {
  max-height: 320px;
  overflow: auto;
  padding: 6px 8px;
  border-radius: 6px;
  background: rgba(127, 127, 127, 0.08);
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
.mrd-himo-time {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  color: #4b5366;
}
.mrd-himo-bringback-icon {
  padding: 0;
  height: auto;
  margin-left: 2px;
  color: #4b5366;
}
.mrd-himo-bringback-icon:hover { color: #a9b1c3; }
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
</style>
