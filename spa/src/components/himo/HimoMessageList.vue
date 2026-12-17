<script setup>
// 消息区：用户右对齐紫色气泡 / 助手左对齐深灰气泡 / system 提示居中灰字
// - 回复完整展示：不折叠、不截断全文
// - 虚拟滚动（@tanstack/vue-virtual）承载长上下文，动态测量每行高度
// - 上滑后新回复不强制拉回底部，右下角出现「去底部」；用户发送新消息立即回到底部
// - 助手回复超过 3 条时，左侧显示半透明 dot 锚点（轮播页指示器样式），点击定位
import { computed, nextTick, onMounted, ref, watch } from "vue";
import { ElMessage } from "element-plus";
import { Bottom, Connection, CopyDocument } from "@element-plus/icons-vue";
import { useVirtualizer } from "@tanstack/vue-virtual";
import { useHimo } from "../../stores/himo.js";

const props = defineProps({
  session: { type: Object, default: null },
});

const himo = useHimo();
const boxRef = ref(null);

const messages = computed(() => Array.isArray(props.session?.messages) ? props.session.messages : []);
const rows = computed(() => {
  const list = messages.value.map((m) => ({ kind: "msg", m }));
  if (props.session?.busy) list.push({ kind: "busy" });
  return list;
});

// ---- 虚拟滚动：动态测量每行，避免长上下文一次性渲染全部 DOM ----
// 注意：useVirtualizer 内部用 unref(options) 取值，若把 count 单独写成 computed，
// 它不会被解包（得到 ComputedRef → NaN → 0 行）。必须把整个 options 做成 computed。
const virtualizer = useVirtualizer(computed(() => ({
  count: rows.value.length,
  getScrollElement: () => boxRef.value,
  estimateSize: () => 84,
  overscan: 8,
  getItemKey: (index) => {
    const r = rows.value[index];
    return r?.kind === "msg" ? r.m.id : `busy-${index}`;
  },
})));
const virtualRows = computed(() => virtualizer.value.getVirtualItems());
const totalSize = computed(() => virtualizer.value.getTotalSize());
function measureRow(el) { if (el) virtualizer.value.measureElement(el); }

// ---- 回复内容：始终展示完整全文，不做行数折叠/截断 ----
function fullOf(m) { return String(m?.fullText || m?.text || ""); }
function isJsonish(text) { return /^\s*[{[]/.test(String(text || "")); }

// ---- 滚动位置控制 ----
const isAtBottom = ref(true);
const showGoBottom = computed(() => !isAtBottom.value && rows.value.length > 0);

function updateActiveAnchor() {
  const el = boxRef.value;
  if (!el || !anchors.value.length) return;
  const probe = el.scrollTop + el.clientHeight * 0.4;
  const measurements = virtualizer.value.getMeasurements();
  let rowIndex = 0;
  for (let i = 0; i < measurements.length; i += 1) {
    if (measurements[i].start <= probe) rowIndex = i;
    else break;
  }
  let active = 0;
  anchors.value.forEach((a, i) => { if (a.index <= rowIndex) active = i; });
  activeAnchor.value = active;
}

function onScroll() {
  const el = boxRef.value;
  if (!el) return;
  const distance = el.scrollHeight - el.scrollTop - el.clientHeight;
  isAtBottom.value = distance <= 80;
  updateActiveAnchor();
}

async function scrollToBottom() {
  const count = rows.value.length;
  if (!count) return;
  await nextTick();
  virtualizer.value.scrollToIndex(count - 1, { align: "end" });
  isAtBottom.value = true;
  updateActiveAnchor();
}

// 助手回复锚点（超过 3 条回复才显示左侧 dot 导航）
const anchors = computed(() => {
  const out = [];
  messages.value.forEach((m, index) => {
    if (m.role === "assistant") out.push({ index, n: out.length + 1 });
  });
  return out;
});
const showAnchors = computed(() => anchors.value.length > 3);
const activeAnchor = ref(0);
function jumpTo(index) {
  virtualizer.value.scrollToIndex(index, { align: "start" });
  nextTick(updateActiveAnchor);
}

// 切换会话：重置展开态并立即到底
watch(
  () => props.session?.id,
  async () => {
    activeAnchor.value = 0;
    await scrollToBottom();
  }
);

// 新消息：用户发送 → 立即到底；助手/系统回复 → 仅在用户已处于底部时跟随
watch(
  () => messages.value.length,
  async (len, oldLen) => {
    if (!len) return;
    const added = messages.value.slice(Math.max(0, oldLen ?? 0));
    const userSent = added.some((m) => m.role === "user");
    const firstBatch = !oldLen;
    await nextTick();
    if (userSent || firstBatch || isAtBottom.value) await scrollToBottom();
    else updateActiveAnchor();
  },
  { flush: "post" }
);

onMounted(async () => { await nextTick(); await scrollToBottom(); });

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
  <div class="mrd-himo-msgwrap">
    <div ref="boxRef" class="mrd-himo-msgs" @scroll.passive="onScroll">
      <template v-if="session">
        <div
          class="mrd-himo-virtual"
          :style="{ height: `${totalSize}px`, position: 'relative', width: '100%' }"
        >
          <div
            v-for="v in virtualRows"
            :key="v.key"
            :ref="measureRow"
            :data-index="v.index"
            class="mrd-himo-vrow"
            :style="{ position: 'absolute', top: 0, left: 0, width: '100%', transform: `translateY(${v.start}px)` }"
          >
            <template v-if="rows[v.index]?.kind === 'busy'">
              <div class="mrd-himo-row">
                <div class="mrd-himo-bubble bubble-assistant mrd-himo-waiting">思考中…</div>
              </div>
            </template>
            <template v-else>
              <!-- 待发送任务（initialTask）由 composer 预填进输入框，用户点发送才发给 LLM，不在此展示 -->
              <div class="mrd-himo-row" :class="`row-${rows[v.index].m.role}`">
                <div v-if="rows[v.index].m.role === 'system'" class="mrd-himo-sys">{{ rows[v.index].m.text }}</div>
                <div v-else class="mrd-himo-bubble" :class="`bubble-${rows[v.index].m.role}`">
                  <pre v-if="isJsonish(fullOf(rows[v.index].m))" class="mrd-himo-pre">{{ fullOf(rows[v.index].m) }}</pre>
                  <span v-else class="mrd-himo-text">{{ fullOf(rows[v.index].m) }}</span>
                </div>
                <div v-if="rows[v.index].m.role !== 'system'" class="mrd-himo-time">
                  <span>{{ rows[v.index].m.time }}</span>
                  <el-button
                    class="mrd-himo-bringback-icon"
                    link
                    title="复制"
                    @click.stop="copyText(fullOf(rows[v.index].m))"
                  >
                    <el-icon :size="14"><CopyDocument /></el-icon>
                  </el-button>
                  <el-button
                    v-if="rows[v.index].m.role === 'assistant' && session?.bringBack"
                    class="mrd-himo-bringback-icon"
                    link
                    title="把这条回复带回原提示词框"
                    @click.stop="bringBackMessage(rows[v.index].m)"
                  >
                    <el-icon :size="14"><Connection /></el-icon>
                  </el-button>
                </div>
              </div>
            </template>
          </div>
        </div>
        <div v-if="!messages.length && !session.busy" class="mrd-himo-empty">输入消息开始对话</div>
      </template>
      <div v-else class="mrd-himo-empty">暂无会话：点右上「+」新增，或从「历史会话」还原</div>
    </div>

    <!-- 左侧 dot 锚点导航：助手回复 > 3 条时出现，轮播指示器样式，点击定位到对应回复 -->
    <div v-if="showAnchors" class="mrd-himo-anchors">
      <button
        v-for="(a, i) in anchors"
        :key="a.index"
        type="button"
        class="mrd-himo-dot"
        :class="{ active: i === activeAnchor }"
        :title="`定位到第 ${a.n} 条回复`"
        :aria-label="`定位到第 ${a.n} 条回复`"
        @click="jumpTo(a.index)"
      ></button>
    </div>

    <!-- 右下角「去底部」：上滑后新回复不强制跟随，露出此按钮 -->
    <el-button
      v-if="showGoBottom"
      class="mrd-himo-gobottom"
      circle
      title="去底部"
      @click="scrollToBottom"
    >
      <el-icon :size="16"><Bottom /></el-icon>
    </el-button>
  </div>
</template>

<style scoped>
.mrd-himo-msgwrap { flex: 1; min-height: 0; position: relative; display: flex; flex-direction: column; }
.mrd-himo-msgs {
  flex: 1;
  min-height: 0;
  overflow-y: auto;
  display: block;
  padding: 12px 14px;
  background: #10131b;
}
.mrd-himo-vrow { padding-bottom: 10px; }
/* 虚拟滚动会回收复用行，禁用入场动画避免滚动时闪烁 */
.mrd-himo-row { display: flex; flex-direction: column; gap: 2px; }
.row-user { align-items: flex-end; }
.row-assistant { align-items: flex-start; }
.mrd-himo-bubble {
  font-size: 12px;
  line-height: 1.65;
  white-space: pre-wrap;
  word-break: break-word;
  max-width: 100%;
}
.bubble-user {
  background: linear-gradient(135deg, rgba(108, 92, 231, 0.85), rgba(77, 107, 254, 0.75));
  color: #fff;
  border-radius: 4px;
  padding: 6px 10px;
}
.bubble-assistant { color: #a9b1c3; }
.mrd-himo-text { white-space: pre-wrap; word-break: break-word; }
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
.mrd-himo-time {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  color: #4b5366;
}
.mrd-himo-bringback-icon { padding: 0; height: auto; margin-left: 2px; color: #4b5366; }
.mrd-himo-bringback-icon:hover { color: #a9b1c3; }
.mrd-himo-waiting { color: #6b7488; animation: mrd-himo-pulse 1.2s infinite; }
@keyframes mrd-himo-pulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.4; } }
.mrd-himo-empty {
  min-height: 160px;
  display: flex; align-items: center; justify-content: center;
  color: #4b5366; font-size: 12px;
}
/* 左侧 dot 锚点导航：轮播页指示器样式 */
.mrd-himo-anchors {
  position: absolute; left: 8px; top: 50%;
  transform: translateY(-50%);
  display: flex; flex-direction: column; align-items: flex-start; gap: 6px;
  z-index: 2;
}
.mrd-himo-dot {
  width: 8px; height: 6px; padding: 0; margin: 0;
  border: none;
  background: rgba(169, 177, 195, 0.12);
  cursor: pointer;
  transition: background 0.15s, transform 0.15s, width 0.25s;
}
.mrd-himo-dot:hover { width: 22px; }
.mrd-himo-dot:hover { background: rgba(169, 177, 195, 0.5); }
.mrd-himo-dot.active { background: rgba(160, 146, 255, 0.95); transform: scale(1.35); }
/* 去底部 */
.mrd-himo-gobottom {
  position: absolute; right: 14px; bottom: 12px;
  z-index: 3;
  background: #2a3042; color: #c7cddb; border-color: #3a4258;
  box-shadow: 0 2px 10px rgba(0, 0, 0, 0.4);
}
.mrd-himo-gobottom:hover { background: #343c52; color: #fff; }
</style>
