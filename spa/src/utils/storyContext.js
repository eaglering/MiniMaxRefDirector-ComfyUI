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
  planChunkChars: 12000,      // 规划阶段每次喂给智能体的故事片段上限
  maxContextChars: 8000,      // 规划批次 source_text 的字符预算上限
  sessionCharBudget: 60000,   // 单个智能体会话累计字符阈值（双保险强制换会话）
};

function cleanText(value) {
  return String(value || "").replace(/\r\n/g, "\n").trim();
}

// 原文非空行原样编号；插件不识别/剔除任何“元数据行”，故事形态由用户和规划技能自行判断
export function storyParagraphs(value) {
  return cleanText(value)
    .split(/\n+/)
    .map((s) => s.trim())
    .filter(Boolean);
}

/** 非空行原文及其在 cleanText 片段内的字符范围（0 基，end 含） */
export function storyParagraphSpans(value) {
  const text = cleanText(value);
  const spans = [];
  let cursor = 0;
  for (const line of text.split("\n")) {
    const start = cursor;
    const end = start + line.length - 1;
    cursor += line.length + 1;
    const content = line.trim();
    if (!content) continue;
    spans.push({ index: spans.length, start, end: Math.max(start, end), text: content });
  }
  return spans;
}

/** 规划回指取原文：char 模式按字符偏移截取；旧 line 模式按 source_ref 行回退 */
export function sourceTextForRange(chunkText, ref) {
  const text = cleanText(chunkText);
  const start = intOrNull(ref?.source_start);
  const end = intOrNull(ref?.source_end);
  if (ref?.source_mode === "char" && start != null && end != null
      && start >= 0 && end >= start && end < text.length) {
    return text.slice(start, end + 1);
  }
  const span = storyParagraphSpans(text).find((s) => s.index === Number(ref?.source_ref));
  return span?.text || "";
}

function clip(value, max) {
  const text = cleanText(value);
  if (!max || text.length <= max) return text;
  return `${text.slice(0, Math.max(0, max - 1))}…`;
}

function unique(values) {
  return [...new Set(values.map((x) => String(x || "").trim()).filter(Boolean))];
}

function intOrNull(value) {
  if (value == null || value === "") return null;
  const n = Number(value);
  return Number.isInteger(n) ? n : null;
}

/** 引导强度：生成链路缺省/0/非法值统一回填 22；用户手动设 0 不受此函数影响 */
export function normalizeGuideStrength(value, fallback = 22) {
  const n = Number(value);
  return Number.isFinite(n) && n > 0 ? n : fallback;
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
    "原文已有的台词、字幕、音效和环境音必须逐字保留。短剧是对话驱动的媒介：大纲里以叙述方式写出的言语行为（警告/提出/交易/坦白/告知/质问/争执/答应/拒绝/命令/求救/告别等，或'X说/告诉/警告/提出Y'的句式）必须还原成具体台词，用 <#角色名:台词> 写进镜头，禁止只写成'做出警告的手势''开口提出条件'这类纯画面叙述；有两人以上互动的镜头必须有对话，全程无对话的镜头不超过两成。台词短、口语化、带态度与潜台词，符合身份，不得改变剧情走向、不得新增角色或场景。",
    "若所选技能包含「分镜扩写」，每个 segment 的 prompt 字数必须达到 duration_seconds × 75（15 秒至少 1125 字），且必须写成有因果的动作链与节奏变化（欲望→障碍→动作→结果），而非静态描写；写不足或仍是静态罗列不得输出。",
    "地图卷轴 / 预言铭文 / 封印法阵 / 抽象符号浮现这类画面无实体角色的镜头同样要写满字数：必须把抽象符号活化成画面内的动态演示（如「地龙符号浮现」要写成龙从黑暗中抬头、锁链束缚、吐出龙息的完整过程），绝不允许停在「符号浮现 / 标记显现」一句话上。",
    "若所选技能包含「分镜扩写」，对白密度由你按每个镜头的戏自行判断（密度由戏定）：攻防/对峙场说满，危机/动作/救援场在关键节点留点睛短句或心声、其余交给画面，赶路/纯环境过渡保持克制不硬塞；15 秒只有一句略显单调时可自然加到 2–4 句并带停顿与反应。写对白时给出态度与潜台词、说话瞬间的表情变化（眼神→嘴角→呼吸）、语气与听者反应；台词风格须与本片题材匹配（玄幻短狠、言情克制、都市口语、悬疑双关等），且相邻镜头台词不得复读同一句式（如连续多镜都是同一气声呼叫）。心声融入画面描述，不得写成旁白或画外音，打斗不喊招式名。",
    "每个 segment 的 guide_strength 固定填 22；不要输出 0，也不要省略该字段。",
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

// ---- 策略3：智能分镜规划 ----

/** 规划阶段：把一个故事片段包成给智能体的规划输入文本（纯函数） */
export function buildBeatPlanPacket(state, planChunk, cursor = 0) {
  const text = cleanText(planChunk?.text || planChunk || "");
  const index = Number(planChunk?.index) || 1;
  const spans = storyParagraphSpans(text);
  const numberedSource = spans
    .map((s) => `[${s.index}] (${s.start}-${s.end}) ${s.text}`)
    .join("\n");
  const maxChars = CONTEXT_LIMITS.maxContextChars;
  const sessionBudget = CONTEXT_LIMITS.sessionCharBudget;
  const used = Number(state?.planSessionChars) || 0;
  const nearLimit = used + text.length > sessionBudget;
  // 前情摘要窗口：只取最近 3 批供本批 summary 写承接句；不灌整篇梗概，避免重复写镜
  const recent = (Array.isArray(state?.planBatches) ? state.planBatches : [])
    .slice(-3)
    .map((bt) => ({ index: Number(bt?.batch_index) || 0, summary: clip(bt?.summary, 80) }))
    .filter((x) => x.summary);
  return [
    `【故事片段 ${index}（[N] 为行号，括号内为字符起止位置，0 基且含两端）】`,
    numberedSource,
    "",
    ...(recent.length ? [
      `【前情摘要（最近 ${recent.length} 批，仅供本批摘要写承接句，不得据此新增剧情）】`,
      ...recent.map((x) => `批${x.index}：${x.summary}`),
      "",
    ] : []),
    `【规划约束】`,
    `source_mode: char（source_start / source_end 一律使用字符位置，0 基、含两端；不要用行号代替字符位置）`,
    `maxContextChars: ${maxChars}（每批 source_text 字符数硬上限，超出必须拆批）`,
    `sessionCharBudget: ${sessionBudget}（当前会话已累计 ${used} 字，本片段 ${text.length} 字${nearLimit ? "，已接近/超过预算，本片段处理后请输出 need_new_session:true" : ""}）`,
    `next_cursor 起点: ${cursor}（请从此位置继续编号，避免重复或遗漏）`,
  ].join("\n");
}

/** 把一段原文切成 count 份互斥子片段：优先按句子边界，不足则按字符均分 */
function splitParagraphForBeats(para, count) {
  if (count <= 1) return [para];
  const sentences = String(para || "")
    .split(/(?<=[。！？!?；;])\s*/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (sentences.length >= count) {
    const per = Math.ceil(sentences.length / count);
    return Array.from({ length: count }, (_, i) => sentences.slice(i * per, (i + 1) * per).join(""));
  }
  const text = String(para || "");
  const size = Math.max(1, Math.ceil(text.length / count));
  return Array.from({ length: count }, (_, i) => text.slice(i * size, (i + 1) * size).trim()).filter(Boolean);
}

/**
 * P0：按 source_ref 顺序把片段原文切成「每镜一段」的互斥片段。
 * 镜数多于段落数时拆分长段落继续向后分配，绝不回绕到第 1 段（旧实现用
 * next % paras.length，导致 4 段原文时第 5 镜重复第 1 镜、之后每 4 镜循环）。
 * 纯函数：不修改入参。
 */
export function assignBeatSources(chunkText, beatPlan) {
  const paras = String(chunkText || "")
    .split(/\n+/)
    .map((s) => s.trim())
    .filter(Boolean);
  const beats = Array.isArray(beatPlan) ? beatPlan : [];
  if (!paras.length || !beats.length) return beats.map((b) => ({ ...(b || {}), source_text: "" }));

  // 先按 source_ref 单调分配到段落索引；越界时钳到最后一段，绝不回绕
  const assigned = [];
  let next = 0;
  for (const b of beats) {
    const ref = Number(b?.source_ref);
    let idx = Number.isInteger(ref) && ref >= 0 && ref < paras.length ? ref : next;
    if (idx < next) idx = next;                                // 顺序独占：不回头占用已分配段落
    if (idx >= paras.length) idx = Math.min(next, paras.length - 1); // 钳位，不取模回绕
    assigned.push(idx);
    next = Math.min(idx + 1, paras.length);
  }

  // 同一段落被多个镜引用时，按句子/字符拆成互斥子片段，保证每镜的原文不同
  const groups = new Map();
  assigned.forEach((paraIdx, i) => {
    if (!groups.has(paraIdx)) groups.set(paraIdx, []);
    groups.get(paraIdx).push(i);
  });
  const result = beats.map((b) => ({ ...(b || {}), source_text: "" }));
  for (const [paraIdx, indices] of groups) {
    const pieces = splitParagraphForBeats(paras[paraIdx], indices.length);
    indices.forEach((idx, j) => {
      result[idx].source_text = pieces[j] || pieces[pieces.length - 1] || paras[paraIdx];
    });
  }
  return result;
}

/** 执行阶段：按规划好的某一批构造分镜设计输入（纯函数，不依赖旧的按字数分片前缀） */
export function buildStoryboardPacketFromPlan(state, batch, sourceOverride = "", opts = {}) {
  const beatCount = Math.max(1, Array.isArray(batch?.beat_indices) ? batch.beat_indices.length : 0);
  const source = cleanText(sourceOverride || batch?.source_text || "");
  // 摘要只用于理解承接与本批起点：前情取最近 3 批，不再下发整篇梗概，避免重复写镜
  const allBatches = Array.isArray(state?.planBatches) ? state.planBatches : [];
  const found = allBatches.findIndex((bt) => Number(bt?.batch_index) === Number(batch?.batch_index));
  const at = found >= 0 ? found : (Number(batch?.batch_index) || 1) - 1;
  const recent = allBatches.slice(Math.max(0, at - 3), at)
    .map((bt) => ({ index: Number(bt?.batch_index) || 0, summary: clip(bt?.summary, 60) }))
    .filter((x) => x.summary);
  const summary = clip(batch?.summary, 120);
  const prefix = [
    ...(recent.length ? [
      `【前情提要（最近 ${recent.length} 批，仅供理解承接，不得据此新增剧情）】`,
      ...recent.map((x) => `批${x.index}：${x.summary}`),
    ] : []),
    ...(summary ? [`【本批故事摘要（仅供确定本批起点，不得据此新增原文之外的剧情/角色/场景）】\n${summary}`] : []),
    ...(String(state?.sceneStyleOverview || "").trim() ? [
      "【场景与风格概述（仅作视觉基调约束，不是剧情事实/台词，禁止写入 segment.prompt 正文）】",
      clip(state.sceneStyleOverview, 800),
    ] : []),
    ...(opts.expandEnabled ? [
      "【扩写成稿继承铁律】本批输入已按「分镜扩写」技能预先扩写为普通故事正文：必须逐字继承其中的因果动作链、对白、微表情、环境反馈与细节；只按「分镜设计」补充景别/焦段/机位/运镜/环境音/首尾帧，不得压缩、概括、改写成短句或删除台词。",
      "【成稿保真】扩写稿中的台词/字幕/音效/环境音逐字保留；本阶段不再按对话强度增补或删改台词。字数与镜头写法由「分镜设计」文档决定。",
    ] : []),
    `本批需输出恰好 ${beatCount} 个镜头；下面是一整段扩写后的普通故事正文，请按故事发生顺序自行拆镜并一一对应，禁止漏镜、合并或复用上一镜的用户提示词。`,
    `下面正文即使某一句很短，也必须按「分镜设计」技能文档扩写成完整镜头（因果动作链、对白、台词逐字保留），不得一句带过或跳过；不得依据任何梗概/时间线摘要自行补剧情。`,
    `前情提要与本批摘要只用于理解承接关系与本批起点；不得读取其它批次的镜头或时间线摘要，本批原文之外的内容一律不得新增。`,
    `每个 segment 的 source_refs 用本批编号，例如 [{"chunkIndex":${Number(batch?.batch_index) || 1}}]。`,
    "每个 segment 的 guide_strength 固定填 22；不要输出 0，也不要省略该字段。只输出一个完整闭合的 JSON 对象（字段与写法严格遵循「分镜设计」技能文档）。",
  ].join("\n");
  return {
    prompt: `${prefix}\n\n${source}`,
    chunkIndex: Number(batch?.batch_index) || 1,
    label: `规划批 ${batch?.batch_index || 1}（${beatCount} 镜）`,
    beatCount,
  };
}

/** 校验规划 JSON；不合法返回 null，交由调用方重试/降级 */
export function validateBeatPlan(json) {
  if (!json || typeof json !== "object") return null;
  const beats = Array.isArray(json.beat_plan) ? json.beat_plan : [];
  const batches = Array.isArray(json.batches) ? json.batches : [];
  if (!beats.length || !batches.length) return null;
  const sourceMode = json.source_mode === "char" ? "char" : "line";
  const cleanBeats = beats
    .filter((b) => b && Number.isFinite(Number(b.index)))
    .map((b, i) => ({
      index: Number(b.index) || i + 1,
      source_ref: Number(b.source_ref) || 0,
      source_mode: sourceMode,
      source_start: intOrNull(b.source_start),
      source_end: intOrNull(b.source_end),
      event: String(b.event || "").slice(0, 60),
      suggested_duration: Math.min(15, Math.max(5, Number(b.suggested_duration) || 10)),
    }));
  if (!cleanBeats.length) return null;
  const ids = new Set(cleanBeats.map((b) => b.index));
  const cleanBatches = batches
    .filter((bt) => bt && Array.isArray(bt.beat_indices))
    .map((bt, i) => {
      const indices = bt.beat_indices.map(Number).filter((n) => ids.has(n));
      const source_start = Number(bt.source_start);
      const source_end = Number(bt.source_end);
      if (!indices.length || !Number.isInteger(source_start) || !Number.isInteger(source_end) || source_end < source_start) return null;
      return {
        batch_index: Number(bt.batch_index) || i + 1,
        beat_indices: indices,
        summary: String(bt.summary || "").slice(0, 120),
        source_mode: sourceMode,
        source_start,
        source_end,
        source_text: "",
        context_chars: 0,
      };
    })
    .filter((bt) => bt && bt.beat_indices.length);
  if (!cleanBatches.length) return null;
  return {
    source_mode: sourceMode,
    beat_plan: cleanBeats,
    batches: cleanBatches,
    need_new_session: !!json.need_new_session,
    next_cursor: Number(json.next_cursor) || 0,
  };
}

/** 用户编辑规划表后重算：beat 增删、批次调整后保持索引连续、context_chars 正确 */
export function applyPlanEdits(state, edited) {
  const beats = Array.isArray(edited?.beat_plan) ? edited.beat_plan : [];
  // P0：每个 beat 携带自己的互斥原文片段；batch 的 source_text 由组内 beat 的片段拼接，
  // 不再信任 LLM/UI 传入的整段原文，保证用户改批次/删镜后仍不重复。
  const beatPlan = beats.map((b, i) => ({
    index: i + 1,
    source_ref: Number(b.source_ref) || 0,
    source_mode: b.source_mode === "char" ? "char" : "line",
    source_start: intOrNull(b.source_start),
    source_end: intOrNull(b.source_end),
    event: String(b.event || "").slice(0, 60),
    suggested_duration: Math.min(15, Math.max(5, Number(b.suggested_duration) || 10)),
    source_text: String(b.source_text || "").trim(),
  }));
  const slices = beatPlan.map((b) => b.source_text);
  // 用户微调批次后尽量保留原摘要：按 beat_indices 集合匹配；分组变了才由事件兜底重算
  const summaryByBeats = new Map();
  (Array.isArray(state?.planBatches) ? state.planBatches : []).forEach((bt) => {
    const key = (Array.isArray(bt?.beat_indices) ? bt.beat_indices : [])
      .map(Number).sort((a, b) => a - b).join(",");
    if (key && bt?.summary) summaryByBeats.set(key, String(bt.summary));
  });
  const batches = (Array.isArray(edited?.batches) ? edited.batches : []).map((bt, i) => {
    const beat_indices = (Array.isArray(bt.beat_indices) ? bt.beat_indices : [])
      .map(Number).filter((n) => n >= 1 && n <= beatPlan.length);
    const source_text = beat_indices
      .map((n) => String(slices[n - 1] || "").trim())
      .filter(Boolean)
      .join("\n\n");
    const refs = beat_indices
      .map((n) => Number(beatPlan[n - 1]?.source_ref))
      .filter((n) => Number.isInteger(n));
    const isChar = beat_indices.some((n) => beatPlan[n - 1]?.source_mode === "char");
    const charStarts = beat_indices
      .map((n) => intOrNull(beatPlan[n - 1]?.source_start))
      .filter((n) => n != null);
    const charEnds = beat_indices
      .map((n) => intOrNull(beatPlan[n - 1]?.source_end))
      .filter((n) => n != null);
    if (!refs.length && !(charStarts.length && charEnds.length)) return null;
    const source_start = charStarts.length ? Math.min(...charStarts) : Math.min(...refs);
    const source_end = charEnds.length ? Math.max(...charEnds) : Math.max(...refs);
    const key = beat_indices.map(Number).sort((a, b) => a - b).join(",");
    const summary = String(bt.summary || summaryByBeats.get(key) || "")
      .slice(0, 120)
      || beat_indices.map((n) => beatPlan[n - 1]?.event).filter(Boolean).join("；").slice(0, 120);
    return {
      batch_index: i + 1,
      beat_indices,
      summary,
      source_mode: isChar ? "char" : "line",
      source_start,
      source_end,
      source_text,
      context_chars: source_text.length,
    };
  }).filter((bt) => bt && bt.beat_indices.length);
  state.beatPlan = beatPlan;
  state.planBatches = batches;
  state.planMeta = {
    ...(state.planMeta || {}),
    total_beats: beatPlan.length,
    total_batches: batches.length,
    version: 1,
  };
  return state.planMeta;
}

export function normalizeStoryboardShots(shots, fallbackRef = null) {
  const ref = fallbackRef ? [{ chunkIndex: Number(fallbackRef) || 1 }] : [];
  return (Array.isArray(shots) ? shots : []).map((s, i) => {
    const shot = { ...s };
    const seconds = Number(shot.duration_seconds);
    shot.duration_seconds = seconds > 0 ? seconds : 5;
    // 生成结果中的 0/空/非法值一律按默认 22 处理，避免首镜或硬切误写 0
    shot.guide_strength = normalizeGuideStrength(shot.guide_strength);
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
