<script setup>
import { computed, onBeforeUnmount, ref } from "vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import { genId } from "../../utils/media.js";
import { uploadVideo, viewUrl } from "../../api/client.js";
import { captureVideoThumbnail, formatClipTime, isVideoFile, probeVideoFile } from "../../utils/video.js";
import TrimVideoModal from "./TrimVideoModal.vue";

const ws = useWorkspace();
const videoSegs = computed(() => ws.timeline.videoSegments);
const fps = computed(() => ws.widgets.frame_rate || 24);

const pickRef = ref(null);
const cut = ref({ visible: false, segId: "" });
const menu = ref({ visible: false, x: 0, y: 0, segId: "" });

function relayout() {
  let cursor = 0;
  for (const seg of videoSegs.value) {
    seg.start = cursor;
    cursor += seg.length;
  }
}

function pickFiles() {
  pickRef.value?.click?.();
}

async function onPickFiles(e) {
  const files = [...(e.target.files || [])];
  e.target.value = "";
  for (const file of files) {
    if (!isVideoFile(file)) {
      ElMessage.warning(`无法识别的视频文件：${file.name}`);
      continue;
    }
    try {
      const info = await probeVideoFile(file);
      const clipFrames = Math.max(1, Math.ceil((info.duration || 0) * fps.value));
      const seg = {
        id: genId(),
        type: "video",
        start: 0,
        length: clipFrames,
        trimStart: 0,
        videoDurationFrames: clipFrames,
        videoFile: "",
        fileName: file.name,
        thumbnail: "",
        fileSize: file.size,
        width: info.width || 0,
        height: info.height || 0,
        _uploading: true,
        _blobUrl: URL.createObjectURL(file),
      };
      videoSegs.value.push(seg);
      relayout();
      ws.markDirty();
      captureVideoThumbnail(file).then((thumb) => {
        seg.thumbnail = thumb;
        ws.markDirty();
      });
      try {
        const result = await uploadVideo(file, "minimaxrefdirector");
        seg.videoFile = result.subfolder ? `${result.subfolder}/${result.name}` : result.name;
      } catch (err) {
        console.error("[SPA] video upload failed", err);
        ElMessage.error(`视频上传失败：${file.name}`);
      }
      seg._uploading = false;
      ws.markDirty();
    } catch (err) {
      console.error("[SPA] video probe failed", err);
      ElMessage.error(`视频读取失败：${file.name}`);
    }
  }
}

function thumbnailSrc(seg) {
  return seg.thumbnail || (seg.videoFile ? viewUrl(seg.videoFile) : "");
}

function cutSecs(seg) {
  return (seg.length || 0) / fps.value;
}

function totalSecs(seg) {
  return (seg.videoDurationFrames || 0) / fps.value;
}

function openCutDialog(seg) {
  cut.value = { visible: true, segId: seg.id };
}

function onCutConfirm({ trimStartSecs, lengthSecs }) {
  const seg = videoSegs.value.find((item) => item.id === cut.value.segId);
  if (!seg) return;
  const total = seg.videoDurationFrames || 0;
  let trimStart = Math.round((trimStartSecs || 0) * fps.value);
  let length = Math.round((lengthSecs || 0) * fps.value);
  trimStart = Math.max(0, Math.min(trimStart, Math.max(0, total - 1)));
  length = Math.max(1, Math.min(length, total - trimStart));
  seg.trimStart = trimStart;
  seg.length = length;
  relayout();
  ws.markDirty();
  ElMessage.success(`已裁剪：${formatClipTime(length, fps.value)} / ${formatClipTime(total, fps.value)}`);
}

function openMenu(e, seg) {
  e.preventDefault();
  menu.value = { visible: true, x: e.clientX, y: e.clientY, segId: seg.id };
  setTimeout(() => document.addEventListener("pointerdown", onMenuOutside, true), 0);
}

function onMenuOutside(e) {
  if (e.target instanceof Element && e.target.closest(".mrd-vt-menu")) return;
  closeMenu();
}

function closeMenu() {
  menu.value.visible = false;
  document.removeEventListener("pointerdown", onMenuOutside, true);
}

function menuCut() {
  const seg = videoSegs.value.find((item) => item.id === menu.value.segId);
  closeMenu();
  if (seg) openCutDialog(seg);
}

async function menuRemove() {
  const seg = videoSegs.value.find((item) => item.id === menu.value.segId);
  closeMenu();
  if (seg) await removeVideo(seg);
}

async function removeVideo(seg) {
  try {
    await ElMessageBox.confirm(
      `确定删除视频「${seg.fileName || "未命名"}」？`,
      "删除视频",
      { confirmButtonText: "删除", cancelButtonText: "取消", type: "warning" }
    );
  } catch {
    return;
  }
  const index = videoSegs.value.indexOf(seg);
  if (index >= 0) videoSegs.value.splice(index, 1);
  if (seg._blobUrl) URL.revokeObjectURL(seg._blobUrl);
  relayout();
  ws.markDirty();
}

onBeforeUnmount(closeMenu);
</script>

<template>
  <div class="mrd-videotrack">
    <div class="mrd-vt-head">
      <div class="mrd-vt-title-wrap">
        <span class="mrd-vt-title">视频轨</span>
        <span class="mrd-vt-count">{{ videoSegs.length }}</span>
      </div>
      <div class="mrd-vt-ops">
        <el-switch v-model="ws.timeline.videoTrackEnabled" size="small" />
        <el-button size="small" type="primary" icon="Plus" @click="pickFiles">上传视频</el-button>
      </div>
    </div>
    <input
      ref="pickRef"
      type="file"
      accept="video/mp4,video/quicktime,video/webm,video/x-matroska,.mp4,.mov,.mkv,.webm,.avi,.m4v"
      multiple
      hidden
      @change="onPickFiles"
    />
    <el-scrollbar class="mrd-vt-scroll">
      <TransitionGroup name="mrd-vt" tag="div" class="mrd-vt-items">
        <div
          v-for="(seg, index) in videoSegs"
          :key="seg.id"
          class="mrd-vt-card"
          :class="{ disabled: !ws.timeline.videoTrackEnabled, uploading: seg._uploading }"
          @click="openCutDialog(seg)"
          @contextmenu="openMenu($event, seg)"
        >
          <div class="mrd-vt-thumb">
            <img v-if="thumbnailSrc(seg)" :src="thumbnailSrc(seg)" alt="" />
            <span class="mrd-vt-index">{{ index + 1 }}</span>
            <span v-if="seg._uploading" class="mrd-vt-badge">上传中</span>
          </div>
          <div class="mrd-vt-info">
            <div class="mrd-vt-name" :title="seg.fileName">{{ seg.fileName || "未命名视频" }}</div>
            <div class="mrd-vt-meta">
              <span>裁剪 {{ formatClipTime(seg.length, fps) }}</span>
              <span>源长 {{ formatClipTime(seg.videoDurationFrames, fps) }}</span>
            </div>
            <div class="mrd-vt-bar">
              <span
                class="mrd-vt-bar-active"
                :style="{
                  left: ((seg.trimStart || 0) / Math.max(1, seg.videoDurationFrames || 1)) * 100 + '%',
                  width: ((seg.length || 0) / Math.max(1, seg.videoDurationFrames || 1)) * 100 + '%',
                }"
              />
            </div>
          </div>
          <button type="button" class="mrd-vt-remove" title="删除" @click.stop="removeVideo(seg)">×</button>
        </div>
      </TransitionGroup>
      <el-empty v-if="!videoSegs.length" description="上传视频以支持角色替换" :image-size="72" />
    </el-scrollbar>
    <Teleport to="body">
      <div
        v-if="menu.visible"
        class="mrd-vt-menu"
        :style="{ left: menu.x + 'px', top: menu.y + 'px' }"
        @pointerdown.stop
        @contextmenu.prevent
      >
        <button type="button" @click="menuCut">裁剪</button>
        <button type="button" class="danger" @click="menuRemove">删除</button>
      </div>
    </Teleport>
    <TrimVideoModal
      v-model="cut.visible"
      :segment="videoSegs.find((item) => item.id === cut.segId)"
      :frame-rate="fps"
      @confirm="onCutConfirm"
    />
  </div>
</template>

<style scoped>
.mrd-videotrack {
  width: 100%;
  height: 100%;
  box-sizing: border-box;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-height: 0;
}
.mrd-vt-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 0 6px;
  flex: none;
}
.mrd-vt-title-wrap { display: inline-flex; align-items: center; gap: 8px; }
.mrd-vt-title { font-size: 13px; font-weight: 600; color: #d7dbe6; }
.mrd-vt-count {
  min-width: 22px;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 11px;
  text-align: center;
  color: #a9b1c3;
  background: #222736;
}
.mrd-vt-ops { display: inline-flex; align-items: center; gap: 10px; }
.mrd-vt-scroll { flex: 1; min-height: 0; }
.mrd-vt-items { padding: 0 4px 8px; }
.mrd-vt-card {
  position: relative;
  display: grid;
  grid-template-columns: 92px 1fr;
  gap: 10px;
  align-items: center;
  padding: 8px;
  margin-bottom: 8px;
  border-radius: 12px;
  border: 1px solid #252b3b;
  background: linear-gradient(145deg, #181c26 0%, #12151d 100%);
  cursor: pointer;
  overflow: hidden;
  transition: border-color 0.16s ease, transform 0.16s ease, box-shadow 0.16s ease;
}
.mrd-vt-card:hover {
  border-color: #3a85d6;
  transform: translateY(-1px);
  box-shadow: 0 10px 24px rgba(64, 158, 255, 0.12);
}
.mrd-vt-card.disabled { opacity: 0.55; }
.mrd-vt-card.uploading { border-color: #7c5cff; }
.mrd-vt-thumb {
  position: relative;
  width: 92px;
  height: 56px;
  border-radius: 9px;
  overflow: hidden;
  background: #0b0d13;
  border: 1px solid #2c3446;
}
.mrd-vt-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
.mrd-vt-index {
  position: absolute;
  left: 5px;
  top: 5px;
  min-width: 18px;
  padding: 1px 5px;
  border-radius: 6px;
  font-size: 10px;
  color: #fff;
  background: rgba(8, 12, 20, 0.7);
}
.mrd-vt-badge {
  position: absolute;
  right: 5px;
  bottom: 5px;
  padding: 1px 6px;
  border-radius: 6px;
  font-size: 10px;
  color: #fff;
  background: rgba(124, 92, 255, 0.88);
}
.mrd-vt-info { min-width: 0; }
.mrd-vt-name {
  font-size: 12px;
  font-weight: 600;
  color: #e4e8f1;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}
.mrd-vt-meta {
  display: flex;
  gap: 12px;
  margin-top: 5px;
  font-size: 11px;
  color: #8b95aa;
}
.mrd-vt-bar {
  position: relative;
  height: 4px;
  margin-top: 8px;
  border-radius: 999px;
  background: #232a3a;
  overflow: hidden;
}
.mrd-vt-bar-active {
  position: absolute;
  top: 0;
  bottom: 0;
  border-radius: 999px;
  background: linear-gradient(90deg, #409eff, #7c5cff);
}
.mrd-vt-remove {
  position: absolute;
  right: 6px;
  top: 6px;
  width: 20px;
  height: 20px;
  border: 0;
  border-radius: 6px;
  color: #8b95aa;
  background: rgba(8, 12, 20, 0.66);
  cursor: pointer;
  line-height: 18px;
}
.mrd-vt-remove:hover { color: #fff; background: #f56c6c; }
.mrd-vt-enter-active, .mrd-vt-leave-active { transition: all 0.18s ease; }
.mrd-vt-enter-from, .mrd-vt-leave-to { opacity: 0; transform: translateY(-4px); }
</style>

<style>
.mrd-vt-menu {
  position: fixed;
  z-index: 9999;
  min-width: 104px;
  padding: 5px;
  border-radius: 10px;
  border: 1px solid #2f3850;
  background: #1b202b;
  box-shadow: 0 14px 36px rgba(0, 0, 0, 0.45);
}
.mrd-vt-menu button {
  display: block;
  width: 100%;
  padding: 7px 10px;
  border: 0;
  border-radius: 7px;
  color: #d7dbe6;
  background: transparent;
  text-align: left;
  cursor: pointer;
}
.mrd-vt-menu button:hover { background: #262d3e; }
.mrd-vt-menu button.danger { color: #ff8a8a; }
</style>
