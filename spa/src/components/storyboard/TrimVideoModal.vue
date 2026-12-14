<script setup>
import { computed, ref, watch } from "vue";
import { viewUrl } from "../../api/client.js";
import { formatMinSec } from "../../utils/video.js";

const props = defineProps({
  modelValue: { type: Boolean, default: false },
  segment: { type: Object, default: null },
  frameRate: { type: Number, default: 24 },
});
const emit = defineEmits(["update:modelValue", "confirm"]);

const visible = computed({
  get: () => props.modelValue,
  set: (value) => emit("update:modelValue", value),
});

const fps = computed(() => props.frameRate || 24);
const totalSecs = computed(() => (props.segment?.videoDurationFrames || 0) / fps.value);
const cutSecs = computed(() => Math.max(0, (win.value[1] || 0) - (win.value[0] || 0)));
const previewRef = ref(null);
const win = ref([0, 0]);

const previewSrc = computed(() => {
  const seg = props.segment;
  if (!seg) return "";
  if (seg._blobUrl) return seg._blobUrl;
  if (seg.videoFile) return viewUrl(seg.videoFile);
  return "";
});

watch(visible, (value) => {
  if (!value || !props.segment) return;
  const start = (props.segment.trimStart || 0) / fps.value;
  const end = ((props.segment.trimStart || 0) + (props.segment.length || 0)) / fps.value;
  win.value = [Math.max(0, start), Math.min(totalSecs.value || end, end || totalSecs.value || 0)];
  setTimeout(() => seekPreview(win.value[0]), 0);
});

function seekPreview(seconds) {
  const video = previewRef.value;
  if (!video) return;
  try {
    video.currentTime = Math.max(0, Number(seconds) || 0);
  } catch {
    return;
  }
}

function onRangeChange() {
  seekPreview(win.value[0]);
}

function onConfirm() {
  if (!props.segment || cutSecs.value < 0.02) return;
  emit("confirm", { trimStartSecs: win.value[0], lengthSecs: cutSecs.value });
  visible.value = false;
}
</script>

<template>
  <el-dialog
    v-model="visible"
    :title="`裁剪视频 — ${segment?.fileName || ''}`"
    width="720px"
    append-to-body
    class="mrd-video-cut-dialog"
  >
    <div class="mrd-video-cut">
      <video
        v-if="previewSrc"
        ref="previewRef"
        class="mrd-video-cut-preview"
        :src="previewSrc"
        muted
        playsinline
        controls
      />
      <div v-else class="mrd-video-cut-empty">视频文件尚未上传完成</div>
      <div class="mrd-video-cut-range">
        <el-slider
          v-model="win"
          range
          :min="0"
          :max="Math.max(0.01, totalSecs)"
          :step="0.01"
          :show-tooltip="false"
          @change="onRangeChange"
        />
      </div>
      <div class="mrd-video-cut-times">
        <span>起点 {{ formatMinSec(win[0]) }}</span>
        <span>终点 {{ formatMinSec(win[1]) }}</span>
        <strong>裁剪 {{ formatMinSec(cutSecs) }} / {{ formatMinSec(totalSecs) }}</strong>
      </div>
    </div>
    <template #footer>
      <el-button @click="visible = false">取消</el-button>
      <el-button type="primary" :disabled="cutSecs < 0.02" @click="onConfirm">确定</el-button>
    </template>
  </el-dialog>
</template>

<style scoped>
.mrd-video-cut { display: flex; flex-direction: column; gap: 14px; }
.mrd-video-cut-preview {
  display: block;
  width: 100%;
  max-height: 340px;
  border-radius: 12px;
  background: #0b0d13;
  border: 1px solid #2a3042;
}
.mrd-video-cut-empty {
  height: 200px;
  display: grid;
  place-items: center;
  border-radius: 12px;
  border: 1px dashed #313a52;
  color: #7b8499;
  background: #12151d;
}
.mrd-video-cut-range { padding: 0 10px; }
.mrd-video-cut-times {
  display: flex;
  align-items: center;
  gap: 16px;
  font-size: 12px;
  color: #8b95aa;
}
.mrd-video-cut-times strong { margin-left: auto; color: #dce3f2; font-size: 13px; }
</style>

<style>
.el-dialog.mrd-video-cut-dialog {
  background: linear-gradient(160deg, #1e2431 0%, #141821 100%);
  border: 1px solid #2f3850;
}
</style>
