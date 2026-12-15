// 故事上下文构建：把完整故事保存在本地，按步骤生成最小上下文包。

export const STORY_CHUNK_SIZE = 4000;

export const CONTEXT_LIMITS = {
  synopsis: 800,
  beat: 180,
  beatCount: 32,
  dialogueCount: 100,
  subjectCount: 40,
  audioCount: 60,
  shotDigest: 120,
  shotDigestCount: 80,
  sourceExcerpt: 2600,
  h3Shot: 4000,   // 扩写后单镜 prompt 可达 900 字 + 首尾帧，避免 H3 packet 截断
  packet: 9000,
};

function cleanText(value) {
  return String(value || "").replace(/\r\n/g, "\n").trim();
}

function clip(value, max) {
  const text = cleanText(value);
  if (!max || text.length <= max) return text;
  return `${text.slice(0, Math.max(0, max - 1))}…`;
}

function unique(values) {
  return [...new Set(values.map((x) => String(x || "").trim()).filter(Boolean))];
}

export function splitStoryChunks(text, size = STORY_CHUNK_SIZE) {
  const paras = cleanText(text).split("\n");
  const chunks = [];
  let cur = "";
  const pushCur = () => {
    if (cur.trim()) chunks.push(cur.trim());
    cur = "";
  };
  for (const p of paras) {
    if (!p.trim()) continue;
    if (p.length > size) {
      pushCur();
      for (let i = 0; i < p.length; i += size) chunks.push(p.slice(i, i + size).trim());
      continue;
    }
    if (cur && cur.length + 1 + p.length > size) pushCur();
    cur = cur ? `${cur}\n${p}` : p;
  }
  pushCur();
  return chunks;
}

function extractStoryBible(storyText, chunks) {
  const text = cleanText(storyText);
  const paragraphs = text.split(/\n+/).map((x) => x.trim()).filter(Boolean);
  const synopsis = clip(paragraphs.slice(0, 4).join(" "), CONTEXT_LIMITS.synopsis);
  const beats = paragraphs
    .filter((p) => p.length >= 12)
    .slice(0, CONTEXT_LIMITS.beatCount)
    .map((p, i) => ({ index: i + 1, text: clip(p, CONTEXT_LIMITS.beat) }));

  const dialogues = [];
  const characters = [];
  const locations = [];
  const sfx = [];

  for (const p of paragraphs) {
    const speakerLine = p.match(/^([\u4e00-\u9fa5A-Za-z0-9·]{1,12})\s*(?:：|:|说|道)/);
    if (speakerLine) characters.push(speakerLine[1]);
    const sceneLine = p.match(/^(?:地点|场景)\s*(?:：|:)\s*(.+)$/);
    if (sceneLine) locations.push(clip(sceneLine[1], 80));
    if (/(?:音效|环境音|配乐|BGM|SFX)/i.test(p)) sfx.push(clip(p, 160));

    const quoteRe = /[“"「']([^”"」']{2,})[”"」']/g;
    let m = quoteRe.exec(p);
    while (m) {
      const before = p.slice(0, m.index);
      const speakerMatch = before.match(/([\u4e00-\u9fa5A-Za-z0-9·]{1,12})\s*(?:：|:|说|道)?\s*$/);
      dialogues.push({
        speaker: speakerMatch?.[1] || "",
        text: clip(m[1], 240),
      });
      m = quoteRe.exec(p);
    }
  }

  for (const c of chunks) {
    const lines = String(c.text || "").split("\n");
    for (const line of lines) {
      const m = line.match(/^([\u4e00-\u9fa5A-Za-z0-9·]{1,12})\s*(?:：|:|说|道)/);
      if (m) characters.push(m[1]);
    }
  }

  return {
    synopsis,
    beats,
    characters: unique(characters).slice(0, CONTEXT_LIMITS.subjectCount).map((name) => ({ name })),
    locations: unique(locations).slice(0, CONTEXT_LIMITS.subjectCount).map((name) => ({ name })),
    dialogues: dialogues.slice(0, CONTEXT_LIMITS.dialogueCount),
    sfx,
    continuityRules: [],
  };
}

export function prepareStoryContext(storyText, chunks = null) {
  const text = cleanText(storyText);
  const chunkTexts = Array.isArray(chunks) && chunks.length ? chunks : splitStoryChunks(text);
  const storyChunks = chunkTexts.map((chunk, i) => ({ index: i + 1, text: cleanText(chunk) }));
  const storyBible = extractStoryBible(text, storyChunks);
  return {
    storyText: text,
    storyChunks,
    storyBible,
    contextStats: {
      chars: text.length,
      chunks: storyChunks.length,
      beats: storyBible.beats.length,
      characters: storyBible.characters.length,
      dialogues: storyBible.dialogues.length,
      locations: storyBible.locations.length,
      sfx: storyBible.sfx.length,
    },
  };
}

function beatDigest(bible, limit = 20) {
  return (bible?.beats || [])
    .slice(0, limit)
    .map((b) => `${b.index}. ${b.text}`)
    .join("\n");
}

function shotDigest(shots) {
  return (shots || [])
    .slice(0, CONTEXT_LIMITS.shotDigestCount)
    .map((s, i) => {
      const refs = (s?.source_refs || s?.sourceRefs || [])
        .map((r) => Number(r?.chunkIndex ?? r?.chunk_index ?? 0))
        .filter(Boolean);
      return `${i + 1}. [${s?.duration_seconds || "?"}s] ${clip(s?.prompt || "", CONTEXT_LIMITS.shotDigest)}`
        + (refs.length ? `（片段 ${refs.join(",")}）` : "");
    })
    .join("\n");
}

export function buildStoryboardPackets(state, { windowSize = 1 } = {}) {
  const chunks = Array.isArray(state?.storyChunks) ? state.storyChunks : [];
  const bible = state?.storyBible || {};
  const size = Math.max(1, Math.min(2, Number(windowSize) || 1));
  const maxShots = Math.max(1, Number(state?.maxShotsPerBatch) || 0);
  const prefix = [
    "依据以下故事片段进行分镜设计。",
    "只输出一个 JSON 对象：{\"segments\":[...],\"global_prompt\":\"...\"}。",
    `本批最多输出 ${maxShots} 个镜头，JSON 必须完整闭合。`,
    "每个 segment 至少包含 duration_seconds、prompt、first_frame_prompt、last_frame_prompt、source_refs。",
    "source_refs 使用片段编号，例如 [{\"chunkIndex\":2}]。",
    "原文已有的台词、字幕、音效和环境音必须逐字保留；原文缺失的人物对话按所选技能文档的授权补写，不得改变剧情走向、不得新增角色或场景。",
    "若所选技能包含「分镜扩写」，每个 segment 的 prompt 字数必须达到 duration_seconds × 75（15 秒至少 1125 字），且必须写成有因果的动作链与节奏变化（欲望→障碍→动作→结果），而非静态描写；写不足或仍是静态罗列不得输出。",
    "旁白解说 / 地图卷轴 / 预言铭文 / 封印法阵 / 抽象符号浮现这类画面无实体角色的镜头同样要写满字数：必须把抽象符号活化成画面内的动态演示（如「地龙符号浮现」要写成龙从黑暗中抬头、锁链束缚、吐出龙息的完整过程），旁白解说的信息要逐条用可见画面对位演示，绝不允许停在「符号浮现 / 标记显现」一句话上。",
    "输出采用紧凑 JSON，不写解释文字，不重复技能规则。",
    `【梗概】\n${clip(bible.synopsis, 600)}`,
    `【情节点】\n${beatDigest(bible, 20)}`,
  ].join("\n");

  if (!chunks.length) {
    return [{
      prompt: `${prefix}\n\n【故事片段 1】\n${clip(state?.storyText || "", CONTEXT_LIMITS.packet)}`,
      chunkIndex: 1,
      label: "全文兜底",
    }];
  }

  const packets = [];
  for (let i = 0; i < chunks.length; i += 1) {
    const selected = chunks.slice(i, i + size);
    const source = selected
      .map((c) => `【故事片段 ${c.index}】\n${c.text}`)
      .join("\n\n");
    packets.push({
      prompt: `${prefix}\n\n${source}`,
      chunkIndex: selected[0]?.index || i + 1,
      label: selected.length > 1
        ? `片段 ${selected[0].index}-${selected[selected.length - 1].index}`
        : `片段 ${selected[0]?.index || i + 1}`,
    });
  }
  return packets;
}

export function normalizeStoryboardShots(shots, fallbackRef = null) {
  const ref = fallbackRef ? [{ chunkIndex: Number(fallbackRef) || 1 }] : [];
  return (Array.isArray(shots) ? shots : []).map((s, i) => {
    const shot = { ...s };
    const seconds = Number(shot.duration_seconds);
    shot.duration_seconds = seconds > 0 ? seconds : 5;
    if (!Array.isArray(shot.source_refs) || !shot.source_refs.length) {
      shot.source_refs = ref;
    }
    if (!Array.isArray(shot.sourceRefs) || !shot.sourceRefs.length) {
      shot.sourceRefs = shot.source_refs;
    }
    shot.id = shot.id || `shot_${String(i + 1).padStart(3, "0")}`;
    return shot;
  });
}

export function attachBibleIds(state) {
  if (Array.isArray(state?.characters)) {
    state.characters = state.characters.map((c, i) => ({
      ...c,
      id: c.id || `char_${String(i + 1).padStart(3, "0")}`,
    }));
  }
  if (Array.isArray(state?.audios)) {
    state.audios = state.audios.map((a, i) => ({
      ...a,
      id: a.id || `audio_${String(i + 1).padStart(3, "0")}`,
    }));
  }
  return state;
}

export function buildSubjectPacket(state) {
  const bible = state?.storyBible || {};
  const existing = (state?.existingSubjects || [])
    .map((s) => `- ${s.name || "(未命名)"}：${clip(s.description || "", 80)}`)
    .join("\n");
  const candidates = [
    ...(bible.characters || []).map((c) => `- ${c.name}（候选角色）`),
    ...(bible.locations || []).map((c) => `- ${c.name}（候选场景）`),
  ].join("\n");
  return [
    "依据以下故事索引和分镜结果设计主体。只输出一个 JSON 对象：{\"subjects\":[...]}。",
    "主体描述必须贴合索引与分镜，不要虚构没有依据的特征。每个主体带 id、name、type、description。",
    `【梗概】\n${clip(bible.synopsis, 700)}`,
    `【情节点】\n${beatDigest(bible, 24)}`,
    `【候选主体索引】\n${candidates || "（暂无候选）"}`,
    `【已有主体】\n${existing || "（暂无已有主体）"}`,
    `【分镜摘要】\n${shotDigest(state?.shots) || "（暂无分镜）"}`,
  ].join("\n");
}

function firstframeInput(missing) {
  return (missing || [])
    .map(({ i, s }) => `镜头 ${i + 1}：${clip(s?.prompt || "", 180)}`)
    .join("\n");
}

export function buildFirstframePacket(state, missing) {
  return [
    "为下列缺失镜头补齐首帧图提示词和尾帧图提示词。",
    "只输出一个 JSON 对象：{\"segments\":[{\"index\":1,\"first_frame_prompt\":\"...\",\"last_frame_prompt\":\"...\"}]}。",
    `【缺失镜头】\n${firstframeInput(missing)}`,
  ].join("\n");
}

export function buildAudioPacket(state) {
  const bible = state?.storyBible || {};
  const dialogues = (bible.dialogues || [])
    .slice(0, CONTEXT_LIMITS.dialogueCount)
    .map((d, i) => `${i + 1}. ${d.speaker ? `${d.speaker}：` : ""}${d.text}`)
    .join("\n");
  const sfx = (bible.sfx || []).slice(0, 40).map((x, i) => `${i + 1}. ${x}`).join("\n");
  return [
    "依据以下台词、音效索引和分镜结果设计音频条目。只输出一个 JSON 对象：{\"subjects\":[...]}。",
    "台词必须保留原句和说话人。每条音频带 id、type、speaker、text、shot_refs。",
    `【梗概】\n${clip(bible.synopsis, 600)}`,
    `【台词索引】\n${dialogues || "（暂无台词）"}`,
    `【音效索引】\n${sfx || "（暂无音效）"}`,
    `【分镜摘要】\n${shotDigest(state?.shots) || "（暂无分镜）"}`,
  ].join("\n");
}

function refsOf(shot) {
  return shot?.source_refs || shot?.sourceRefs || [];
}

export function sourceExcerpt(state, refs, max = CONTEXT_LIMITS.sourceExcerpt) {
  const chunks = Array.isArray(state?.storyChunks) ? state.storyChunks : [];
  const parts = [];
  for (const ref of refs || []) {
    const index = Number(ref?.chunkIndex ?? ref?.chunk_index ?? 0);
    const chunk = chunks.find((c) => Number(c.index) === index);
    if (!chunk) continue;
    const lines = String(chunk.text || "").split("\n");
    const start = Number(ref?.paragraphStart ?? ref?.paragraph_start ?? 1);
    const end = Number(ref?.paragraphEnd ?? ref?.paragraph_end ?? lines.length);
    const from = Math.max(1, Math.min(start, lines.length));
    const to = Math.max(from, Math.min(end, lines.length));
    parts.push(`【片段 ${index}｜段落 ${from}-${to}】\n${lines.slice(from - 1, to).join("\n")}`);
  }
  return clip(parts.join("\n\n"), max) || "（无原文引用）";
}

function nameInText(name, text) {
  const n = String(name || "").trim();
  return !!n && String(text || "").includes(n);
}

function relatedSubjects(state, shot) {
  const text = `${shot?.prompt || ""} ${shot?.first_frame_prompt || ""}`;
  const list = (state?.characters || []).filter((c) => nameInText(c.name, text));
  return (list.length ? list : (state?.characters || []).slice(0, 3))
    .slice(0, 8)
    .map((c) => `- ${c.id || ""} ${c.name || "(未命名)"}（${c.type || "subject"}）：${clip(c.description || "", 240)}`)
    .join("\n");
}

function relatedAudios(state, shotIndex, shot) {
  const text = shot?.prompt || "";
  const list = (state?.audios || []).filter((a) =>
    (a.shot_refs || a.shotRefs || []).includes(shotIndex + 1)
    || nameInText(a.speaker, text)
    || nameInText(a.text, text)
  );
  return (list.length ? list : (state?.audios || []).slice(0, 3))
    .slice(0, 8)
    .map((a) => `- ${a.id || ""} ${a.type || "audio"} ${a.speaker ? `｜${a.speaker}` : ""}：${clip(a.text || "", 200)}`)
    .join("\n");
}

function shotNeighbors(state, shotIndex) {
  const prev = state?.shots?.[shotIndex - 1];
  const next = state?.shots?.[shotIndex + 1];
  const line = (label, s) => s ? `${label}：${clip(s.prompt || "", 180)}` : "";
  return [line("上一镜", prev), line("下一镜", next)].filter(Boolean).join("\n");
}

export function buildShotH3Packet(state, shotIndex) {
  const shot = state?.shots?.[shotIndex] || {};
  const sec = Number(shot.duration_seconds) > 0 ? Number(shot.duration_seconds) : 5;
  return [
    "把当前镜头转换为 H3 提示词。只输出一个 JSON 对象，键为 summary、detailed_description、overall_soundscape、non_diegetic_music。",
    "所有角色/主体名称使用 <@名字>；台词使用 <#名字:台词>。不要复述本指令。",
    `【全局提示词】\n${clip(state?.globalPrompt || "", 1000) || "（无）"}`,
    `【当前镜头】\n${clip(JSON.stringify({
      id: shot.id || `shot_${String(shotIndex + 1).padStart(3, "0")}`,
      index: shotIndex + 1,
      duration_seconds: sec,
      prompt: shot.prompt || "",
      first_frame_prompt: shot.first_frame_prompt || "",
      last_frame_prompt: shot.last_frame_prompt || "",
    }), CONTEXT_LIMITS.h3Shot)}`,
    `【相邻镜头】\n${shotNeighbors(state, shotIndex) || "（无）"}`,
    `【相关主体】\n${relatedSubjects(state, shot) || "（无）"}`,
    `【相关音频】\n${relatedAudios(state, shotIndex, shot) || "（无）"}`,
    `【原文摘录】\n${sourceExcerpt(state, refsOf(shot))}`,
  ].join("\n");
}

export function contextCharCount(value) {
  return String(value || "").length;
}
