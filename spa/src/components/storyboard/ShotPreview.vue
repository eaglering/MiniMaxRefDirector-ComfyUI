<script setup>
// 右侧 Tab2 分镜预览：
// - 引用主体预览卡片；点击弹窗编辑（替换图片、编辑描述等，与主体管理一致）
// - 按引用逐个「自定义」：开启后该主体在本分镜拥有独立副本（深拷贝进
//   seg.subjectsOverride，与其子主体一起），后端生成时按名字替换全局主体；
//   关闭即删除副本，恢复跟随全局
import { computed, reactive } from "vue";
import { ElMessage } from "element-plus";
import { useWorkspace } from "../../stores/workspace.js";
import { SUBJECT_TYPE_LABELS, mergeSegmentSubjects, isChildSubject, refDefaultRelationship } from "../../constants/subject.js";
import { viewUrl } from "../../api/client.js";
import SubjectCard from "../subjects/SubjectCard.vue";

const props = defineProps({
  segment: { type: Object, required: true },
  segments: { type: Array, default: () => [] },
});
const ws = useWorkspace();

const dialog = reactive({ visible: false, uid: "" });

const globalSubjects = computed(() => ws.subjects.subjects);

// 段级覆盖数组（仅含被自定义的主体及其子主体副本）
const overrideList = computed(() =>
  Array.isArray(props.segment.subjectsOverride) ? props.segment.subjectsOverride : []
);

// 本分镜生效主体集合：全局为底，override 按名字替换；override 新名主体追加
const effectiveSubjects = computed(() =>
  mergeSegmentSubjects(globalSubjects.value, overrideList.value)
);

// 引用标签（容忍标签内首尾空格与全角分隔冒号，与 PromptEditor TOKEN_RE 同款）
const NAME_TAGS_RE = /<@\s*([^>\n]+?)\s*>|<#\s*([^:：>\n]+?)\s*(?::[^>]*)?>/g;

// 本分镜引用的主体名集合（与后端 build_h3_subject_bindings 严格一致）：
// 1) 仅 H3 四段（summary/detailed_description/overall_soundscape/non_diegetic_music）
//    中的 <@名字> / <#名字:对白>——运行时只解析 prompt_json，不含 seg.prompt 原文；
// 2) 递归展开被引用主体 description 内的引用（与后端「递归处理描述中的提及」
//    语义一致，带深度与已见集合防环）；
// 3) additionSubject 中的额外主体。
const mentionedNames = computed(() => {
  const seg = props.segment;
  const roots = [
    seg.h3PromptJson?.summary || "",
    seg.h3PromptJson?.detailed_description || "",
    seg.h3PromptJson?.overall_soundscape || "",
    seg.h3PromptJson?.non_diegetic_music || "",
  ];
  const names = new Set();
  const byName = new Map(
    effectiveSubjects.value.map((s) => [String(s.name || "").trim(), s])
  );
  const pending = [];
  for (const text of roots) {
    for (const m of text.matchAll(NAME_TAGS_RE)) {
      const n = (m[1] || m[2] || "").trim();
      if (n && !names.has(n)) {
        names.add(n);
        pending.push(n);
      }
    }
  }
  let depth = 0;
  while (pending.length && depth < 4) {
    const batch = pending.splice(0, pending.length);
    for (const n of batch) {
      const s = byName.get(n);
      if (!s) continue;
      for (const m of (s.description || "").matchAll(NAME_TAGS_RE)) {
        const n2 = (m[1] || m[2] || "").trim();
        if (n2 && !names.has(n2)) {
          names.add(n2);
          pending.push(n2);
        }
      }
    }
    depth++;
  }
  for (const n of seg.additionSubject || []) names.add(String(n).trim());
  return names;
});

// 只展示"被引用"的主体：提示词 / H3 / 主体描述（递归）中以 <@名字> / <#名字>
// 出现，或已在 additionSubject 里；已开启本分镜自定义的副本始终显示（便于编辑）。
// 子主体（Picture/Video/Audio 等）被引用时同样展示，可单独开启自定义。
// 对白说话者集合（与 lib/prompt.py 一致）：audioRef 仅在主体作为对白说话者
// （<#名字:对白>）出现时才绑定 audios，纯 <@名字> 引用不绑音频。
const dialogueSpeakers = computed(() => {
  const pj = props.segment.h3PromptJson || {};
  const roots = [
    pj.summary || "",
    pj.detailed_description || "",
    pj.overall_soundscape || "",
    pj.non_diegetic_music || "",
  ];
  const names = new Set();
  const re = /<#\s*([^>:：>\n]+?)\s*:/g;
  for (const text of roots) {
    for (const m of text.matchAll(re)) names.add(m[1].trim());
  }
  return names;
});

// suppress_audio 近似（与 lib/audio.py fill_audio_gaps + prompt.py suppress_audio
// 语义一致）：音轨启用且本段帧范围内存在至少一个音频片段时，audioRef 不绑
// audios（音频经 master_audio / clip_audio 直传），参考音频卡随之隐藏。
function segHasAudioTrack() {
  if (!ws.timeline.audioTrackEnabled) return false;
  const s0 = props.segment.startFrames || 0;
  const s1 = s0 + (props.segment.durationFrames || 0);
  return (ws.timeline.audioSegments || []).some((a) => {
    const st = a.start;
    if (st === undefined || st === null) return false;
    return st < s1 && st + (a.length || 0) > s0;
  });
}

// 展示集合：被引用 / 已自定义的主体；追加参考音频卡（Audio 子主体）——仅限
// 「对白说话者」名下、audioFile 非空且未被 suppress_audio 屏蔽的 Audio 子主体
// （audioRef 有值 ≠ 被绑定，需有对白），样式与引用卡一致；override 副本优先。
const visibleSubjects = computed(() => {
  const tops = effectiveSubjects.value.filter((s) => isReferenced(s) || isCustom(s));
  const speakerUids = new Set(
    tops
      .filter((s) => s.type === "Subject" && dialogueSpeakers.value.has((s.name || "").trim()))
      .map((s) => s.uid)
  );
  const suppress = segHasAudioTrack();
  return effectiveSubjects.value.filter(
    (s) =>
      tops.includes(s) ||
      (s.type === "Audio" &&
        s.ownerUid &&
        speakerUids.has(s.ownerUid) &&
        s.audioFile &&
        !suppress)
  );
});
// 参考音频卡片 uid 集合：与引用卡片同样式高亮（隐式引用）
const audioChildUids = computed(
  () => new Set(visibleSubjects.value.filter((s) => s.type === "Audio" && s.ownerUid).map((s) => s.uid))
);

function dirty() {
  ws.markDirty();
}

// 某主体是否已开启本分镜自定义
function isCustom(s) {
  return overrideList.value.some((o) => o.uid === s.uid);
}

// 开启自定义：深拷贝该主体 + 其子主体进 override
function enableCustom(s, notify = true) {
  if (!Array.isArray(props.segment.subjectsOverride)) props.segment.subjectsOverride = [];
  const ov = props.segment.subjectsOverride;
  if (ov.some((o) => o.uid === s.uid)) return;
  // 副本归一化：顶层主体空关系回落默认（与 workspace 保存归一化同语义），
  // 避免段级替换后端 build_h3_subject_bindings 时 definitions 缺失
  const copy = JSON.parse(JSON.stringify(s));
  if (!isChildSubject(copy) && !(copy.relationship || "").trim()) {
    copy.relationship = refDefaultRelationship(copy.type);
  }
  ov.push(copy);
  for (const c of globalSubjects.value) {
    if (c.ownerUid === s.uid) ov.push(JSON.parse(JSON.stringify(c)));
  }
  if (notify) ElMessage.info(`已为「${s.name || "未命名"}」创建本分镜独立副本`);
  dirty();
}

// 关闭自定义：移除该主体及其子主体副本
function disableCustom(s) {
  const ov = props.segment.subjectsOverride;
  if (!Array.isArray(ov)) return;
  const rm = new Set([s.uid]);
  for (const o of ov) if (o.ownerUid === s.uid) rm.add(o.uid);
  const next = ov.filter((o) => !rm.has(o.uid));
  if (next.length) props.segment.subjectsOverride = next;
  else delete props.segment.subjectsOverride;
  dirty();
}

function onToggleCustom(s, v) {
  if (v) enableCustom(s);
  else disableCustom(s);
}

// 点击卡片：未自定义时自动创建副本再编辑（避免误改全局）
function openEditor(s) {
  if (!isCustom(s)) enableCustom(s, true);
  dialog.uid = s.uid;
  dialog.visible = true;
}

const editingSubject = computed(() => effectiveSubjects.value.find((s) => s.uid === dialog.uid));

function thumb(s) {
  if (s.imageFile) return viewUrl(s.imageFile);
  if (s.videoFile) return viewUrl(s.videoFile);
  return "";
}

function isReferenced(s) {
  return mentionedNames.value.has((s.name || "").trim());
}

// 媒体预览弹窗：Picture / Video / Audio 卡片点击缩略图弹出对应播放器
const previewDialog = reactive({ visible: false, subject: null });
function openMediaPreview(s) {
  if (!(s.imageFile || s.videoFile || s.audioFile)) return;
  previewDialog.subject = s;
  previewDialog.visible = true;
}

// 弹窗内删除子主体（参考音频等）：editingSubject 为本分镜副本 → 从
// seg.subjectsOverride 移除子主体副本（SubjectCard 已清副本 audioRef）。
// 未自定义的全局主体不会走到这里（openEditor 先自动副本化）
function onChildRemoved(child) {
  const ov = props.segment.subjectsOverride;
  if (Array.isArray(ov)) {
    const next = ov.filter((o) => o.uid !== child.uid);
    if (next.length) props.segment.subjectsOverride = next;
    else delete props.segment.subjectsOverride;
  }
  dirty();
}
</script>

<template>
  <div class="mrd-preview">
    <div class="mrd-preview-hint mrd-card">
      默认继承全局主体；对某个引用开启「自定义」后，该主体仅在本分镜使用独立副本（含其引用资源），适合「小孩子成长过程」等同一主体跨分镜变化——每个阶段分镜单独开启并编辑即可。
    </div>

    <!-- 参考音频（引用主体的 Audio 子主体）以引用样式卡展示于下方卡片中 -->

    <!-- 主体卡片 -->
    <el-scrollbar class="mrd-preview-scroll">
      <div class="mrd-preview-grid">
        <div
          v-for="s in visibleSubjects"
          :key="s.uid"
          class="mrd-preview-card"
          :class="{ referenced: isReferenced(s), custom: isCustom(s) }"
        >
          <div
            class="mrd-preview-thumb"
            :title="s.imageFile || s.videoFile || s.audioFile ? '点击预览' : ''"
            @click.stop="openMediaPreview(s)"
          >
            <video v-if="s.type === 'Video' && s.videoFile" :src="viewUrl(s.videoFile)" muted preload="metadata" />
            <img v-else-if="thumb(s)" :src="thumb(s)" alt="" />
            <span v-else class="mrd-preview-glyph" :data-type="s.type">{{ SUBJECT_TYPE_LABELS[s.type]?.[0] || "?" }}</span>
            <span v-if="isReferenced(s) || audioChildUids.has(s.uid)" class="mrd-preview-ref">引用</span>
            <span v-if="isCustom(s)" class="mrd-preview-custom">自定义</span>
          </div>
          <div class="mrd-preview-name">{{ s.name || "(未命名)" }}</div>
          <div class="mrd-preview-desc">{{ (s.description || "").slice(0, 40) }}</div>
          <div class="mrd-preview-foot">
            <el-switch
              size="small"
              :model-value="isCustom(s)"
              @change="v => onToggleCustom(s, v)"
            />
            <span class="mrd-preview-edit" @click="openEditor(s)">
              <el-icon><component :is="'EditPen'" /></el-icon> 编辑
            </span>
          </div>
        </div>
      </div>
      <el-empty
        v-if="!visibleSubjects.length"
        description="本分镜暂无引用主体：在提示词或主体描述中用 <@名字> 引用后在此显示"
        :image-size="70"
      />
    </el-scrollbar>

    <!-- 编辑弹窗 -->
    <el-dialog
      v-model="dialog.visible"
      :title="editingSubject ? `编辑主体：${editingSubject.name || '(未命名)'}${isCustom(editingSubject) ? '（本分镜副本）' : ''}` : '编辑主体'"
      width="720px"
      append-to-body
      destroy-on-close
    >
      <SubjectCard
        v-if="editingSubject"
        :subject="editingSubject"
        :subjects="effectiveSubjects"
        :can-remove="false"
        compact
        lock-no-relationship
        @change="dirty"
        @child-removed="onChildRemoved"
      />
      <template #footer>
        <el-button type="primary" @click="dialog.visible = false">完成</el-button>
      </template>
    </el-dialog>
    <!-- 媒体预览弹窗：点击卡片缩略图弹出（图片 / 视频 / 音频播放器） -->
    <el-dialog
      v-model="previewDialog.visible"
      :title="previewDialog.subject ? `${previewDialog.subject.name || '(未命名)'} 预览` : '预览'"
      width="640px"
      append-to-body
      destroy-on-close
    >
      <template v-if="previewDialog.subject">
        <img
          v-if="previewDialog.subject.type === 'Picture' && previewDialog.subject.imageFile"
          :src="viewUrl(previewDialog.subject.imageFile)"
          class="mrd-media-preview"
          alt=""
        />
        <video
          v-else-if="previewDialog.subject.type === 'Video' && previewDialog.subject.videoFile"
          :src="viewUrl(previewDialog.subject.videoFile)"
          class="mrd-media-preview"
          controls
        />
        <audio
          v-else-if="previewDialog.subject.type === 'Audio' && previewDialog.subject.audioFile"
          :src="viewUrl(previewDialog.subject.audioFile)"
          controls
          class="mrd-media-audio"
        />
        <span v-else class="mrd-media-empty">该主体没有可预览的媒体文件</span>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.mrd-preview { display: flex; flex-direction: column; gap: 10px; height: 100%; min-height: 0; }
/* 缩略图点击预览 */
.mrd-preview-thumb { cursor: zoom-in; }
.mrd-preview-thumb video { width: 100%; height: 100%; object-fit: cover; }
/* 媒体预览弹窗 */
.mrd-media-preview { width: 100%; max-height: 70vh; object-fit: contain; display: block; border-radius: 8px; }
.mrd-media-audio { width: 100%; }
.mrd-media-empty { color: #6b7488; font-size: 12px; }
.mrd-preview-hint {
  padding: 10px 12px; flex: none;
  font-size: 11.5px; color: #6b7488; line-height: 1.6;
}
.mrd-preview-scroll { flex: 1; min-height: 0; }
.mrd-preview-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(130px, 1fr)); gap: 10px; }
.mrd-preview-card {
  background: #151821;
  border: 1px solid #222736;
  border-radius: 10px;
  padding: 8px;
  cursor: pointer;
  transition: border-color 0.16s ease, transform 0.16s ease, box-shadow 0.16s ease;
  display: flex; flex-direction: column; gap: 5px;
}
.mrd-preview-card:hover {
  border-color: #6c5ce7;
  transform: translateY(-2px);
  box-shadow: 0 8px 20px rgba(0, 0, 0, 0.35);
}
.mrd-preview-card.referenced { border-color: #2c5a3f; }
.mrd-preview-card.custom { border-color: #6c5ce7; }
.mrd-preview-thumb {
  position: relative;
  width: 100%; aspect-ratio: 4/3;
  border-radius: 8px; overflow: hidden;
  background: #1c202b;
  display: flex; align-items: center; justify-content: center;
}
.mrd-preview-thumb img { width: 100%; height: 100%; object-fit: cover; }
.mrd-preview-glyph { font-size: 20px; font-weight: 700; color: #3d4459; }
.mrd-preview-ref {
  position: absolute; top: 4px; left: 4px;
  font-size: 10px; padding: 1px 6px;
  background: rgba(34, 197, 94, 0.85);
  color: #fff; border-radius: 4px;
}
.mrd-preview-custom {
  position: absolute; top: 4px; right: 4px;
  font-size: 10px; padding: 1px 6px;
  background: rgba(108, 92, 231, 0.9);
  color: #fff; border-radius: 4px;
}
.mrd-preview-name { font-size: 12.5px; font-weight: 600; color: #edeff5; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mrd-preview-desc { font-size: 10.5px; color: #6b7488; line-height: 1.4; min-height: 28px; overflow: hidden; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; text-overflow: ellipsis; word-break: break-all; }
.mrd-preview-foot {
  display: flex; align-items: center; justify-content: space-between;
  font-size: 11px; color: #a78bfa;
}
.mrd-preview-edit { display: flex; align-items: center; gap: 3px; }
</style>
