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
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';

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
});
const emit = defineEmits([
  'error',
  'refresh',
  // T12：跳回步骤 1 编辑该镜分镜（父级未监听时为无害 no-op）
  'edit-shot',
]);

const config = ref(null);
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
const previewUrl = ref('');
const previewVoice = ref('');
let previewAudio = null;
let timer = null;
let pollInFlight = false;
let unmounted = false;
let shotRequestSeq = 0;
let timingRequestSeq = 0;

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
  return {
    voice,
    rate: draft.value.rate || null,
    pitch: draft.value.pitch || null,
    volume: draft.value.volume || null,
    text: text || null,
  };
}

async function preview() {
  if (!props.shotId) return;
  previewing.value = true;
  error.value = '';
  notice.value = '';
  releasePreview();
  try {
    const result = await api.previewVoice(props.shotId, payload());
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
    const job = await fn(props.shotId, payload());
    notice.value = regenerate
      ? `已提交新版本配音任务（${job.voice || '默认声音'}），历史版本会完整保留。`
      : `已提交配音任务（${job.voice || '默认声音'}），正在后台合成。`;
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

/** 一次性刷新配音版本与实测时长，并作废可能已过期的同步预览。 */
async function refreshAll() {
  syncPreview.value = null;
  await Promise.all([loadShot(), loadTiming()]);
}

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
    loadShot();
    loadTiming();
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
        <button class="btn primary" :disabled="busy || !hasDialogue || !!activeJob" @click="generate()">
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
    <p v-if="!hasDialogue" class="voice-warn">
      该镜头还没有台词，请先在「分镜制作」里填写对白。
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

    <div class="voice-actions">
      <button class="btn secondary" :disabled="previewing || busy || !hasDialogue" @click="preview">
        {{ previewing ? '试听合成中…' : '试听' }}
      </button>
      <button
        class="btn secondary"
        :disabled="busy || !hasDialogue || !!activeJob || !versions.length"
        @click="generate({ regenerate: true })"
      >
        重新生成（新增版本）
      </button>
      <button class="btn ghost" :disabled="loading || timingLoading" @click="refreshAll">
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
</style>
