<script setup>
/**
 * 镜头配音工作台（P1 · Edge-TTS）。
 *
 * 设计约束（AGENTS.md §2.2 / §3）：
 *   - 只展示后端返回的**真实阶段状态**（排队中 / 合成中 / 完成 / 失败 / 已取消），
 *     不伪造百分比：配音合成没有精确进度，只用 progress_message 文本；
 *   - 试听不产生版本、不写库，并且用完即释放 Blob URL；
 *   - 声音清单来自 /voice-voices；在线查询失败时后端会标 degraded=true，
 *     这里必须如实提示「内置清单」，不能伪装成实时结果；
 *   - 生成的版本只增不改：重新生成只追加版本，选版是显式操作。
 *
 * T4 新增（配音时长同步 + 角色默认音色）：
 *   - 「配音时长 ↔ 镜头时长」卡片：配音时长、建议镜头时长、当前剧本时长与差值
 *     全部来自 ``GET /shots/{id}/voice-timing``（ffprobe 实测，不估算）；
 *   - 一键同步是**两步**：先 ``apply=false`` 预览「将会从 X 秒改成 Y 秒」，
 *     用户确认后才 ``apply=true`` 落库，绝不静默改写作者剧本；
 *   - 声音下拉默认选中后端解析出的角色默认音色，并支持「本机按角色记忆」，
 *     还能一键把当前声音写进角色档案（跨设备生效）；
 *   - 未手动改过声音时请求体传 ``voice: null``，让后端按「角色默认音色」解析
 *     并冻结进任务快照，避免界面显示一个音色、实际生成另一个音色。
 */
import { computed, getCurrentInstance, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
// T18：逐行台词/旁白视图模型与音效解析归一化的唯一口径来源（纯函数，见契约测试）。
import {
  buildSfxUploadNotice,
  buildSfxUploadTagChoices,
  buildShotLinesPayload,
  canGenerateLinesVoice,
  canPreviewShotVoice,
  derivedDialogue,
  lineTypeBadge,
  normalizeAudioLines,
  normalizeLinePlan,
  normalizeLineState,
  normalizeSfxResolution,
  resolveGuideActionState,
  resolveGuideListenerAttached,
  resolveLineContext,
  resolveLinePreviewVoice,
  resolveShotPreviewText,
  validateSfxUploadTags,
  voiceLabel,
} from '@/components/stages/storyboardWorkspace.js';

const props = defineProps({
  shotId: { type: String, default: '' },
  shotIndex: { type: Number, default: 0 },
  dialogue: { type: String, default: '' },
  /**
   * T12：作为「步骤 2 · 单镜精调」面板嵌入时，整集批量配音已经在整集工作台里
   * 提供过了，抽屉里再出现一次属于重复主操作，因此允许隐藏（默认仍显示，
   * 保持「分镜制作」侧既有用法零变化）。
   */
  showEpisodeBatchButton: { type: Boolean, default: true },
  /**
   * T12：为 true 时在顶部操作区提供「编辑该镜分镜」（默认 false，
   * 既有独立嵌入场景不受影响），点击后 emit('edit-shot', props.shotId)，
   * 由父级切回步骤 1 并选中该镜头补写对白 / 改画面。
   */
  showBackToShotButton: { type: Boolean, default: false },
  /**
   * T18：角色资产页的站内路由（由父级从当前 URL 推导注入）。
   *
   * 只用于「去补角色档案」这个**真实链接**——本仓没有统一的 router，路径由
   * 各页面自己的 hash 决定，因此绝不能在组件里硬编码任何主机地址或端口
   * （上一轮把手动上传写成带本机端口的调试命令，就是被驳回的根因）。
   * 父级没传时链接不渲染，按钮转为「如实说明」：降级原因写进行内徽章与生成
   * 回执，但**不**宣称已冻结进任务快照（后端配音请求并不接收 notes）。
   */
  characterEntryHref: { type: String, default: '' },
  /**
   * T18：逐行台词 / 音效标签编辑所需的上下文。全部给默认值——旧调用方不传时
   * 面板退化为「只读展示 + 显式提示」，绝不静默假装保存成功、也不渲染死按钮。
   */
  projectId: { type: String, default: '' },
  /** 父级已加载的镜头对象（含 lines / sfx_tags / characters），有它才能保存行编辑。 */
  shot: { type: Object, default: null },
  /** 父级已加载的剧集对象，落库时回填集号/标题/摘要。 */
  episode: { type: Object, default: null },
  /** 剧集内全部镜头（落库需整集分镜；未编辑的镜头原样回传，不会被改坏）。 */
  episodeShots: { type: Array, default: () => [] },
  /**
   * T18：父级漏传 projectId 时的自举入口。
   *
   * 真实调用点（StoryboardStage 的抽屉）此前一个上下文都没传，面板因此在
   * 运行期全盘退化成只读并大面积误报「缺少项目信息」。单镜更新接口落地后，
   * 面板只需 projectId 就能自举真实镜头数据（读接口现已返回 project_id /
   * lines / sfx_tags / line_plan），不再依赖父级把整集分镜一起塞进来。
   */
  episodeId: { type: String, default: '' },
  /**
   * T18 复审修复：引导事件「父级已接线」的显式声明。
   *
   * 过去可点性完全靠嗅探 `instance.vnode.props` 的 `onGoSfxUpload` 键——父级
   * 用 `@go-sfx-upload` 直写时能命中，但经 `v-bind` 对象、scoped 插槽传参或
   * 中间 wrapper 转发时键可能缺失，判定会静默回落（按钮显示与真实行为不符）。
   * 父级显式传 true/false 时以它为准；不传（null）才退回 vnode 嗅探，
   * 既有调用方零变化。
   */
  goCharactersAttached: { type: Boolean, default: null },
  goSfxUploadAttached: { type: Boolean, default: null },
});
const emit = defineEmits([
  'error',
  'refresh',
  // T12：跳回步骤 1 编辑该镜分镜（父级未监听时为无害 no-op）
  'edit-shot',
  // T18：说话人缺角色档案 / 音效未命中时的显式引导（父级未监听时仅提示不跳转）
  'go-characters',
  'go-sfx-upload',
]);

const config = ref(null);
// 用于判定父级是否真的监听了 go-characters / go-sfx-upload（判定口径见纯函数 resolveGuideActionState）。
const instance = getCurrentInstance();
const voices = ref([]);
const voiceList = ref(null); // { source, degraded, notice, ... }
const draft = ref({ voice: '', rate: '+0%', pitch: '+0Hz', volume: '+0%', text: '' });
const shotData = ref(null);
const timing = ref(null);
const timingLoading = ref(false);
const timingError = ref('');
const syncPreview = ref(null);
const syncBusy = ref(false);
/** 用户是否在本镜头里手动改过声音（决定请求体是否显式带 voice）。 */
const voiceTouched = ref(false);
/** 本机按角色记忆的音色（localStorage），用于跨镜头复用同一角色的声音。 */
const memoryVoice = ref('');
const loading = ref(false);
const busy = ref(false);
const previewing = ref(false);
const error = ref('');
const notice = ref('');
/**
 * 音效上传的**独立回执**（T18 复审阻断 Bug 修复）。
 *
 * 为什么不能复用上面的 notice：上传成功后要立刻 loadShot(true) 并 emit('refresh')，
 * 父级刷新 props 与 loadShot / 切镜 watch 都会执行 notice.value = ''，于是刚刚组装好的
 * 上传回执在真实界面里被下一次渲染悄悄清空——纯函数测试全绿，用户却什么都看不到。
 * 因此回执独立成一个 ref：只由 uploadSfxFile 写入、只由 onSfxFileChange（重新选文件）
 * 与切镜 watch 清空，任何「刷新 / 重载」路径都不会重置它。
 */
const sfxUploadNotice = ref('');
const previewUrl = ref('');
const previewVoice = ref('');
let previewAudio = null;
let timer = null;
let pollInFlight = false;
let unmounted = false;
let shotRequestSeq = 0;
let timingRequestSeq = 0;
let sfxRequestSeq = 0;

const STATUS_LABEL = {
  pending: '排队中',
  running: '合成中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

//: 本机「角色 → 上次选用的音色」记忆前缀。只存 ShortName，不存任何凭据。
const MEMORY_PREFIX = 'manhua:voice-by-character:';

const versions = computed(() => shotData.value?.voices ?? []);
const activeJob = computed(() => shotData.value?.active_job ?? null);
/** 最近一次任务（含 failed / cancelled）——「重新排队」入口必须由它驱动。 */
const lastJob = computed(() => shotData.value?.last_job ?? null);
const failedJob = computed(() => {
  if (activeJob.value) return null;
  const job = lastJob.value;
  return job && ['failed', 'cancelled'].includes(job.status) ? job : null;
});
const selectedId = computed(() => shotData.value?.selected_voice_id ?? null);
const selectedVoice = computed(
  () => versions.value.find((v) => v.id === selectedId.value) || null
);
const hasDialogue = computed(() => Boolean((shotData.value?.default_text || '').trim()));
const totalDuration = computed(() =>
  versions.value.reduce((sum, v) => sum + (v.duration || 0), 0)
);
const characterName = computed(() => shotData.value?.character_name || '');
const characterDefaultVoice = computed(() => shotData.value?.character_default_voice || '');
const canSaveCharacterVoice = computed(
  () =>
    Boolean(shotData.value?.character_id) &&
    Boolean(draft.value.voice) &&
    draft.value.voice !== characterDefaultVoice.value
);
/** 只有「本机记忆确实在生效」时才展示清除入口，避免无意义的按钮。 */
const canClearMemory = computed(
  () => Boolean(memoryVoice.value) && !characterDefaultVoice.value
);

/** 声音下拉当前值的来源说明：让作者知道「这个声音是谁定的」。 */
const voiceSourceLabel = computed(() => {
  const shot = shotData.value;
  if (!shot) return '';
  if (voiceTouched.value) return '本次手动选择（未改动角色档案）';
  // 与 applyDefaultVoice 的优先级保持一致：档案 > 本机记忆 > 全局默认
  if (characterDefaultVoice.value && draft.value.voice === characterDefaultVoice.value) {
    return `角色「${shot.character_name || ''}」的默认音色`;
  }
  if (memoryVoice.value && memoryVoice.value === draft.value.voice) {
    return '本机按角色记忆的音色（角色档案尚未设置默认音色）';
  }
  if (shot.recommended_voice_source === 'global') {
    return '全局默认音色（来自 backend/.env）';
  }
  return '后端解析的音色';
});

/** 配音时长 vs 镜头时长的结论文案（方向必须写清楚，避免误改剧本）。 */
const deltaHint = computed(() => {
  const row = timing.value;
  if (!row || row.duration_delta == null) return null;
  const delta = row.duration_delta;
  if (delta === 0) return { tone: 'ok', text: '镜头时长与配音建议时长已对齐' };
  if (delta > 0) {
    return {
      tone: 'warn',
      text: `台词比镜头长，镜头需要拉长 ${num(delta)} 秒才能放下整句台词`,
    };
  }
  return {
    tone: 'info',
    text: `镜头比台词多出 ${num(Math.abs(delta))} 秒余量（不会忽略台词，只是画面停留更久）`,
  };
});

const hasDownstream = computed(() => {
  const downstream = shotData.value?.downstream;
  return Boolean(downstream?.has_images || downstream?.has_videos);
});

/**
 * 是否该显示「确认写入」按钮。
 *
 * 只认后端 preview 的结论：``applied=false`` 且算出了 ``new_duration``。
 * 不用前端的 ``timing.value`` 再算一遍——那是上一次请求的快照，
 * 两个请求之间镜头时长可能已被别处改过，前端二次推断会给出过期结论。
 */
const canApplySync = computed(() => {
  const preview = syncPreview.value;
  if (!preview || preview.applied) return false;
  return preview.new_duration != null;
});

/** 数字展示：保留真实数值，去掉无意义的尾零；未知一律「—」，绝不显示假 0。 */
function num(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '—';
  const parsed = Number(value);
  if (Number.isNaN(parsed)) return '—';
  return String(Number(parsed.toFixed(digits)));
}

function readMemory(characterId) {
  if (!characterId) return '';
  try {
    return window.localStorage.getItem(MEMORY_PREFIX + characterId) || '';
  } catch {
    return '';
  }
}

function writeMemory(characterId, voice) {
  if (!characterId || !voice) return;
  try {
    window.localStorage.setItem(MEMORY_PREFIX + characterId, voice);
  } catch {
    // 隐私模式 / 存储配额不足：记忆失败不影响配音，静默降级
  }
}

function clearMemory(characterId) {
  if (!characterId) return;
  try {
    window.localStorage.removeItem(MEMORY_PREFIX + characterId);
  } catch {
    // 同上：清不掉记忆不影响配音主流程
  }
}

function releasePreview() {
  if (previewUrl.value) URL.revokeObjectURL(previewUrl.value);
  previewUrl.value = '';
  previewVoice.value = '';
  if (previewAudio) {
    previewAudio.pause();
    previewAudio = null;
  }
}

async function loadConfig() {
  try {
    config.value = await api.voiceConfig();
    if (!draft.value.voice) draft.value.voice = config.value.default_voice;
    if (config.value.default_rate) draft.value.rate = config.value.default_rate;
    if (config.value.default_pitch) draft.value.pitch = config.value.default_pitch;
    if (config.value.default_volume) draft.value.volume = config.value.default_volume;
  } catch (e) {
    error.value = e.message;
  }
}

async function loadVoices() {
  try {
    const data = await api.voiceVoices('zh-');
    voiceList.value = data;
    voices.value = data.voices || [];
    if (!draft.value.voice && data.default_voice) draft.value.voice = data.default_voice;
  } catch (e) {
    // 声音清单失败不阻塞配音版本查看，但必须如实告知
    error.value = e.message;
  }
}

/**
 * 选中声音的默认值，优先级必须与验收标准一致：
 *
 *   1. 用户本次手动选择（``voiceTouched``）—— 绝不覆盖；
 *   2. **角色档案的默认音色**（服务端、跨设备、跨镜头的唯一权威来源）；
 *   3. 本机按角色记忆的音色 —— 只在角色档案**没有**默认音色时补位，
 *      否则一份过期的本机记忆会静默盖掉作者刚在角色档案里设好的音色；
 *   4. 全局默认音色（``backend/.env``，同样由后端下发，前端不硬编码）。
 *
 * 之前把「本机记忆」排在角色档案之前是错的：作者在角色档案里改过音色后，
 * 本机旧记忆仍会把它顶掉，界面显示与后端解析结果不一致。
 */
function applyDefaultVoice() {
  if (voiceTouched.value) return;
  const shot = shotData.value;
  const remembered = readMemory(shot?.character_id);
  memoryVoice.value = remembered;
  const archiveDefault = (shot?.character_default_voice || '').trim();
  draft.value.voice =
    archiveDefault ||
    remembered ||
    shot?.recommended_voice ||
    shot?.global_default_voice ||
    config.value?.default_voice ||
    voiceList.value?.default_voice ||
    draft.value.voice ||
    '';
}

async function loadShot(silent = false) {
  const shotId = props.shotId;
  const seq = ++shotRequestSeq;
  if (!shotId) return false;
  if (!silent) loading.value = true;
  try {
    const fresh = await api.shotVoices(shotId);
    if (unmounted || shotId !== props.shotId || seq !== shotRequestSeq) return false;
    shotData.value = fresh;
    // T18 自举上下文与上限：只覆盖 projectId（父级显式传值时优先），其余上限
    // 一律采信后端下发值，缺省才用兜底常量——绝不在这里另立一套数字。
    lineContext.value = resolveLineContext(fresh, { projectId: props.projectId });
    if (!draft.value.voice) {
      draft.value.voice = shotData.value.default_voice || '';
    }
    applyDefaultVoice();
    if (!silent) error.value = '';
    return true;
  } catch (e) {
    if (!silent && !unmounted && shotId === props.shotId && seq === shotRequestSeq) error.value = e.message;
    return false;
  } finally {
    if (shotId === props.shotId && seq === shotRequestSeq) loading.value = false;
  }
}

// =====================================================================
// T18 · 逐行台词/旁白编辑、分角色音色与音效选择试听
// ---------------------------------------------------------------------
// 口径纪律：所有行/音效字段都经 storyboardWorkspace 的纯函数归一，组件内
// 不另写一套映射（旁白渲染成对白、缺失音效渲染成绿灯都属于静默错）。
// =====================================================================
// 上限口径**只从后端下发**（resolveLineContext），前端不再写死数字：
// 曾经这里写 MAX_SFX_TAGS = 6 而后端只收 3，第 4 个标签永远保存失败。
const lineContext = ref({
  projectId: '',
  maxAudioLines: resolveLineContext(null).maxAudioLines,
  maxSfxTags: resolveLineContext(null).maxSfxTags,
});

const shotCharacters = ref([]);
const charactersLoaded = ref(false);
const charactersError = ref('');
const sfxResolution = ref(normalizeSfxResolution(null));
const sfxLoading = ref(false);
const sfxError = ref('');
const sfxPickerOpen = ref(false);
const sfxAssets = ref([]);
const sfxAssetsLoading = ref(false);
const sfxAssetsError = ref('');
const linesBusy = ref('');
const linesNotice = ref('');
const lineDraft = ref({});
const lineDraftDirty = ref(false);
const playingSfxTag = ref('');
const sfxAudioError = ref('');
const linePreviewingId = ref('');
const linePreviewUrl = ref('');

/**
 * 实际可用的项目 id：父级传了就用父级的，否则用后端读接口自举回来的。
 *
 * 这是 T18「调用方漏传上下文导致全盘只读」的根因修复：面板不再依赖父级
 * 是否记得传参，缺参时自己从 /shots/{id}/voices 拿到 project_id。
 */
const effectiveProjectId = computed(
  () => String(props.projectId || lineContext.value.projectId || '')
);

/** 逐行音色计划（后端实时推导；未生成配音时也有值）。 */
const linePlan = computed(() => normalizeLinePlan(shotData.value));

/** 最近一次（含进行中）任务的逐行进度：真实状态，不伪造百分比。 */
const lineState = computed(() =>
  normalizeLineState(shotData.value?.active_job || shotData.value?.last_job || null)
);

/** 行编辑只需项目 id + 镜头 id；单镜原地更新不再需要整集分镜。 */
const canEditLines = computed(() => Boolean(effectiveProjectId.value) && Boolean(props.shotId));

/** 行数/音效已到上限时按钮必须禁用（禁止死按钮点了才报错）。 */
const canAddSfxTag = computed(
  () => canEditLines.value && !linesBusy.value && sfxTags.value.length < lineContext.value.maxSfxTags
);

const shotForLines = computed(() => {
  if (props.shot && typeof props.shot === 'object') return props.shot;
  // 用后端读接口自举的真实镜头（含 lines / sfx_tags / dialogue）做展示与保存。
  const fresh = shotData.value;
  if (fresh && typeof fresh === 'object' && props.shotId) {
    return {
      id: props.shotId,
      shot_index: fresh.shot_index ?? props.shotIndex,
      dialogue: fresh.dialogue ?? props.dialogue,
      lines: Array.isArray(fresh.lines) ? fresh.lines : [],
      sfx_tags: Array.isArray(fresh.sfx_tags) ? fresh.sfx_tags : [],
    };
  }
  return { id: props.shotId, shot_index: props.shotIndex, dialogue: props.dialogue, lines: [] };
});

const characterNameList = computed(() =>
  shotCharacters.value.map((c) => String(c?.name ?? '').trim()).filter(Boolean)
);
const characterNameSet = computed(() => new Set(characterNameList.value));

const voiceSelectOptions = computed(() =>
  (Array.isArray(voices.value) ? voices.value : [])
    .map((v) => ({ id: String(v?.id ?? v?.name ?? ''), name: String(v?.name ?? v?.id ?? '') }))
    .filter((v) => v.id)
);

const baseLines = computed(() =>
  normalizeAudioLines(shotForLines.value, { characters: characterNameList.value })
);

/** 已编辑行按行 id 覆盖；未编辑行直接用服务器值，轮询刷新不会冲掉输入。 */
const shotLines = computed(() =>
  baseLines.value.map((line) => {
    const edit = lineDraft.value[line.id];
    const merged = edit ? { ...line, ...edit } : line;
    const character = String(merged.character ?? '').trim();
    const missing =
      merged.type === 'dialogue' &&
      (!canEditLines.value || charactersLoaded.value) &&
      (!character || !characterNameSet.value.has(character));
    return {
      ...merged,
      character,
      badge: lineTypeBadge(merged),
      characterMissing: Boolean(missing),
      voiceText: voiceLabel(merged.voice),
      synthesizable: Boolean(String(merged.text ?? '').trim()),
    };
  })
);

/**
 * 逐行音色计划按 **line.index（0 基）** 索引，便于在行卡片里用
 * `linePlanBySource.get(line.index)` 取到该行的实际音色/降级原因/实测时长。
 *
 * 下标口径：normalizeLinePlan 已把后端 1 基的 `source_index` 折算成 0 基 `index`
 * （与 normalizeAudioLines 的 line.index 同口径）。此前这里用 `row.sourceIndex`
 * 作键、模板却用 0 基的 `line.index` 取值，导致第 1 行永远不显示实际音色、
 * 第 2 行错显第 1 行的音色与实测时长。
 */
const linePlanBySource = computed(() => {
  const map = new Map();
  for (const row of linePlan.value) map.set(row.index, row);
  return map;
});

const linesForSave = computed(() => buildShotLinesPayload(shotLines.value.map((line) => ({
  type: line.type,
  character: line.character || null,
  text: String(line.text ?? '').trim(),
  voice: String(line.voice || ''),
})), null).lines);

const canGenerateLines = computed(() => {
  if (!props.shotId) return false;
  return canGenerateLinesVoice({
    ...shotForLines.value,
    lines: shotLines.value.map((l) => ({ type: l.type, character: l.character, text: l.text })),
  });
});

/** 整段试听前置条件：手写文本或任一行可合成台词/旁白（纯旁白镜头同样可试听）。 */
const canPreviewShot = computed(() => canPreviewShotVoice(shotForLines.value, draft.value.text));

/** 行内实际生效音色：未手动指定时取后端实时解析结果，供试听与下拉占位文案共用。 */
function effectiveLineVoice(line) {
  return resolveLinePreviewVoice(line, linePlanBySource.value.get(line.index));
}

const sfxItems = computed(() => sfxResolution.value.items);
const sfxTags = computed(() => sfxResolution.value.tags);
/**
 * 本镜「待处理」音效计数（单一口径，上传回执与界面徽章共用）。
 *
 * 必须取 max(各状态计数之和, 未命中标签数)：后端在顶层计数之外还会给
 * ``unresolved_count`` 这类**汇总**字段，直接相加会把同一个未命中标签数算两遍
 * （1 个未命中会在界面与回执里同时显示成 2 个）。
 * 全部缺失时退回逐项判定，保证非零而不是假绿。
 */
const sfxProblemCount = computed(() => {
  const res = sfxResolution.value;
  const summed =
    Number(res.missingCount || 0) +
    Number(res.fileMissingCount || 0) +
    Number(res.notAudioCount || 0);
  const unresolvedTags = Array.isArray(res.degradedItems) ? res.degradedItems.length : 0;
  const explicit = Number(res.unresolvedCount || 0);
  const total = Math.max(summed, unresolvedTags, explicit);
  // 后端完全没给计数时，按逐项 resolved 复核，绝不返回假的 0。
  if (total === 0) return res.items.filter((item) => !item.resolved).length;
  return total;
});
const sfxAssetTags = computed(() => {
  const tags = [];
  for (const asset of sfxAssets.value) {
    for (const tag of Array.isArray(asset?.tags) ? asset.tags : []) {
      const value = String(tag || '').trim();
      if (value && !tags.includes(value)) tags.push(value);
    }
  }
  return tags;
});

/** 空状态（无台词无旁白无音效）不是错误，而是真实的「纯画面镜头」。 */
const isSilentLinesShot = computed(() => !shotLines.value.length && !sfxTags.value.length);

/** 面板级错误统一走既有 error 展示位，并同步上抛父级，避免静默失败。 */
function setPanelError(message) {
  error.value = String(message || '操作失败');
  emit('error', error.value);
}

async function loadShotCharacters() {
  const projectId = effectiveProjectId.value;
  if (!projectId) {
    charactersLoaded.value = true;
    return;
  }
  try {
    const list = await api.listCharacters(projectId);
    shotCharacters.value = Array.isArray(list) ? list : [];
    charactersError.value = '';
  } catch (e) {
    charactersError.value = e.message || '角色档案加载失败';
    shotCharacters.value = [];
  } finally {
    charactersLoaded.value = true;
  }
}

/**
 * 重新解析本镜音效命中的结果口径（三态，禁止把「没有镜头」混进「失败」）：
 *   'ok'        —— 后端真的回了数据，计数可以引用；
 *   'no-shot'   —— 没有 shotId，压根不该解析：既不是成功也不是失败；
 *   'failed'    —— 请求失败，sfxResolution 已被清空，计数不再代表真实状态。
 */
const SFX_RESOLVE_OK = 'ok';
const SFX_RESOLVE_NO_SHOT = 'no-shot';
const SFX_RESOLVE_FAILED = 'failed';
//: 该次解析已被更新的一次请求取代（结果作废，既不算成功也不算失败）。
const SFX_RESOLVE_STALE = 'stale';

/**
 * 重新解析本镜音效命中。返回 'ok' | 'no-shot' | 'failed'——调用方（如上传回执）
 * 必须据此决定能不能引用计数下结论：失败时 sfxResolution 已清空，据此下结论就是差错。
 */
async function loadSfxResolution() {
  if (!props.shotId) return SFX_RESOLVE_NO_SHOT;
  const seq = ++sfxRequestSeq;
  sfxLoading.value = true;
  try {
    const payload = await api.getShotSfxResolution(props.shotId, effectiveProjectId.value);
    // 静默重载（切镜 / 上传后的刷新）绝不能被**已经过期**的响应覆盖新状态：
    // 记录调用序号，只有最后一次发起的解析才有权写结果。
    if (seq !== sfxRequestSeq) return SFX_RESOLVE_STALE;
    sfxResolution.value = normalizeSfxResolution(payload);
    sfxError.value = '';
    return SFX_RESOLVE_OK;
  } catch (e) {
    if (seq !== sfxRequestSeq) return SFX_RESOLVE_STALE;
    sfxResolution.value = normalizeSfxResolution(null);
    sfxError.value = e.message || '音效解析失败';
    return SFX_RESOLVE_FAILED;
  } finally {
    if (seq === sfxRequestSeq) sfxLoading.value = false;
  }
}

async function loadSfxAssets() {
  const projectId = effectiveProjectId.value;
  if (!projectId) {
    sfxAssetsError.value = '缺少项目信息，无法读取音效库';
    return;
  }
  if (sfxAssetsLoading.value) return;
  sfxAssetsLoading.value = true;
  try {
    const list = await api.listSfxAssets(projectId);
    sfxAssets.value = Array.isArray(list) ? list : [];
    sfxAssetsError.value = '';
  } catch (e) {
    sfxAssetsError.value = e.message || '音效库加载失败';
  } finally {
    sfxAssetsLoading.value = false;
  }
}

function toggleSfxPicker() {
  if (!canAddSfxTag.value) {
    if (sfxTags.value.length >= lineContext.value.maxSfxTags) {
      setPanelError(`音效标签最多 ${lineContext.value.maxSfxTags} 个，请先移除不用的标签。`);
    }
    return;
  }
  sfxPickerOpen.value = !sfxPickerOpen.value;
  if (sfxPickerOpen.value) loadSfxAssets();
}

function resetLineEdits() {
  lineDraft.value = {};
  lineDraftDirty.value = false;
}

function patchLine(lineId, patch) {
  lineDraft.value = { ...lineDraft.value, [lineId]: { ...(lineDraft.value[lineId] || {}), ...patch } };
  lineDraftDirty.value = true;
}

function onLineText(lineId, value) {
  patchLine(lineId, { text: value });
}

/**
 * 说话人中转：保留原有行类型语义。
 *
 * T18 回归修复：旧实现「清空说话人 → 强制 narration」会把内心独白降级成纯旁白，
 * 于是旁白音色顶掉角色音色，而作者只是想改个名字。现在只在**原本是对白**时
 * 随说话人有无切换对白/旁白；内心独白（narration + character）改说话人后仍是
 * 内心独白，除非作者自己把类型下拉改成旁白。
 */
function onLineSpeaker(lineId, value) {
  const raw = String(value ?? '').trim();
  const current = shotLines.value.find((line) => line.id === lineId);
  const currentType = current?.type === 'narration' ? 'narration' : 'dialogue';
  let nextType = currentType;
  if (currentType === 'dialogue') {
    // 对白清空说话人 = 作者想改成纯旁白（与后端 normalize_audio_lines 一致）
    nextType = raw ? 'dialogue' : 'narration';
  }
  patchLine(lineId, { character: raw || null, type: nextType });
}

function onLineType(lineId, value) {
  patchLine(lineId, { type: value === 'narration' ? 'narration' : 'dialogue' });
}

function onLineVoice(lineId, value) {
  patchLine(lineId, { voice: String(value || '') });
}

/**
 * 提交行编辑：单镜原地更新（PUT /shots/{id}/production）。
 *
 * 只提交本次真正改动的字段——`lines === null` 时不写 lines，`sfx === null`
 * 时不写 sfx。这样「只改音效」不会清空台词，「只改台词」不会丢掉音效标签。
 * shot id 全程不变，因此不存在旧实现「导入新建整集 → 旧 id 回滚」的问题。
 */
async function submitAudioLines({ lines = null, sfx = null, dialogue = null } = {}) {
  const payload = buildShotLinesPayload(lines, sfx, dialogue);
  if (!Object.keys(payload).length) {
    throw new Error('没有需要保存的改动');
  }
  return api.updateShotAudioLines(props.shotId, payload);
}

async function saveLines() {
  if (!canEditLines.value) {
    return setPanelError('缺少项目或镜头信息，无法保存台词（请先选择项目）');
  }
  if (!lineDraftDirty.value || linesBusy.value) return;
  if (activeJob.value) return setPanelError('该镜正在生成配音，请等待任务完成后再保存台词。');
  if (linesForSave.value.length > lineContext.value.maxAudioLines) {
    return setPanelError(`单镜最多 ${lineContext.value.maxAudioLines} 行台词，请合并或删除多余行。`);
  }
  const blank = linesForSave.value.find((l) => l.type === 'dialogue' && !String(l.character || '').trim());
  if (blank) {
    return setPanelError(`对白行「${blank.text.slice(0, 12)}」还没有说话人，请选择角色或改为旁白`);
  }
  if (!linesForSave.value.length) {
    return setPanelError('台词行全部为空，无法保存。请保留至少一行文本，或把该行改为旁白。');
  }
  linesBusy.value = 'save';
  linesNotice.value = '';
  const dialogue = derivedDialogue(linesForSave.value) || null;
  try {
    await submitAudioLines({ lines: linesForSave.value, dialogue });
    resetLineEdits();
    linesNotice.value = '台词已保存（原地更新本镜头，分镜 id 不变）。若该镜已有配音，请重新生成以按新行冻结。';
    await Promise.all([loadShot(true), loadSfxResolution(), loadTiming()]);
    emit('refresh');
  } catch (e) {
    setPanelError(e.message || '台词保存失败');
  } finally {
    linesBusy.value = '';
  }
}

async function persistSfxTags(nextTags) {
  if (!canEditLines.value) {
    return setPanelError('缺少项目或镜头信息，无法修改音效标签');
  }
  if (linesBusy.value) return;
  if (nextTags.length > lineContext.value.maxSfxTags) {
    return setPanelError(`音效标签最多 ${lineContext.value.maxSfxTags} 个，请先移除不用的标签。`);
  }
  linesBusy.value = 'sfx';
  linesNotice.value = '';
  try {
    // 只提交 sfx：绝不携带 lines，避免把未保存的行草稿或空数组写回去清空台词。
    await submitAudioLines({ sfx: nextTags });
    linesNotice.value = '音效标签已保存，并按新标签重新解析命中情况。';
    await Promise.all([loadSfxResolution(), loadShot(true)]);
    emit('refresh');
  } catch (e) {
    setPanelError(e.message || '音效标签保存失败');
  } finally {
    linesBusy.value = '';
  }
}

async function addSfxTag(tag) {
  const value = String(tag || '').trim();
  if (!value || !canEditLines.value || linesBusy.value) return;
  if (sfxTags.value.includes(value)) return;
  if (sfxTags.value.length >= lineContext.value.maxSfxTags) {
    return setPanelError(`音效标签最多 ${lineContext.value.maxSfxTags} 个，请先移除不用的标签。`);
  }
  await persistSfxTags([...sfxTags.value, value]);
  if (!sfxError.value) sfxPickerOpen.value = false;
}

async function removeSfxTag(tag) {
  const value = String(tag || '').trim();
  if (!value || !canEditLines.value || linesBusy.value) return;
  await persistSfxTags(sfxTags.value.filter((item) => item !== value));
}

function sfxAudioUrl(assetId) {
  return assetId ? api.assetFileUrl(assetId) : '';
}

function toggleSfxPlay(item) {
  if (!item?.resolved || !item?.assetId) return;
  sfxAudioError.value = '';
  playingSfxTag.value = playingSfxTag.value === item.tag ? '' : item.tag;
}

function onSfxAudioError(item) {
  // 播放失败同步复位播放态与提示：绝不留一个点了没反应的试听按钮。
  playingSfxTag.value = '';
  sfxAudioError.value = `音效「${item?.tag || '未知标签'}」无法播放，文件可能已丢失，请重新上传。`;
}

function releaseLinePreview() {
  if (linePreviewUrl.value) URL.revokeObjectURL(linePreviewUrl.value);
  linePreviewUrl.value = '';
  linePreviewingId.value = '';
}

async function previewLineVoice(line) {
  const voice = effectiveLineVoice(line);
  if (!voice || !String(line?.text || '').trim() || linePreviewingId.value) return;
  // T18 并发修复：请求期间可能已切镜头/再点别的行，回来时必须校验仍是当前镜头，
  // 否则会把上一镜的试听音频塞进当前面板（旧实现无任何守卫）。
  const shotId = props.shotId;
  linePreviewingId.value = line.id;
  try {
    const result = await api.previewVoice(shotId, {
      voice,
      text: String(line.text).trim(),
    });
    if (unmounted || shotId !== props.shotId) {
      // 面板已切走：显式释放这份已无人消费的音频
      if (result?.url) URL.revokeObjectURL(result.url);
      return;
    }
    releaseLinePreview();
    linePreviewingId.value = line.id;
    linePreviewUrl.value = result.url;
  } catch (e) {
    if (!unmounted && shotId === props.shotId) setPanelError(e.message || '音色试听失败');
    releaseLinePreview();
  } finally {
    if (shotId === props.shotId) linePreviewingId.value = '';
  }
}

// =====================================================================
// T18 · 引导按钮（去补角色档案 / 去上传音效）的真实接线
// ---------------------------------------------------------------------
// 上一轮返工根因：可点性在本组件里被判了两次（guideActionAttrs 与模板 :disabled），
// 而两处分支还各自演化，于是出现「显示可点 → 点下去只弹一段命令行手册」的
// 静默死按钮，里面还写死了带端口的主机地址。
//
// 现在的纪律：
//   1. 唯一判定口径 = storyboardWorkspace.resolveGuideActionState（纯函数）；
//      本组件只把它的结果缓存成 guideStates 供 `:disabled` / `title` /
//      `data-action-*` 共用，模板里不再重复调判定函数，杜绝双份漂移。
//   2. 音效引导 = **真实上传**。父级有监听就交给父级；父级没监听（当前
//      StoryboardStage 就是这样）则由面板自己的隐藏 file input 完成上传，
//      调 api.uploadSfxAsset → 重载音效命中 → 中文回执。
//   3. 角色引导 = 父级有监听就 emit；没有监听则如实说明「当前页未接角色入口，
//      请到资产阶段补建」——绝不伪称跳转，也绝不给出本机调试命令。
//      降级原因通过行内徽章常驻展示；生成回执会如实说明「仅面板提示，
//      未写入任务快照」（后端配音请求不接收 notes，不能宣称已冻结）。
// =====================================================================
/**
 * 判定父级是否监听了引导事件：显式 props 优先，vnode 嗅探仅作兜底。
 * 判定逻辑在纯函数 resolveGuideListenerAttached 里，契约测试可直接锁定。
 */
function detectListenerAttached(kind) {
  const explicit = kind === 'go-sfx-upload' ? props.goSfxUploadAttached : props.goCharactersAttached;
  return resolveGuideListenerAttached({
    explicit,
    vnodeProps: instance?.vnode?.props,
    kind,
  });
}

/** kind → {enabled, mode, reason, listenerAttached}（同一份对象驱动所有绑定）。 */
function resolveGuideAction(kind) {
  const listenerAttached = detectListenerAttached(kind);
  return {
    ...resolveGuideActionState({
      kind,
      hasProject: Boolean(String(effectiveProjectId.value || '').trim()),
      listenerAttached,
    }),
    listenerAttached,
  };
}

const guideStates = computed(() => ({
  'go-characters': resolveGuideAction('go-characters'),
  'go-sfx-upload': resolveGuideAction('go-sfx-upload'),
}));

/** 模板/单测共用的属性绑定：可点性与 title 都与 guideStates 同源。 */
function guideActionAttrs(kind) {
  const state = guideStates.value[kind] || resolveGuideAction(kind);
  return {
    'data-action': kind,
    'data-action-enabled': state.enabled ? 'true' : 'false',
    'data-action-mode': state.mode,
    'data-action-listener': state.listenerAttached ? 'true' : 'false',
    'aria-disabled': state.enabled ? 'false' : 'true',
    title: state.reason,
  };
}

function setPanelNotice(message) {
  notice.value = String(message || '');
}

// ------------------------------------------------ 音效上传（真实入口）

const sfxUploadInput = ref(null);
const sfxUploading = ref(false);
/** 已选文件、待用户确认标签后再上传：防止把一个音频顺手绑到整镜所有缺失标签上。 */
const sfxPendingFile = ref(null);
const sfxUploadFocusTag = ref('');
const sfxUploadChecked = ref([]);
const sfxUploadCustomTag = ref('');

/** 清空待确认的上传草稿（切镜 / 取消 / 提交时调用）。 */
function resetSfxUploadDraft() {
  sfxPendingFile.value = null;
  sfxUploadFocusTag.value = '';
  sfxUploadChecked.value = [];
  sfxUploadCustomTag.value = '';
}

/** 触发隐藏 file input 的文件选择框；focusTag 非空表示用户正在为某个具体缺失标签上传。 */
function openSfxFilePicker(focusTag = '') {
  if (sfxUploading.value) return;
  sfxUploadFocusTag.value = String(focusTag || '').trim().toLowerCase();
  const el = sfxUploadInput.value;
  if (el && typeof el.click === 'function') el.click();
}

/**
 * 写上传回执。**只写不重置**：任何刷新/重载路径都不得清空它。
 * @param {string} message 已经由纯函数 buildSfxUploadNotice 组装好的文案
 */
function setSfxUploadNotice(message) {
  sfxUploadNotice.value = String(message || '');
}

/**
 * 上传音效素材：multipart 交给 api.uploadSfxAsset（不手写 Content-Type）。
 * 成功后立刻重载音效命中与音效库列表，让 missing 警示就地消失。
 *
 * 回执纪律（T18 阻断 Bug 修复）：
 *   1. 文案只由纯函数 buildSfxUploadNotice 组装，组件不拼接第二份口径；
 *   2. 「仍有 N 个未命中」只在**重新解析真的成功**后追加——loadSfxResolution
 *      返回 failed 时计数来自被清空的旧状态，据此下结论就是静默错误状态；
 *   3. 没有镜头可解析（返回 no-shot）不算刷新失败，回执不得谎称「刷新失败」；
 *   4. 回执写进**独立**的 sfxUploadNotice，并且放在所有 await 之后：紧随其后的
 *      loadShot(true) / emit('refresh') 会清空 notice，若复用 notice 就等于让下一次
 *      渲染把刚组装好的回执静默丢弃（纯函数测试全绿、界面上却什么都没有）。
 *
 * 打标纪律：只绑定调用方显式确认的 `tags`（默认空数组），绝不把整镜 sfxTags 塞给单个文件。
 */
async function uploadSfxFile(file, tags = []) {
  const projectId = String(effectiveProjectId.value || '').trim();
  if (!projectId) {
    setPanelError('请先选择项目，再上传音效。');
    return;
  }
  if (!file || typeof file !== 'object') return;
  if (sfxUploading.value) return;
  const checked = validateSfxUploadTags(tags);
  if (!checked.ok) {
    setPanelError(checked.error);
    return;
  }
  sfxUploading.value = true;
  error.value = '';
  notice.value = '';
  setSfxUploadNotice('');
  try {
    const asset = await api.uploadSfxAsset(projectId, file, checked.tags);
    const resolved = await loadSfxResolution();
    // 逐项判断，而不是 Boolean(...)：'no-shot' / 'failed' 都是字符串真值，
    // 只写 !!resolved 会把「解析失败」渲染成「已全部命中」。
    const refreshFailed = resolved === SFX_RESOLVE_FAILED;
    const countReliable = resolved === SFX_RESOLVE_OK;
    // 先记录上传结果（此刻 sfxProblemCount 仍是本次真实解析后的值）。
    const problems = countReliable ? sfxProblemCount.value : null;
    resetSfxUploadDraft();
    await loadShot(true);
    if (sfxPickerOpen.value) loadSfxAssets();
    // emit 可能让父级改 props 触发 watch 与重载，回执必须在这之后再写，
    // 否则会被随后的重置点清空。写的是独立 ref，不再受 notice 重置影响。
    emit('refresh');
    setSfxUploadNotice(
      buildSfxUploadNotice({
        fileName: asset?.filename || asset?.name || file.name || '音频文件',
        tags: Array.isArray(asset?.tags) ? asset.tags : [],
        problemCount: problems,
        refreshFailed,
        // 无镜头可解析是中立状态：不能宣称「已全部命中」，也不能谎报刷新失败。
        unresolved: resolved === SFX_RESOLVE_NO_SHOT,
      }),
    );
  } catch (e) {
    setPanelError(e.message || '音效上传失败');
  } finally {
    sfxUploading.value = false;
  }
}

function onSfxFileChange(event) {
  const input = event?.target;
  const file = input?.files?.[0] || null;
  // 立刻清空 input，否则同一个文件第二次选择不会触发 change（静默无反应）。
  if (input) input.value = '';
  if (!file) return;
  // 重新选文件即开启新一轮上传：旧回执在此清空（由用户显式动作驱动，不是刷新）。
  setSfxUploadNotice('');
  error.value = '';
  const selection = buildSfxUploadTagChoices({
    items: sfxItems.value,
    tags: sfxTags.value,
    focusTag: sfxUploadFocusTag.value,
  });
  if (selection.choices.length > 0) {
    // 镜头已有标签时必须先让用户确认「这个文件代表哪个标签」，
    // 默认只勾选未命中标签（或用户点选的那一个），已命中标签绝不自动带上。
    sfxPendingFile.value = file;
    sfxUploadChecked.value = [...selection.defaultSelected];
    sfxUploadCustomTag.value = '';
    return;
  }
  // 镜头本身没有任何音效标签：直接作为无标签素材入项目音效库。
  uploadSfxFile(file, []);
}

function confirmSfxUpload() {
  const file = sfxPendingFile.value;
  if (!file || sfxUploading.value) return;
  const extra = String(sfxUploadCustomTag.value || '').trim();
  const checked = validateSfxUploadTags([...sfxUploadChecked.value, ...(extra ? [extra] : [])]);
  if (!checked.ok) {
    setPanelError(checked.error);
    return;
  }
  uploadSfxFile(file, checked.tags);
}

function cancelSfxUpload() {
  if (sfxUploading.value) return;
  resetSfxUploadDraft();
}

// ------------------------------------------------ 生成前冻结的显式降级说明

/**
 * 本次生成的「显式降级」清单（说话人缺角色档案）。
 *
 * 用途仅限面板内提示：行内降级徽章 + 生成回执。后端 VoiceGenerateRequest
 * 不接收 notes，因此**不得**把这份清单说成「已冻结进任务快照」。
 *
 * 当前只有一条：说话人缺角色档案（本页也没有角色入口可跳）。
 */
function collectLineDegradations() {
  const missing = shotLines.value.filter((line) => line.characterMissing);
  if (!missing.length) return [];
  const names = [...new Set(missing.map((line) => line.character || '（未命名说话人）'))];
  const state = guideStates.value['go-characters'];
  return [
    `说话人 ${names.join('、')} 缺少角色档案：本镜该行将回落到${
      state.listenerAttached ? '角色资产页补齐后的音色' : '全局/旁白默认音色'
    }${state.listenerAttached ? '' : '（当前页未接角色入口，需到资产阶段补建）'}。`,
  ];
}

function goCharacters() {
  const state = guideStates.value['go-characters'];
  if (!state.enabled) {
    setPanelError(state.reason || '请先选择项目，再补角色档案。');
    return;
  }
  emit('go-characters', { projectId: effectiveProjectId.value });
  if (state.mode === 'hint') {
    // 没有真实入口就如实说明补建路径；不承诺「冻结进快照」（后端不接收 notes）。
    setPanelNotice(
      '当前页未接角色入口，请到资产阶段为本项目补建同名角色档案（名字需与台词里的说话人完全一致）并指定音色；补完回到本面板重新生成。',
    );
  }
}

function goSfxUpload(focusTag = '') {
  const state = guideStates.value['go-sfx-upload'];
  if (!state.enabled) {
    setPanelError(state.reason || '请先选择项目，再上传音效。');
    return;
  }
  const tag = typeof focusTag === 'string' ? focusTag.trim().toLowerCase() : '';
  if (state.mode === 'emit') {
    emit('go-sfx-upload', { projectId: effectiveProjectId.value, tags: sfxTags.value, focusTag: tag });
    return;
  }
  // 父级没有上传入口 → 用面板内真实的上传通道，而不是把用户引到不存在的页面。
  openSfxFilePicker(tag);
}

watch(
  () => [props.shotId, props.projectId],
  () => {
    resetLineEdits();
    releaseLinePreview();
    playingSfxTag.value = '';
    sfxPickerOpen.value = false;
    sfxResolution.value = normalizeSfxResolution(null);
    // 父级没给 projectId 时清掉上一镜自举的上下文，避免拿旧项目去查角色/音效库。
    lineContext.value = { ...lineContext.value, projectId: props.projectId || '' };
    charactersLoaded.value = false;
    loadShotCharacters();
    loadSfxResolution();
  },
  { immediate: true }
);

// 自举：读接口回来后才拿到 project_id，此时补拉角色档案与音效解析。
watch(
  () => lineContext.value.projectId,
  (projectId) => {
    if (!projectId) return;
    charactersLoaded.value = false;
    loadShotCharacters();
    loadSfxResolution();
  }
);

// 父级重新下发镜头（如保存后）时丢弃草稿，让视图回到服务器真实值。
watch(
  () => props.shot,
  () => resetLineEdits()
);

/** 读取后端实测的「配音时长 ↔ 镜头时长」对齐情况（不估算、不缓存假值）。 */
async function loadTiming() {
  const shotId = props.shotId;
  const seq = ++timingRequestSeq;
  if (!shotId) return;
  timingLoading.value = true;
  try {
    const fresh = await api.shotVoiceTiming(shotId);
    if (unmounted || shotId !== props.shotId || seq !== timingRequestSeq) return;
    timing.value = fresh;
    timingError.value = '';
  } catch (e) {
    if (unmounted || shotId !== props.shotId || seq !== timingRequestSeq) return;
    timing.value = null;
    timingError.value = e.message;
  } finally {
    if (shotId === props.shotId && seq === timingRequestSeq) timingLoading.value = false;
  }
}

/** 声音下拉变更：记录「本次手动选择」，并按角色记住，便于下次直接复用。 */
function onVoiceChange(event) {
  const voice = event.target.value;
  draft.value.voice = voice;
  voiceTouched.value = true;
  const characterId = shotData.value?.character_id;
  if (characterId && voice) {
    writeMemory(characterId, voice);
    memoryVoice.value = voice;
  }
}

function forgetMemory() {
  const characterId = shotData.value?.character_id;
  if (!characterId) return;
  clearMemory(characterId);
  memoryVoice.value = '';
  voiceTouched.value = false;
  applyDefaultVoice();
  notice.value = characterDefaultVoice.value
    ? '已清除该角色的本机音色记忆，将继续使用角色档案里的默认音色。'
    : '已清除该角色的本机音色记忆，将使用全局默认音色。';
}

/** 把当前选中的声音写进角色档案（跨设备、跨镜头生效）。 */
async function saveCharacterVoice() {
  const shot = shotData.value;
  if (!shot?.character_id || !draft.value.voice) return;
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    await api.updateCharacter(shot.character_id, { default_voice: draft.value.voice });
    // 角色档案已成为权威来源，本机记忆留着只会在档案被清空后「诈尸」
    clearMemory(shot.character_id);
    memoryVoice.value = '';
    voiceTouched.value = false;
    await loadShot(true);
    notice.value = `已把 ${draft.value.voice} 保存为角色「${shot.character_name || ''}」的默认音色，之后该角色的镜头会自动选中它。`;
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

/**
 * 组装请求体：文本留空表示「使用分镜台词」，不硬编码副本。
 *
 * 声音与后端解析结果一致时传 ``null``——让后端保持「角色默认音色」语义并
 * 把它冻结进快照；只有用户手动改过（或本机记忆与档案不同）才显式传值，
 * 否则会出现「界面显示 A、生成的是 B」的错位。
 */
function payload() {
  const text = (draft.value.text || '').trim();
  const shot = shotData.value;
  const shown = draft.value.voice || null;
  let voice = shown;
  if (shown && !voiceTouched.value && shot) {
    const resolved = shot.recommended_voice || shot.character_default_voice || '';
    if (shown === resolved) voice = null;
  }
  const body = {
    voice,
    rate: draft.value.rate || null,
    pitch: draft.value.pitch || null,
    volume: draft.value.volume || null,
    text: text || null,
  };
  // 不发送 degradations/notes：后端 VoiceGenerateRequest 只声明
  // text/voice/rate/pitch/volume，FastAPI 会**静默忽略**未声明字段。
  // 上一版把降级说明塞进 body.notes，界面上却宣称「已冻结进任务快照」——
  // 请求被丢弃而文案照旧宣称成功，属于虚假承诺。降级说明改为在
  // generate() 的回执里如实标注「仅面板提示，未写入任务快照」。
  return body;
}

async function preview() {
  const text = resolveShotPreviewText(shotForLines.value, draft.value.text);
  if (!props.shotId || !text) return;
  previewing.value = true;
  error.value = '';
  notice.value = '';
  releasePreview();
  try {
    // 纯旁白镜头 dialogue 为空：回退传逐行拼接文本，避免后端 preview_text 只读 dialogue 报 400。
    const result = await api.previewVoice(props.shotId, { ...payload(), text });
    previewUrl.value = result.url;
    previewVoice.value = result.voice;
    notice.value = `试听已生成（${result.voice || '默认声音'}），不使用分镜版本号，也不会写入历史。`;
    previewAudio = new Audio(result.url);
    try {
      await previewAudio.play();
    } catch {
      // 浏览器可能阻止自动播放：音频控件仍然可用，不算失败
    }
  } catch (e) {
    error.value = e.message;
  } finally {
    previewing.value = false;
  }
}

async function generate({ regenerate = false } = {}) {
  if (!props.shotId) return;
  busy.value = true;
  error.value = '';
  notice.value = '';
  syncPreview.value = null;
  try {
    const fn = regenerate ? api.regenerateVoice : api.generateVoice;
    const body = payload();
    const job = await fn(props.shotId, body);
    const degradations = collectLineDegradations();
    if (degradations.length) {
      // 措辞纪律：后端目前不接收 notes，这里只能说「本次生成含 N 条降级说明」，
      // 绝不宣称「已冻结进任务快照 / 交付物」。
      notice.value = `本次生成含 ${degradations.length} 条降级说明（说话人无角色档案等），仅面板提示，未写入任务快照：${degradations.join('；')}。`;
    }
    notice.value += (notice.value ? ' ' : '') + (regenerate
      ? `已提交新版本配音任务（${job.voice || '默认声音'}），历史版本会完整保留。`
      : `已提交配音任务（${job.voice || '默认声音'}），正在后台合成。`);
    await loadShot(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

async function generateEpisode() {
  busy.value = true;
  error.value = '';
  notice.value = '';
  try {
    const episodeId = shotData.value?.episode_id;
    if (!episodeId) {
      throw new Error('未取到剧集信息，请刷新后重试');
    }
    const result = await api.generateEpisodeVoices(episodeId, payload());
    notice.value = `整集配音：已排队 ${result.created.length} 个镜头，跳过 ${result.skipped.length} 个。`;
    await loadShot(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

async function selectVersion(voice) {
  busy.value = true;
  error.value = '';
  try {
    await api.selectVoice(voice.id);
    notice.value = `已把版本 ${voice.version} 设为该镜头的最终配音。`;
    syncPreview.value = null;
    await loadShot(true);
    await loadTiming();
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

async function cancelJob() {
  if (!activeJob.value) return;
  busy.value = true;
  try {
    await api.cancelVoiceJob(activeJob.value.id);
    notice.value = '已请求停止配音，进行中的合成会尽快中断。';
    await loadShot(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

async function retryJob() {
  const job = failedJob.value || activeJob.value;
  if (!job) return;
  busy.value = true;
  error.value = '';
  try {
    await api.retryVoiceJob(job.id);
    notice.value = '已重新排队，冻结参数保持不变。';
    await loadShot(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

// ------------------------------------------------ 配音时长 → 镜头时长同步

/** 第一步：只预览「将会改成多少」，不写库。 */
async function previewSync() {
  if (!props.shotId) return;
  syncBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    syncPreview.value = await api.syncShotVoiceDuration(props.shotId, false);
  } catch (e) {
    syncPreview.value = null;
    error.value = e.message;
  } finally {
    syncBusy.value = false;
  }
}

/** 第二步：用户显式确认后才真正写回 ``Shot.duration``。 */
async function applySync() {
  if (!props.shotId) return;
  syncBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    const result = await api.syncShotVoiceDuration(props.shotId, true);
    syncPreview.value = result;
    if (result.applied) {
      notice.value =
        `镜头 ${props.shotIndex} 时长已按配音同步：${result.previous_duration} 秒 → ${result.new_duration} 秒。` +
        (result.marked_outdated
          ? '该镜头已有图片/视频产物，已标记为「下游需复核」。'
          : '');
    } else if (result.skipped_reason) {
      notice.value = result.skipped_reason;
    }
    await Promise.all([loadShot(true), loadTiming()]);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    syncBusy.value = false;
  }
}

function dismissSyncPreview() {
  syncPreview.value = null;
}

/** 一次性刷新配音版本、实测时长与音效命中（外部上传音效后必须能就地看到结果）。 */
async function refreshAll() {
  syncPreview.value = null;
  await Promise.all([loadShot(), loadTiming(), loadSfxResolution()]);
}

/**
 * 刷新按钮的禁用条件：**正在刷新**也算不可用。
 *
 * 为什么不能只绑 loading/timingLoading：面板挂载前或有镜头但尚未发起请求时
 * 三者都是 false，按钮可点却无事可做——那正是「死按钮」的定义。
 */
const refreshDisabled = computed(
  () => loading.value || timingLoading.value || sfxLoading.value || !props.shotId
);

watch(
  () => props.shotId,
  () => {
    releasePreview();
    syncedDialogue = props.dialogue;
    shotData.value = null;
    timing.value = null;
    timingError.value = '';
    syncPreview.value = null;
    memoryVoice.value = '';
    voiceTouched.value = false;
    draft.value.text = '';
    notice.value = '';
    error.value = '';
    // T18 返工③：切换镜头必须**先清空**上一镜的音效命中结果再重载。
    // 只加 refreshAll() 而不管这个 watch 时，切镜后会残留上一镜的 sfxItems /
    // missing 计数 / 试听播放态 —— 明明新镜头没有音效，界面却在喊「2 个待处理」，
    // 甚至把上一镜的 audio 元素挂在新镜头上（点了播别人的音效）。
    sfxResolution.value = normalizeSfxResolution(null);
    sfxError.value = '';
    sfxAudioError.value = '';
    // 上传回执只属于「刚才那一镜」：切镜时必须清空，否则会挂在新镜头上误导用户。
    // 注意它**只能**在这里（镜头真的变了）与重新选文件时清空，刷新/重载路径一律不动，
    // 否则上传成功后的 loadShot / emit('refresh') 会把回执静默丢弃。
    setSfxUploadNotice('');
    resetSfxUploadDraft();
    playingSfxTag.value = '';
    sfxPickerOpen.value = false;
    sfxAssets.value = [];
    sfxAssetsError.value = '';
    releaseLinePreview();
    loadShot();
    loadTiming();
    loadSfxResolution();
  }
);

/**
 * 父级（步骤 1 / 步骤 2 的抽屉）改了这一镜的台词后，本面板必须立刻对齐。
 *
 * 为什么需要：面板会在挂载时读一次 :shot-id 对应的台词快照并放进 ``dialogue``，
 * 若不在父级数据变化时同步，作者在抽屉里看到的仍是**旧台词**，接着点「生成」
 * 就会用旧台词配音——产物与界面显示不一致，且没有任何报错可追。
 *
 * 安全边界：
 *   1. 用户已经在「台词」输入框里手写的内容（``draft.text``）**绝不覆盖**；
 *   2. 只有 ``shotId`` 未变（同一条镜头被刷新）时才同步，切镜头仍由上面的 watch 负责；
 *   3. 同时重取一次后端快照，让占位文案（default_text）与实测陈述保持最新。
 */
let syncedDialogue = props.dialogue;
watch(
  () => [props.shotId, props.dialogue],
  ([shotId, nextDialogue]) => {
    if (unmounted) return;
    if (shotId !== props.shotId) return; // 切镜头由 shotId 的 watch 统一复位
    if (nextDialogue === syncedDialogue) return;
    syncedDialogue = nextDialogue;
    if (draft.value.text) return; // 手写台词优先，不能因为刷新而丢
    loadShot(true);
  }
);

onMounted(async () => {
  await Promise.all([loadConfig(), loadVoices()]);
  if (unmounted) return;
  await Promise.all([loadShot(), loadTiming()]);
  if (unmounted) return;
  // 只有存在进行中任务时才轮询，避免无意义请求；任务结束后自动停止并通知父级同步状态
  timer = setInterval(async () => {
    if (unmounted || pollInFlight) return;
    const wasActive = api.isJobActive(activeJob.value) || api.isJobActive(lastJob.value);
    if (!wasActive) return;
    const shotId = props.shotId;
    if (!shotId) return;
    const beforeId =
      activeJob.value?.id || (api.isJobActive(lastJob.value) ? lastJob.value?.id : '') || '';
    pollInFlight = true;
    try {
      const ok = await loadShot(true);
      if (unmounted || !ok || shotId !== props.shotId) return;
      await loadTiming();
      if (unmounted || shotId !== props.shotId) return;
      const stillActive = api.isJobActive(activeJob.value) || api.isJobActive(lastJob.value);
      const afterId =
        activeJob.value?.id || (api.isJobActive(lastJob.value) ? lastJob.value?.id : '') || '';
      if (!stillActive || (beforeId && afterId !== beforeId)) {
        emit('refresh');
      }
    } finally {
      pollInFlight = false;
    }
  }, 2500);
});

onBeforeUnmount(() => {
  unmounted = true;
  if (timer !== null) {
    clearInterval(timer);
    timer = null;
  }
  releasePreview();
  // T18 泄漏修复：逐行试听的 Blob URL 此前只在成功回调里释放，
  // 面板卸载后整段音频仍被浏览器引用（切镜头多次即堆积）。
  releaseLinePreview();
});
</script>

<template>
  <section class="voice-panel">
    <header class="voice-heading">
      <div>
        <span>EDGE-TTS · 中文配音</span>
        <h3>镜头 {{ shotIndex }} 配音</h3>
        <p>
          按剧本台词生成 MP3。参数在提交时冻结为快照，排队期间修改剧本不会影响本次结果；
          重新生成只追加版本，已选定稿不会被覆盖。
        </p>
      </div>
      <div class="voice-heading-actions">
        <!--
          T12：嵌入「步骤 2 单镜精调」抽屉时，整集批量配音由整集工作台统一提供，
          这里可通过 showEpisodeBatchButton=false 隐藏，避免同一屏两个「整集配音」入口。
        -->
        <button
          v-if="showEpisodeBatchButton"
          class="btn secondary"
          :disabled="busy || !hasDialogue"
          @click="generateEpisode"
        >
          整集配音
        </button>
        <!--
          T18：前置条件改用逐行口径 canGenerateLinesVoice（旁白行也算可合成，
          旧镜头仅 dialogue 时也会回落派生），不再只看 dialogue 展示字段。
        -->
        <button
          class="btn primary"
          :disabled="busy || !canGenerateLines || !!activeJob || lineDraftDirty"
          :title="
            !canGenerateLines
              ? '该镜没有可配音的台词或旁白'
              : activeJob
                ? '该镜已有配音任务进行中'
                : lineDraftDirty
                  ? '有未保存的台词修改，请先保存台词'
                  : '按冻结的台词行生成配音'
          "
          @click="generate()"
        >
          {{ versions.length ? '生成新版本' : '生成配音' }}
        </button>
        <!-- 无前置条件：无台词镜头也需要它回到步骤 1 补对白，因此不是死按钮 -->
        <button
          v-if="showBackToShotButton"
          class="btn ghost"
          title="跳回步骤 1 编辑该镜头的画面、对白与资产关联"
          @click="emit('edit-shot', props.shotId)"
        >
          编辑该镜分镜
        </button>
      </div>
    </header>

    <p v-if="voiceList?.degraded" class="voice-warn">
      {{ voiceList.notice }}（当前展示的是内置中文声音清单，非实时结果）
    </p>
    <p v-if="!canGenerateLines" class="voice-warn">
      该镜头还没有可配音的台词或旁白，请先在「分镜制作」里填写对白或旁白。
      <template v-if="showBackToShotButton">
        <button class="btn ghost small voice-warn-action" @click="emit('edit-shot', props.shotId)">
          编辑该镜分镜
        </button>
      </template>
    </p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="voice-notice">{{ notice }}</p>

    <!-- ============ 配音时长 ↔ 镜头时长（T4 核心卡片） ============ -->
    <div class="voice-timing" :class="{ needs: timing?.needs_sync }">
      <div class="vt-head">
        <strong>配音时长 ↔ 镜头时长</strong>
        <span v-if="timingLoading" class="vt-hint">读取实测时长…</span>
        <span v-else-if="timingError" class="vt-hint error-text">{{ timingError }}</span>
        <span v-else-if="timing?.voice_fell_back" class="vt-badge warn">
          参与计算的是最新版本（未定稿）
        </span>
        <span v-else-if="timing?.voice_is_selected" class="vt-badge ok">使用已定稿配音</span>
      </div>

      <div class="vt-grid">
        <div class="vt-cell">
          <span>当前镜头时长</span>
          <strong>{{ num(timing?.shot_duration, 0) }} 秒</strong>
        </div>
        <div class="vt-cell">
          <span>配音实测时长</span>
          <strong>{{ num(timing?.voice_duration) }} 秒</strong>
        </div>
        <div class="vt-cell">
          <span>建议镜头时长</span>
          <strong class="accent">
            {{ num(timing?.suggested_shot_duration, 0) }} 秒
            <em v-if="timing?.suggested_duration != null">
              （{{ num(timing?.voice_duration) }} + 尾部停顿
              {{ num(timing?.voice_tail_padding) }} 秒）
            </em>
          </strong>
        </div>
        <div class="vt-cell">
          <span>差值（建议 − 当前）</span>
          <strong :class="deltaHint?.tone">
            {{
              timing?.duration_delta == null
                ? '—'
                : `${timing.duration_delta > 0 ? '+' : ''}${num(timing.duration_delta)} 秒`
            }}
          </strong>
        </div>
      </div>

      <p v-if="deltaHint" class="vt-hint" :class="deltaHint.tone">{{ deltaHint.text }}</p>
      <p v-else-if="timing?.notice" class="vt-hint">{{ timing.notice }}</p>

      <p v-if="hasDownstream && timing?.needs_sync" class="vt-hint warn">
        该镜头已有图片/视频产物：同步时长后会把镜头标记为「下游需复核」，
        已有产物不会被删除或覆盖，需要你重新确认画面。
      </p>

      <!-- 预览结果：先给确切数字，再由作者点确认 -->
      <div v-if="syncPreview" class="vt-preview">
        <template v-if="canApplySync">
          <span>
            确认把镜头 {{ syncPreview.shot_index }} 时长从
            <strong>{{ syncPreview.previous_duration }} 秒</strong> 改为
            <strong>{{ syncPreview.new_duration }} 秒</strong>？
          </span>
          <div class="vt-preview-actions">
            <button class="btn primary small" :disabled="syncBusy" @click="applySync">
              {{ syncBusy ? '写入中…' : '确认写入' }}
            </button>
            <button class="btn ghost small" :disabled="syncBusy" @click="dismissSyncPreview">
              取消
            </button>
          </div>
        </template>
        <template v-else>
          <span>{{ syncPreview.skipped_reason || '无需同步' }}</span>
          <button class="btn ghost small" @click="dismissSyncPreview">关闭</button>
        </template>
      </div>

      <div class="vt-actions">
        <button
          class="btn secondary"
          :disabled="syncBusy || timing?.needs_sync !== true"
          @click="previewSync"
        >
          {{ syncBusy ? '核对中…' : '按配音时长同步镜头时长' }}
        </button>
        <button class="btn ghost" :disabled="syncBusy || timingLoading" @click="loadTiming">
          {{ timingLoading ? '实测中…' : '重新实测时长' }}
        </button>
        <span class="vt-hint">
          时长由 ffprobe 实测；没有配音或探测失败时显示「—」，绝不按字数估算。
        </span>
      </div>
    </div>

    <div class="voice-form">
      <label>
        声音
        <select :value="draft.voice" :disabled="busy" @change="onVoiceChange">
          <option v-for="v in voices" :key="v.name" :value="v.name">
            {{ v.display_name }}（{{ v.name }}）
          </option>
          <!-- 角色档案里的音色可能不在当前清单里（离线/自定义），必须如实列出 -->
          <option v-if="draft.voice && !voices.some((v) => v.name === draft.voice)" :value="draft.voice">
            {{ draft.voice }}（不在当前声音清单中）
          </option>
        </select>
        <small class="voice-source">{{ voiceSourceLabel }}</small>
      </label>
      <label>
        语速
        <input v-model="draft.rate" placeholder="+0%" :disabled="busy" />
      </label>
      <label>
        音调
        <input v-model="draft.pitch" placeholder="+0Hz" :disabled="busy" />
      </label>
      <label>
        音量
        <input v-model="draft.volume" placeholder="+0%" :disabled="busy" />
      </label>
      <label class="voice-text">
        台词（留空则使用分镜对白）
        <textarea
          v-model="draft.text"
          :placeholder="shotData?.default_text || dialogue || '该镜头没有对白'"
          rows="3"
          :disabled="busy"
        ></textarea>
      </label>
    </div>

    <div class="voice-voicebar">
      <template v-if="shotData?.character_id">
        <span class="voice-hint">
          说话人角色：<strong>{{ characterName || '未命名角色' }}</strong>
          <template v-if="characterDefaultVoice">
            · 档案默认音色 {{ characterDefaultVoice }}
          </template>
          <template v-else>· 档案未指定默认音色（当前用全局默认）</template>
        </span>
        <button
          class="btn ghost small"
          :disabled="busy || !canSaveCharacterVoice"
          @click="saveCharacterVoice"
        >
          {{ canSaveCharacterVoice ? '保存为角色默认音色' : '已是角色默认音色' }}
        </button>
        <button
          v-if="canClearMemory"
          class="btn ghost small"
          :disabled="busy"
          @click="forgetMemory"
        >
          清除本机记忆（{{ memoryVoice }}）
        </button>
      </template>
      <span v-else class="voice-hint">
        {{ shotData?.voice_notice || '未能从台词唯一确定说话人角色，将使用全局默认音色。' }}
      </span>
    </div>

    <!-- ================= 逐行台词与旁白（T18） ================= -->
    <div class="voice-lines">
      <div class="vl-head">
        <strong>逐行台词 / 旁白</strong>
        <span v-if="!linesNotice" class="vl-hint">
          {{ shotLines.length }} 行 · {{ shotLines.filter((l) => l.synthesizable).length }} 行可合成
        </span>
      </div>

      <p v-if="linesNotice" class="voice-notice">{{ linesNotice }}</p>

      <!--
        逐行生成进度（真实状态，不伪造百分比）：lineState 只认后端返回的行计划
        与任务状态；进行中时明确说明「无逐行进度」，绝不用插值哄人。
      -->
      <p v-if="lineState.total" class="vl-hint">
        逐行配音：{{ lineState.done }}/{{ lineState.total }} 行
        <template v-if="lineState.allDone"> · 最近一次逐行合成都已完成</template>
        <template v-else-if="lineState.failed">
          · {{ lineState.status === 'cancelled' ? '已取消' : '合成失败' }}，{{ lineState.failedLines }} 行未出音频（失败原因见上方任务状态）
        </template>
        <template v-else-if="lineState.status === 'running' || lineState.status === 'pending'">
          · 进行中（逐行合成没有可靠的行内进度，完成后才会计数）
        </template>
        <template v-else-if="lineState.pending"> · {{ lineState.pending }} 行待生成</template>
      </p>
      <p v-if="linePlan.some((row) => row.fallbackReason)" class="voice-warn">
        逐行音色显式降级：
        <span v-for="row in linePlan.filter((item) => item.fallbackReason)" :key="`fb-${row.sourceIndex}`" class="vs-degraded">
          第 {{ row.sourceIndex }} 行 · {{ row.fallbackReason }}
        </span>
      </p>
      <p v-if="!canEditLines" class="vl-hint">
        当前为只读展示：缺少项目信息，行编辑不会保存。请先在上方选择项目，或从「步骤 2 · 角色配音」进入本面板。
      </p>
      <p v-if="lineDraftDirty" class="voice-warn">
        有未保存的台词修改。保存后才能按新台词生成配音（避免生成用旧行）。
        <button class="btn secondary small" :disabled="!canEditLines || !!linesBusy" @click="saveLines">
          {{ linesBusy === 'save' ? '保存中…' : '保存台词' }}
        </button>
        <button class="btn ghost small" :disabled="!!linesBusy" @click="resetLineEdits">放弃修改</button>
      </p>

      <p v-if="charactersError" class="vl-hint">
        {{ charactersError }}（说话人下拉仅有镜头角色，降级判定已暂停）
      </p>

      <div v-for="line in shotLines" :key="line.id" class="vl-line">
        <div class="vl-line-head">
          <span class="vl-badge" :class="`t-${line.type}`">{{ line.badge }}</span>
          <select
            class="vl-select"
            :value="line.character || ''"
            aria-label="说话人"
            :disabled="!canEditLines"
            @change="onLineSpeaker(line.id, $event.target.value)"
          >
            <option value="">（无说话人 · 旁白）</option>
            <option v-for="name in characterNameList" :key="name" :value="name">{{ name }}</option>
            <option v-if="line.character && !characterNameList.includes(line.character)" :value="line.character">
              {{ line.character }}（档案缺失）
            </option>
          </select>
          <select
            class="vl-select"
            :value="line.type"
            aria-label="行类型"
            :disabled="!canEditLines"
            @change="onLineType(line.id, $event.target.value)"
          >
            <option value="dialogue">对白</option>
            <option value="narration">旁白 / 内心独白</option>
          </select>
          <span v-if="line.characterMissing" class="vl-badge warn">降级：说话人无角色档案</span>
          <!--
            「去补角色档案」必须是**真实入口**：父级注入站内路由时渲染真正的链接，
            父级监听了事件时由父级跳转，两者都没有时按钮降级为「就地说明补建路径」
            （降级原因由行内徽章常驻展示，不宣称已冻结进任务快照），绝不伪称跳转
            （也不给本机调试命令）。
          -->
          <a
            v-if="line.characterMissing && characterEntryHref"
            class="btn ghost small"
            :href="characterEntryHref"
            v-bind="guideActionAttrs('go-characters')"
            title="前往资产阶段补建该说话人的角色档案"
            @click="goCharacters"
          >去补角色档案</a>
          <button
            v-else-if="line.characterMissing"
            class="btn ghost small"
            v-bind="guideActionAttrs('go-characters')"
            :disabled="!guideStates['go-characters'].enabled"
            @click="goCharacters"
          >去补角色档案</button>
        </div>

        <textarea
          class="vl-text"
          rows="2"
          :value="line.text"
          :disabled="!canEditLines"
          :placeholder="line.type === 'narration' ? '输入旁白或内心独白…' : '输入台词…'"
          @input="onLineText(line.id, $event.target.value)"
        ></textarea>

        <div class="vl-line-foot">
          <label class="vl-field">
            <span>{{ line.type === 'narration' && !line.character ? '旁白音色' : '本行音色' }}</span>
            <select
              class="vl-select"
              :value="line.voice || ''"
              :disabled="!canEditLines"
              @change="onLineVoice(line.id, $event.target.value)"
            >
              <option value="">
                {{
                  linePlanBySource.get(line.index)?.voice
                    ? `跟随默认（${linePlanBySource.get(line.index).voice}）`
                    : line.type === 'narration' && !line.character
                      ? '未指定（跟随旁白/全局默认）'
                      : '未指定（跟随角色默认音色）'
                }}
              </option>
              <option v-for="v in voiceSelectOptions" :key="v.id" :value="v.id">{{ v.name }}</option>
            </select>
          </label>
          <button
            class="btn ghost small"
            :disabled="!effectiveLineVoice(line) || !line.synthesizable || linePreviewingId === line.id || !!activeJob"
            :title="
              !effectiveLineVoice(line)
                ? '该行暂无可试听的音色'
                : !line.synthesizable
                  ? '空行无法试听'
                  : activeJob
                    ? '配音任务进行中，暂不能试听'
                    : line.voice
                      ? '试听本行指定音色'
                      : '试听当前生效的默认音色（不修改本行设置）'
            "
            @click="previewLineVoice(line)"
          >
            {{ linePreviewingId === line.id ? '合成中…' : '试听音色' }}
          </button>
          <span v-if="!line.voice" class="vl-hint">{{ line.voiceText }}</span>
          <span v-if="line.fallback_reason" class="vl-fallback">降级原因：{{ line.fallback_reason }}</span>
          <!--
            后端实时逐行音色计划（line_plan）：未指定行内音色时告诉作者「实际会用
            哪个声音、为什么」，已生成时补上该行的实测时长。前端不自己推算。
          -->
          <template v-if="linePlanBySource.get(line.index)">
            <span class="vl-hint">
              实际音色：{{ linePlanBySource.get(line.index).voice || '未知' }}
              <template v-if="linePlanBySource.get(line.index).voiceSource === 'character'">（角色默认）</template>
              <template v-else-if="linePlanBySource.get(line.index).voiceSource === 'narrator'">（旁白配置）</template>
              <template v-else-if="linePlanBySource.get(line.index).voiceSource === 'global'">（全局默认）</template>
              <template v-else-if="linePlanBySource.get(line.index).voiceSource === 'line'">（本行指定）</template>
            </span>
            <span v-if="linePlanBySource.get(line.index).measured" class="vl-hint">
              实测 {{ num(linePlanBySource.get(line.index).duration) }} 秒
            </span>
          </template>
          <span v-if="line.derived" class="vl-hint">由旧版 dialogue 派生，保存后转为逐行</span>
        </div>
      </div>

      <!-- 空状态必须同时确认无音效标签，否则文案「没有…音效」会撒谎 -->
      <p v-if="isSilentLinesShot" class="vl-empty">
        该镜为纯画面镜头：没有台词、旁白与音效，可直接生成画面；需要配音时请回到分镜编辑补写台词。
      </p>
      <p v-else-if="!shotLines.length" class="vl-empty">
        该镜没有台词与旁白，但带 {{ sfxTags.length }} 个音效标签（见下方音效区）；需要配音时请回到分镜编辑补写台词。
      </p>

      <audio
        v-if="linePreviewUrl"
        :src="linePreviewUrl"
        controls
        autoplay
        class="vl-audio"
        @ended="releaseLinePreview"
        @error="releaseLinePreview"
      ></audio>
    </div>

    <!-- ================= 音效标签与试听（T18） ================= -->
    <div class="voice-sfx">
      <div class="vs-head">
        <strong>音效</strong>
        <span v-if="sfxLoading" class="vl-hint">解析中…</span>
        <span v-else-if="!sfxError && sfxTags.length" class="vl-hint">
          {{ sfxResolution.resolvedCount }}/{{ sfxTags.length }} 命中
          <template v-if="sfxProblemCount"> · {{ sfxProblemCount }} 个待处理</template>
        </span>
        <span v-else-if="!sfxError" class="vl-hint">该镜没有音效标签</span>
      </div>

      <p v-if="sfxError" class="error">音效解析失败：{{ sfxError }}</p>

      <!--
        上传回执（独立 ref）：上传成功后的 loadShot / emit('refresh') 会清空 notice，
        放在这里并绑定 sfxUploadNotice，保证刷新过程不会把结果静默吞掉。
      -->
      <p v-if="sfxUploadNotice" class="voice-notice" data-role="sfx-upload-notice">
        <span>{{ sfxUploadNotice }}</span>
        <button class="btn ghost small vl-notice-dismiss" @click="setSfxUploadNotice('')">
          知道了
        </button>
      </p>

      <ul v-if="sfxTags.length" class="vs-chips">
        <li v-for="item in sfxItems" :key="item.tag" class="vs-chip" :class="item.resolved ? 'ok' : 'warn'">
          <span class="vs-tag">{{ item.tag }}</span>
          <span class="vs-state">{{ item.label }}</span>
          <button
            v-if="item.resolved && item.assetId"
            class="btn ghost small"
            @click="toggleSfxPlay(item)"
          >{{ playingSfxTag === item.tag ? '停止' : '试听' }}</button>
          <button
            v-else
            class="btn ghost small"
            v-bind="guideActionAttrs('go-sfx-upload')"
            :disabled="!guideStates['go-sfx-upload'].enabled || sfxUploading"
            :title="item.message ? `${item.message}；点击上传该标签对应的音效` : `上传「${item.tag}」对应的音效`"
            @click="goSfxUpload(item.tag)"
          >{{ sfxUploading && sfxUploadFocusTag === item.tag ? '上传中…' : '上传音效' }}</button>
          <button
            class="btn ghost small"
            :disabled="!canEditLines || !!linesBusy"
            :title="canEditLines ? '移除该音效标签' : '当前为只读展示，无法移除标签'"
            @click="removeSfxTag(item.tag)"
          >移除</button>
        </li>
      </ul>

      <p v-if="sfxResolution.degradedItems.length" class="voice-warn">
        未命中音效库的标签：
        <span v-for="item in sfxResolution.degradedItems" :key="`d-${item.tag}`" class="vs-degraded">
          {{ item.tag }}（{{ item.message || item.label }}）
        </span>
        <button
          class="btn ghost small"
          v-bind="guideActionAttrs('go-sfx-upload')"
          :disabled="!guideStates['go-sfx-upload'].enabled || sfxUploading"
          @click="goSfxUpload"
        >{{ sfxUploading ? '上传中…' : '去上传音效' }}</button>
      </p>

      <audio
        v-for="item in sfxItems.filter((row) => playingSfxTag === row.tag)"
        :key="`audio-${item.tag}`"
        :src="sfxAudioUrl(item.assetId)"
        controls
        autoplay
        class="vl-audio"
        @ended="playingSfxTag = ''"
        @error="onSfxAudioError(item)"
      ></audio>
      <p v-if="sfxAudioError" class="error">{{ sfxAudioError }}</p>

      <!--
        T18 真实上传入口：未命中标签时点「去上传音效」直接选文件上传，
        不再把用户领到一段命令行手册（更不能硬编码本机地址与端口）。
        accept 只放音频，上传成功即重载音效命中与音效库列表。
      -->
      <input
        ref="sfxUploadInput"
        class="vs-file"
        type="file"
        accept="audio/*"
        data-role="sfx-upload"
        aria-label="上传音效文件到项目音效库"
        @change="onSfxFileChange"
      />

      <!--
        上传前标签确认：一个音频文件只绑定它真实代表的标签，默认只勾选未命中项，
        绝不把整镜标签顺手塞给单个文件（否则雨声会同时顶掉雷声/关门声并显示假命中）。
      -->
      <div v-if="sfxPendingFile" class="vs-upload-confirm" data-role="sfx-upload-confirm">
        <div class="vs-upload-head">
          <strong>确认该音效对应的标签</strong>
          <span class="vl-hint">文件：{{ sfxPendingFile.name }}</span>
        </div>
        <p class="vl-hint">
          已默认勾选本镜未命中的标签；请只勾选这个音频真实代表的音效（已命中的其它标签不会自动绑定）。
        </p>
        <div class="vs-upload-options">
          <label v-for="tag in sfxTags" :key="`up-${tag}`" class="vs-upload-option">
            <input v-model="sfxUploadChecked" type="checkbox" :value="tag" :disabled="sfxUploading" />
            <span>{{ tag }}</span>
          </label>
          <label class="vs-upload-custom">
            <span>补充英文标签（可选）</span>
            <input
              v-model="sfxUploadCustomTag"
              type="text"
              placeholder="如 rain、door"
              maxlength="32"
              :disabled="sfxUploading"
            />
          </label>
        </div>
        <div class="vs-upload-actions">
          <button class="btn primary small" :disabled="sfxUploading" @click="confirmSfxUpload">
            {{ sfxUploading ? '上传中…' : '确认上传' }}
          </button>
          <button class="btn ghost small" :disabled="sfxUploading" @click="cancelSfxUpload">取消</button>
        </div>
      </div>

      <div class="vs-actions">
        <button
          class="btn secondary small"
          :disabled="!canEditLines || !!activeJob || !!linesBusy || (!sfxPickerOpen && !canAddSfxTag)"
          :title="
            !canEditLines
              ? '当前为只读展示，无法修改音效'
              : activeJob
                ? '配音任务进行中，暂不能改音效'
                : !sfxPickerOpen && !canAddSfxTag
                  ? `音效标签已达上限 ${lineContext.maxSfxTags} 个，请先移除不用的标签`
                  : '从项目音效库添加标签'
          "
          @click="toggleSfxPicker"
        >{{ sfxPickerOpen ? '收起音效库' : '从音效库添加' }}</button>
        <span class="vl-hint">{{ sfxTags.length }}/{{ lineContext.maxSfxTags }} 个标签</span>
      </div>

      <div v-if="sfxPickerOpen" class="vs-picker">
        <p v-if="sfxAssetsLoading" class="vl-hint">正在读取项目音效库…</p>
        <p v-else-if="sfxAssetsError" class="error">{{ sfxAssetsError }}</p>
        <template v-else-if="sfxAssetTags.length">
          <p class="vl-hint">点击标签加入本镜（最多 {{ lineContext.maxSfxTags }} 个）：</p>
          <div class="vs-picker-tags">
            <button
              v-for="tag in sfxAssetTags"
              :key="tag"
              class="btn ghost small"
              :disabled="sfxTags.includes(tag) || !!linesBusy"
              @click="addSfxTag(tag)"
            >{{ sfxTags.includes(tag) ? `✓ ${tag}` : `+ ${tag}` }}</button>
          </div>
        </template>
        <p v-else class="vl-hint">
          项目音效库里还没有带标签的音效。
          <button
            class="btn ghost small"
            v-bind="guideActionAttrs('go-sfx-upload')"
            :disabled="!guideStates['go-sfx-upload'].enabled || sfxUploading"
            @click="goSfxUpload"
          >{{ sfxUploading ? '上传中…' : '去上传音效' }}</button>
        </p>
      </div>
    </div>

    <div class="voice-actions">
      <button
        class="btn secondary"
        :disabled="previewing || busy || !canPreviewShot"
        :title="!canPreviewShot ? '请先填写台词、旁白或在上方输入试听文本' : '试听整段台词/旁白（不产生版本）'"
        @click="preview"
      >
        {{ previewing ? '试听合成中…' : '试听' }}
      </button>
      <button
        class="btn secondary"
        :disabled="busy || !canGenerateLines || !!activeJob || !versions.length"
        :title="!canGenerateLines ? '该镜没有可配音的台词或旁白' : activeJob ? '该镜已有配音任务进行中' : '按当前冻结的台词行新增一个配音版本'"
        @click="generate({ regenerate: true })"
      >
        重新生成（新增版本）
      </button>
      <button class="btn ghost" :disabled="refreshDisabled" @click="refreshAll">
        刷新状态
      </button>
      <span class="voice-hint">
        声音来自 {{ voiceList?.provider || config?.provider || 'edge-tts' }} ·
        当前共 {{ versions.length }} 个版本 · 合计 {{ num(totalDuration) }} 秒
      </span>
    </div>

    <div v-if="previewUrl" class="voice-preview">
      <div>
        <strong>试听片段</strong>
        <span>{{ previewVoice || '默认声音' }} · 不落库、不产生版本</span>
      </div>
      <audio :src="previewUrl" controls></audio>
      <button class="btn ghost" @click="releasePreview">关闭</button>
    </div>

    <!-- 进行中任务：只显示真实阶段文案，不渲染任何百分比进度条 -->
    <div v-if="activeJob" class="voice-job">
      <div class="voice-job-head">
        <span class="job-state">{{ STATUS_LABEL[activeJob.status] || activeJob.status }}</span>
        <strong>{{ activeJob.progress_message || '等待配音' }}</strong>
      </div>
      <p class="voice-hint">
        配音合成没有精确进度，这里显示的是后端真实阶段状态（不伪造百分比）。
      </p>
      <div class="voice-job-actions">
        <button class="btn ghost" :disabled="busy" @click="cancelJob">停止配音</button>
      </div>
    </div>

    <!-- 失败 / 已取消：给出真实原因 + 重新排队入口（由 last_job 驱动） -->
    <div v-else-if="failedJob" class="voice-job" :class="failedJob.status">
      <div class="voice-job-head">
        <span class="job-state" :class="failedJob.status">
          {{ STATUS_LABEL[failedJob.status] || failedJob.status }}
        </span>
        <strong>
          {{
            failedJob.status === 'cancelled'
              ? '该次配音已被停止，没有产生新版本'
              : '该次配音失败，已定稿版本保持不变'
          }}
        </strong>
      </div>
      <p v-if="failedJob.error_message" class="error">
        失败原因：{{ failedJob.error_message }}
      </p>
      <p class="voice-hint">
        重新排队会沿用本次冻结的参数快照（台词 / 声音 / 语速 / 音调 / 音量），
        完成后只新增版本，不会覆盖已选定的配音。
      </p>
      <div class="voice-job-actions">
        <button class="btn secondary" :disabled="busy" @click="retryJob">
          {{ busy ? '排队中…' : '重新排队' }}
        </button>
      </div>
    </div>
    <p v-else-if="shotData?.last_job_error" class="error">
      上次配音失败：{{ shotData.last_job_error }}
    </p>

    <div v-if="versions.length" class="voice-versions">
      <div class="voice-versions-head">
        <span>配音版本（只增不改）</span>
        <strong v-if="selectedVoice">当前选定：版本 {{ selectedVoice.version }}</strong>
      </div>
      <article
        v-for="voice in versions"
        :key="voice.id"
        class="voice-version"
        :class="{ selected: voice.id === selectedId }"
      >
        <div class="voice-version-info">
          <strong>版本 {{ voice.version }}</strong>
          <span v-if="voice.id === selectedId" class="badge">当前选定</span>
          <span>{{ voice.voice }}</span>
          <span>{{ voice.rate }} / {{ voice.pitch }} / {{ voice.volume }}</span>
          <span>
            {{ voice.duration ? `${voice.duration} 秒` : '时长未知' }}
          </span>
        </div>
        <p class="voice-version-text">{{ voice.text }}</p>
        <audio :src="api.voiceFileUrl(voice.id)" controls preload="none"></audio>
        <button
          class="btn secondary small"
          :disabled="busy || voice.id === selectedId"
          @click="selectVersion(voice)"
        >
          {{ voice.id === selectedId ? '已选定' : '设为最终配音' }}
        </button>
      </article>
    </div>
    <p v-else class="voice-empty">
      该镜头还没有配音版本。先试听确认声音，再生成正式版本。
    </p>
  </section>
</template>

<style scoped>
.voice-panel{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:20px;margin-top:14px}
.voice-heading{display:flex;justify-content:space-between;gap:18px;align-items:flex-start}
.voice-heading>div>span{font-size:10px;letter-spacing:1.2px;color:var(--accent);font-weight:700}
.voice-heading h3{font-size:18px;margin:5px 0 6px}
.voice-heading p{font-size:12px;color:var(--text-secondary);margin:0;line-height:1.7;max-width:640px}
.voice-heading-actions{display:flex;gap:8px;flex-shrink:0}

/* 配音时长 ↔ 镜头时长 */
.voice-timing{margin-top:14px;padding:14px;border:1px solid var(--border);border-radius:10px;background:var(--page)}
.voice-timing.needs{border-color:#eed9ac;background:#fffdf6}
.vt-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap}
.vt-head strong{font-size:13px}
.vt-badge{font-size:10px;padding:3px 9px;border-radius:99px;font-weight:600}
.vt-badge.ok{background:#e7f5ec;color:#28815a}
.vt-badge.warn{background:#fff3dd;color:#8a5a12}
.vt-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin-top:12px}
.vt-cell{display:flex;flex-direction:column;gap:4px;padding:10px 12px;background:var(--surface);border:1px solid var(--border-light);border-radius:8px}
.vt-cell span{font-size:10px;color:var(--text-tertiary);letter-spacing:.3px}
.vt-cell strong{font-size:15px;font-weight:650}
.vt-cell strong em{display:block;font-style:normal;font-size:10px;color:var(--text-tertiary);font-weight:400;margin-top:3px;line-height:1.5}
.vt-cell strong.accent{color:var(--accent)}
.vt-cell strong.warn{color:#a15d16}
.vt-cell strong.info{color:#3f4bb5}
.vt-cell strong.ok{color:#236a47}
.vt-hint{font-size:11px;color:var(--text-tertiary);line-height:1.7}
.vt-hint.warn{color:#8a5a12}
.vt-hint.ok{color:#236a47}
.vt-hint.info{color:#3f4bb5}
.vt-hint.error-text{color:#a23b35}
.vt-preview{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:11px;padding:10px 12px;background:var(--accent-soft);border-radius:8px;font-size:12px}
.vt-preview-actions{display:flex;gap:7px;margin-left:auto}
.vt-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:12px}

.voice-form{display:grid;grid-template-columns:2fr 1fr 1fr 1fr;gap:10px;margin-top:16px}
.voice-form label{font-size:11px;color:var(--text-secondary);display:block}
.voice-form select,.voice-form input{width:100%;margin-top:5px}
.voice-text{grid-column:1/-1}
.voice-text textarea{width:100%;margin-top:5px;font-size:12px;line-height:1.6}
.voice-source{display:block;margin-top:5px;font-size:10px;color:var(--text-tertiary);line-height:1.5}
.voice-voicebar{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px;padding:9px 12px;background:var(--page);border-radius:8px}
.voice-voicebar .voice-hint{flex:1;min-width:200px}
.voice-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:14px}
.voice-hint{font-size:11px;color:var(--text-tertiary)}
.voice-warn{background:#fff7e8;border:1px solid #eed9ac;color:#8a5a12;padding:10px 12px;border-radius:8px;font-size:12px;margin:14px 0 0}
.voice-warn-action{margin-left:8px;vertical-align:middle}
.voice-notice{background:#edf8f2;color:#236a47;padding:10px 12px;border-radius:8px;font-size:12px}
/* 上传回执：正文可换行、关闭按钮不挤压文案（小屏不溢出） */
.voice-sfx .voice-notice{display:flex;align-items:flex-start;gap:10px;margin:10px 0 0;word-break:break-word}
.voice-sfx .voice-notice>span{flex:1;min-width:0;line-height:1.5}
.voice-sfx .vl-notice-dismiss{flex:0 0 auto;white-space:nowrap}
.voice-preview{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:12px;padding:12px;background:var(--page);border-radius:9px}
.voice-preview>div{display:flex;flex-direction:column;gap:3px;font-size:12px}
.voice-preview span{font-size:11px;color:var(--text-tertiary)}
.voice-preview audio{flex:1;min-width:220px;height:34px}
.voice-job{margin-top:14px;padding:13px;border:1px solid var(--border);border-radius:9px;background:var(--page)}
.voice-job.failed{border-color:#f0cdc9;background:#fff8f7}
.voice-job.cancelled{background:#f7f8fa}
.voice-job-head{display:flex;align-items:center;gap:10px;font-size:13px}
.job-state{background:var(--accent-soft);color:var(--accent);padding:3px 9px;border-radius:99px;font-size:11px;font-weight:600}
.job-state.failed{background:#fdecea;color:#a23b35}
.job-state.cancelled{background:#eef0f4;color:#6b7280}
.voice-job-actions{display:flex;gap:8px;margin-top:10px}
.voice-versions{margin-top:18px;border-top:1px solid var(--border);padding-top:14px}
.voice-versions-head{display:flex;justify-content:space-between;font-size:12px;margin-bottom:10px}
.voice-versions-head strong{color:var(--accent)}
.voice-version{display:grid;grid-template-columns:1fr auto;gap:8px 14px;padding:12px;border:1px solid var(--border-light);border-radius:9px;margin-bottom:9px;align-items:center}
.voice-version.selected{border-color:var(--accent);background:var(--accent-soft)}
.voice-version-info{display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--text-secondary)}
.voice-version-info strong{font-size:12px;color:var(--text)}
.voice-version-info .badge{background:#e7f5ec;color:#28815a;padding:2px 8px;border-radius:99px;font-size:10px}
.voice-version-text{grid-column:1/-1;font-size:12px;color:var(--text-secondary);margin:0;line-height:1.6}
.voice-version audio{grid-column:1/2;height:32px;max-width:320px}
.voice-version .btn{justify-self:end}
.voice-empty{font-size:12px;color:var(--text-tertiary);margin-top:16px}
@media(max-width:820px){.voice-heading{flex-direction:column}.voice-heading-actions{width:100%}.voice-heading-actions .btn{flex:1}.voice-form{grid-template-columns:1fr 1fr}.vt-grid{grid-template-columns:1fr 1fr}.voice-version{grid-template-columns:1fr}.voice-version .btn{justify-self:start}}
/* ===== T18：逐行台词与音效 ===== */
.voice-lines,.voice-sfx{margin-top:14px;padding:14px;border:1px solid var(--border);border-radius:10px;background:var(--page);display:flex;flex-direction:column;gap:10px}
.vl-head,.vs-head{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}
.vl-head strong,.vs-head strong{font-size:13px}
.vl-hint{font-size:11px;color:var(--text-tertiary);line-height:1.6}
.vl-fallback{font-size:11px;color:#8a6316}
.vl-line{border:1px solid var(--border);border-radius:9px;padding:9px 10px;background:var(--surface);display:flex;flex-direction:column;gap:7px}
.vl-line-head{display:flex;align-items:center;gap:7px;flex-wrap:wrap}
.vl-line-foot{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.vl-field{display:flex;align-items:center;gap:6px;font-size:11px;color:var(--text-secondary)}
.vl-select{border:1px solid var(--border);border-radius:7px;padding:4px 6px;font-size:11px;background:var(--page);color:var(--text);max-width:200px}
.vl-text{width:100%;resize:vertical;border:1px solid var(--border);border-radius:7px;padding:7px 9px;font:inherit;font-size:13px;background:var(--page);color:var(--text)}
.vl-badge{font-size:11px;padding:2px 8px;border-radius:999px;border:1px solid var(--border);background:var(--surface);color:var(--text-secondary);white-space:nowrap}
.vl-badge.t-dialogue{color:var(--accent);border-color:var(--accent)}
.vl-badge.t-narration{color:#6a4fb3;border-color:#b9a6e6}
.vl-badge.warn{color:#8a6316;border-color:#d8b45c;background:rgba(196,148,42,.12)}
.vl-empty{margin:0;font-size:12px;color:var(--text-secondary);line-height:1.7}
.vl-audio{width:100%;max-width:360px;height:32px}
.vs-chips{list-style:none;margin:0;padding:0;display:flex;flex-wrap:wrap;gap:7px}
.vs-chip{display:flex;align-items:center;gap:6px;padding:4px 8px;border-radius:999px;border:1px solid var(--border);background:var(--surface);font-size:11px}
.vs-chip.ok{border-color:rgba(60,150,100,.45)}
.vs-chip.warn{border-color:#d8b45c;background:rgba(196,148,42,.1)}
.vs-tag{font-weight:600}
.vs-state{color:var(--text-tertiary)}
.vs-degraded{margin-right:6px}
.vs-actions{display:flex;gap:7px;flex-wrap:wrap}
/* 上传入口是隐藏的 file input：由「去上传音效」按钮触发，不占视觉空间。 */
.vs-file{display:none}
.vs-picker{border-top:1px dashed var(--border);padding-top:9px;display:flex;flex-direction:column;gap:7px}
.vs-picker-tags{display:flex;flex-wrap:wrap;gap:6px}
.vs-upload-confirm{border:1px solid var(--border);border-radius:9px;background:var(--surface);padding:11px 12px;display:flex;flex-direction:column;gap:8px}
.vs-upload-head{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;font-size:12px}
.vs-upload-head .vl-hint{word-break:break-all}
.vs-upload-confirm p{margin:0}
.vs-upload-options{display:flex;align-items:center;gap:8px 14px;flex-wrap:wrap}
.vs-upload-option{display:inline-flex;align-items:center;gap:5px;font-size:12px;color:var(--text);cursor:pointer}
.vs-upload-custom{display:flex;align-items:center;gap:7px;flex-wrap:wrap;font-size:11px;color:var(--text-secondary)}
.vs-upload-custom input{border:1px solid var(--border);border-radius:7px;padding:5px 8px;font-size:11px;background:var(--page);color:var(--text);min-width:140px;flex:1}
.vs-upload-actions{display:flex;gap:8px;flex-wrap:wrap}
</style>
