<script setup>
/**
 * 整集合成与导出（P2 · 本地 FFmpeg）。
 *
 * 数据来源全部是后端真实字段：
 *   GET  /export-config                  → {available, detail, defaults, subtitle_modes, subtitle_font_found}
 *   GET  /episodes/{id}/export/preflight → {ready, missing[], notes[], total_duration, shot_count, video_count, image_count, voice_count, ffmpeg, bgm}
 *   GET  /projects/{id}/audio-assets      → BGM 下拉框数据源（AudioAssetOut[]）
 *   POST /projects/{id}/audio-assets      → 上传 BGM（multipart，落盘 data/projects/<id>/audio）
 *   POST /episodes/{id}/export           → job（冻结快照后入队，立刻返回）
 *   GET  /episodes/{id}/exports          → {active_job, latest_job, exports[], export_count, latest_version}
 *   GET  /episode-export-jobs/{id}       → {status, progress, progress_message, error_message, export_id}
 *   POST /episode-export-jobs/{id}/cancel | /retry
 *   GET  /episode-exports/{id}/file | /subtitle
 *
 * 进度展示纪律（AGENTS.md §2.2「前端不得伪造进度百分比」）：
 *   - 整集导出的 ``progress`` 由 ffmpeg 的 ``-progress`` 真实 ``out_time`` 推算，
 *     是**真百分比** → 仅在 ``status === 'running' && progress > 0`` 时画进度条；
 *   - 「排队中 / 检查素材 / 校验成片」等阶段没有比例，只显示后端阶段文本，
 *     绝不按时间假装涨进度；
 *   - 降级说明（用定稿图片定格、字幕降级为软字幕、配音回退版本）如实展示。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
import { missingCounts, missingStatus, missingSummary } from './stages/voiceMix';

const props = defineProps({
  projectId: { type: String, required: true },
  episodeId: { type: String, default: '' },
  episodes: { type: Array, default: () => [] },
});
const emit = defineEmits(['error', 'refresh', 'select-episode']);

const capability = ref(null);
const preflight = ref(null);
const listing = ref(null);
const loading = ref(false);
const submitting = ref(false);
const busyId = ref('');
const error = ref('');
const notice = ref('');
const expandedPreflight = ref(false);
/**
 * 导出前缺配音清单（T6）：与导出前体检并排展示。
 * 导出允许继续（这是显式降级），但作者必须在按下导出前看到「哪些镜头会没声音」。
 */
const missing = ref(null);
const missingBusy = ref(false);
const fillBusy = ref(false);
const fillResult = ref(null);
let missingTimer = null;
// BGM 音频素材：列表由后端返回（asset_type=bgm，自动排除逐句配音）
const audioAssets = ref([]);
const audioLoading = ref(false);
const uploadingBgm = ref(false);
const bgmInput = ref(null);
const options = ref({
  subtitle_mode: 'burned',
  prefer_video: true,
  bgm_asset_id: '',
  // 留空表示「沿用 backend/.env 的默认音量」；填了才冻结进任务快照。
  bgm_volume: null,
  width: null,
  height: null,
  fps: null,
});
let timer = null;

const STATUS_LABEL = {
  pending: '排队中',
  running: '合成中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

const activeJob = computed(() => listing.value?.active_job || null);
const latestJob = computed(() => listing.value?.latest_job || null);
const exports = computed(() => listing.value?.exports || []);
/** 只有运行中且拿到真实 ffmpeg 百分比时才展示进度条。 */
const showRealProgress = computed(
  () => activeJob.value?.status === 'running' && (activeJob.value?.progress || 0) > 0
);
const ffmpegReady = computed(() => capability.value?.available === true);
/** 后端默认 BGM 音量（只用于展示与输入框占位，不在这里硬编码数值）。 */
const defaultBgmVolume = computed(() => capability.value?.defaults?.bgm_volume ?? null);
/** 本次导出真正会使用的音量：作者填了就用作者的，否则后端默认。 */
const effectiveBgmVolume = computed(() =>
  Number.isFinite(Number(options.value.bgm_volume)) && options.value.bgm_volume !== null
    ? Number(options.value.bgm_volume)
    : defaultBgmVolume.value
);
/** 最近一次成功完成的成片：用来在任务结束后给作者一个明确的完成回执。 */
const latestExport = computed(() => exports.value[0] || null);

/**
 * 完成回执里的显式降级说明（T6）。
 *
 * 后端把成片真相分成两处：``config``（冻结参数，如 bgm_asset_id）与
 * ``notes``（逐条降级说明，如「该镜头用定稿图定格」）。前端只做转达，
 * 绝不改写、也不隐藏——作者必须知道这一版成片到底掺了什么降级。
 */
const latestDegradations = computed(() => {
  const item = latestExport.value;
  if (!item) return [];
  const out = [];
  const config = item.config || {};
  const manifest = Array.isArray(item.shot_manifest) ? item.shot_manifest : [];
  // 真实字段是 ``source_kind``（'video' | 'image'），取自 build_manifest 的快照。
  // 写错成 ``seg.source`` 不会报错，只会让这条降级提示永远不出现（死 UI）。
  const frozen = manifest.filter((seg) => seg && seg.source_kind === 'image').length;
  const videos = manifest.filter((seg) => seg && seg.source_kind === 'video').length;
  if (frozen) {
    out.push(
      `${frozen} 个镜头没有动态视频，改用定稿图定格${videos ? `（其余 ${videos} 镜为视频）` : ''}`
    );
  }
  if (item.subtitle_mode === 'off') {
    out.push('本版未处理字幕，成片没有对白字幕');
  } else if (item.subtitle_mode === 'soft') {
    out.push('字幕以软字幕封装，播放器关闭字幕轨时看不到对白');
  }
  if (!config.bgm_asset_id) {
    out.push('本版未混入背景音乐');
  }
  return out;
});
/**
 * 「最近一次合成已完成」的回执。
 *
 * 为什么需要它：任务进行中时进度条与阶段文案挂在 ``activeJob`` 上，
 * 一旦变成 completed，``active_job`` 立刻为空、整块 UI 直接消失——
 * 作者只看到「什么都没了」，无法确认到底成功还是被取消。
 * 因此这里如实展示最近一次任务的结果与对应版本号（不伪造时间感）。
 */
const justFinished = computed(
  () => !activeJob.value && latestJob.value?.status === 'completed'
);
/** 选中了 BGM 但后端体检判定不可用（不存在 / 非音频 / 文件丢失）时的原因。 */
const bgmProblem = computed(() => {
  const bgm = preflight.value?.bgm;
  if (!options.value.bgm_asset_id) return '';
  return bgm && bgm.ok === false ? bgm.detail || '所选背景音乐不可用' : '';
});
const canExport = computed(
  () =>
    ffmpegReady.value &&
    preflight.value?.ready === true &&
    !bgmProblem.value &&
    !activeJob.value
);
/** 选了 BGM 但项目里已经没有这条素材（被删 / 换了项目）：必须提示重选。 */
const bgmMissing = computed(
  () =>
    Boolean(options.value.bgm_asset_id) &&
    !audioLoading.value &&
    !audioAssets.value.some((item) => item.id === options.value.bgm_asset_id)
);
const blocker = computed(() => {
  if (!ffmpegReady.value) {
    return capability.value?.detail || '未检测到本地 FFmpeg，无法合成整集成片';
  }
  if (!preflight.value) return '';
  if (preflight.value.missing?.length) {
    return `还有 ${preflight.value.missing.length} 个镜头缺少素材：${preflight.value.missing
      .map((m) => `镜头 ${m.shot_index}（${m.reason}）`)
      .join('；')}`;
  }
  if (bgmMissing.value) return '所选背景音乐已不在项目音频素材中，请重新选择或重新上传';
  if (bgmProblem.value) return bgmProblem.value;
  if (activeJob.value) {
    return `该集已有进行中的导出任务（${STATUS_LABEL[activeJob.value.status] || activeJob.value.status}），请等待完成或先停止`;
  }
  return '';
});

function fmtSize(bytes) {
  if (!bytes) return '未知大小';
  const mb = bytes / (1024 * 1024);
  return mb >= 1 ? `${mb.toFixed(1)} MB` : `${(bytes / 1024).toFixed(0)} KB`;
}

async function loadCapability() {
  try {
    capability.value = await api.exportConfig();
    if (!capability.value.subtitle_modes?.includes(options.value.subtitle_mode)) {
      options.value.subtitle_mode = capability.value.subtitle_modes?.[0] || 'burned';
    }
  } catch (e) {
    error.value = e.message;
  }
}

async function loadPreflight() {
  if (!props.episodeId) {
    preflight.value = null;
    return;
  }
  try {
    preflight.value = await api.exportPreflight(
      props.episodeId,
      options.value.prefer_video,
      options.value.bgm_asset_id
    );
  } catch (e) {
    preflight.value = null;
    error.value = e.message;
  }
}

async function load(silent = false) {
  if (!props.episodeId) {
    listing.value = null;
    return;
  }
  if (!silent) loading.value = true;
  try {
    listing.value = await api.listExports(props.episodeId);
    if (!silent) error.value = '';
  } catch (e) {
    if (!silent) {
      error.value = e.message;
      emit('error', e.message);
    }
  } finally {
    loading.value = false;
  }
}

async function refreshAll() {
  // 缺配音清单必须一起刷新：切集后若不同步，缺音卡会停上一集的结论（或被判成「空」）
  await Promise.all([
    loadCapability(),
    loadAudioAssets(),
    loadPreflight(),
    load(),
    loadMissingVoices(true),
  ]);
}

/** 缺配音清单：只读接口；失败必须明说「没查到」，不能假装配音完整。 */
async function loadMissingVoices(silent = false) {
  if (!props.episodeId) {
    missing.value = null;
    return;
  }
  if (!silent) missingBusy.value = true;
  try {
    missing.value = await api.missingVoices(props.episodeId);
    if (!silent) error.value = '';
  } catch (e) {
    missing.value = null;
    if (!silent) error.value = `缺配音清单读取失败：${e.message}`;
  } finally {
    missingBusy.value = false;
  }
}

const missingView = computed(() => missingSummary(missing.value));

/**
 * 兜底来源：导出前体检（``export/preflight``）本身就带 ``missing_voice`` /
 * ``voice_notice`` / ``missing_voice_fill``（T5 契约）。
 * 当独立的 ``/voices/missing`` 请求失败时，用它渲染已有结论——
 * 宁可展示「体检结论」，也绝不因为一次请求失败就冒出一句「配音完整」。
 */
const missingFallback = computed(() => {
  if (missing.value !== null) return null;
  // 计数口径统一走 missingCounts()：体检接口的键名是 missing_voice_count /
  // missing_voice_unmeasured_count，与独立清单接口完全不同，手写键名极易拼错。
  const { count, unmeasured } = missingCounts(preflight.value);
  const list = preflight.value?.missing_voice || [];
  if (!count && !unmeasured) return null;
  return {
    count,
    unmeasured,
    notice: preflight.value?.voice_notice || '',
    shots: list.map((item) => ({
      ...item,
      statusLabel: missingStatus(item?.status).label,
      tone: missingStatus(item?.status).tone,
      actionLabel: missingStatus(item?.status).action,
    })),
  };
});

/**
 * 按钮计数与禁用判断的唯一口径（T6）：
 * 独立清单接口失败时 ``missing.value`` 是 ``null``，此时体检兜底里其实已经有
 * 「缺了哪几镜」的结论。若仍用 ``missing.value`` 判断，就会出现
 * 「明明显示缺 2 镜，一键补配按钮却灰着」的死按钮——用这个合并口径修掉。
 */
const effectiveMissing = computed(() => (missing.value !== null ? missing.value : missingFallback.value));

/** 按钮上显示的缺音镜头数：与禁用判断同源，绝不出现「按钮写着 0 镜却在告警」。 */
const effectiveMissingCount = computed(() => {
  const source = effectiveMissing.value;
  return source ? Number(source.count ?? 0) : 0;
});

/**
 * 缺口是否需要在界面上高亮：缺人声或读不出时长都算。
 * 必须基于合并口径，否则「独立清单接口失败 + 体检已发现缺音」时卡片毫无警示色，
 * 作者会误以为一切正常。
 */
const needsVoiceAttention = computed(() => {
  const { count, unmeasured } = missingCounts(effectiveMissing.value);
  return count > 0 || unmeasured > 0;
});

/**
 * 是否仍有配音任务在进行：只看清单里**实时**的 ``active_job``。
 *
 * 这是「缺音清单还会自己变」的唯一可靠信号——后端每次都用
 * ``_active_job(db, shot.id)`` 现查数据库，任务结束后自然变回 ``null``，
 * 轮询因此会自我收敛、到点自动安静下来。
 *
 * 反面教材（别再加回来）：拿补配接口返回的 ``filled[].job_id`` 当轮询条件。
 * 那是**历史回执**——任务几秒前就跑完了，``fillResult`` 里仍留着 job_id，
 * 于是定时器在整个页面生命周期里每 5 秒空转发一次请求，还让作者以为
 * 系统仍在处理。读不出时长的 ``unmeasured`` 同理，是不会自愈的终态。
 */
const hasPendingVoiceJob = computed(() => {
  const source = effectiveMissing.value;
  const shots = Array.isArray(source?.shots) ? source.shots : [];
  return shots.some((item) => item && item.active_job);
});

const fillDisabledReason = computed(() => {
  if (fillBusy.value) return '正在补配，请等待本次结果返回';
  if (!effectiveMissing.value) {
    return '请先重新检查，确认哪些镜头缺配音';
  }
  // 注意：这里必须读 effectiveMissing，不能读 missingView——
  // 只有体检兜底时 missingView 是空的，会把「确实缺 2 镜」判成「没有缺音」而误禁用按钮。
  if (effectiveMissingCount.value === 0) {
    // 读不到「读不出时长」时不能说「本集没有会缺人声的镜头」——那是假宣告。
    return missingCounts(effectiveMissing.value).unmeasured > 0
      ? '这些镜头只是读不出时长，补配不会重复生成，请人工核对或重新生成'
      : '本集没有会缺人声的镜头';
  }
  if (effectiveMissing.value?.fill_available === false) {
    return '后端标记当前不可补配，请查看逐镜原因';
  }
  return '';
});

/** 一键补配：绝不静默继续导出，结果逐镜回显（成功/跳过/失败）。 */
async function fillMissingVoices() {
  if (!props.episodeId || fillDisabledReason.value) return;
  fillBusy.value = true;
  error.value = '';
  notice.value = '';
  fillResult.value = null;
  try {
    fillResult.value = await api.fillMissingVoices(props.episodeId);
    notice.value = fillResult.value.notice || '补配请求已提交。';
    // 补配改变了配音可用性，导出前体检结论已过期，必须一起刷新
    await Promise.all([loadMissingVoices(true), loadPreflight()]);
    emit('refresh');
  } catch (e) {
    error.value = `一键补配未成功：${e.message}`;
    await loadMissingVoices(true);
  } finally {
    fillBusy.value = false;
  }
}

/**
 * 逐镜补配（T6）：清单每一行都能立刻动手，而不是只显示「下一步：生成配音」。
 * 与「一键补配」同一套后端语义：``select`` 只定稿、``generate`` 才新建任务、
 * ``review`` 不重复生成（如实告知需人工核对）。
 */
async function fillOne(item) {
  if (!item || !props.episodeId || busyId.value) return;
  if (item.action === 'review') {
    notice.value = `镜头 ${item.shot_index} 已有定稿配音，只是读不出时长：补配不会重复生成，请人工核对或重新生成。`;
    return;
  }
  const guard = `fill:${item.shot_id}`;
  busyId.value = guard;
  error.value = '';
  notice.value = '';
  try {
    if (item.action === 'select') {
      if (!item.candidate_voice_id) {
        throw new Error('后端没有给出可定稿的候选版本，请重新检查后重试');
      }
      await api.selectVoice(item.candidate_voice_id);
      notice.value = `镜头 ${item.shot_index} 已把最新版本设为最终配音（历史版本保留）。`;
    } else {
      await api.generateVoice(item.shot_id, { voice: item.recommended_voice || null });
      notice.value = `镜头 ${item.shot_index} 已提交补配任务（${item.recommended_voice || '按角色默认音色'}），完成后请重新检查。`;
    }
    await Promise.all([loadMissingVoices(true), loadPreflight(), load(true)]);
    emit('refresh');
  } catch (e) {
    error.value = `镜头 ${item.shot_index} 补配未完成：${e.message}`;
    await loadMissingVoices(true);
  } finally {
    busyId.value = '';
  }
}

const fillView = computed(() => {
  if (!fillResult.value) return null;
  const byIndex = (a, b) => (a.shot_index || 0) - (b.shot_index || 0);
  return {
    notice: fillResult.value.notice || '',
    filled: [...(fillResult.value.filled || [])].sort(byIndex),
    skipped: [...(fillResult.value.skipped || [])].sort(byIndex),
    failed: [...(fillResult.value.failed || [])].sort(byIndex),
  };
});

async function loadAudioAssets() {
  if (!props.projectId) {
    audioAssets.value = [];
    return;
  }
  audioLoading.value = true;
  try {
    audioAssets.value = await api.listAudioAssets(props.projectId);
  } catch (e) {
    error.value = e.message;
  } finally {
    audioLoading.value = false;
  }
}

async function onBgmPicked(event) {
  const file = event.target?.files?.[0];
  if (!file) return;
  uploadingBgm.value = true;
  error.value = '';
  notice.value = '';
  try {
    const asset = await api.uploadAudioAsset(props.projectId, file);
    await loadAudioAssets();
    // 上传即选中：创作者刚上传的文件通常就是这次要用的 BGM
    // 赋值会触发下面的 watch 自动刷新体检；这里不再重复请求，
    // 否则一次上传会打两遍 preflight（素材多时明显卡顿）。
    options.value.bgm_asset_id = asset.id;
    notice.value = asset.is_audio === false
      ? '已上传音频素材，但后端判定它不是音频文件，无法作为背景音乐'
      : `已上传背景音乐（${fmtKb(asset.file_size)}），已自动选为本次 BGM。`;
  } catch (e) {
    error.value = e.message;
  } finally {
    uploadingBgm.value = false;
    if (bgmInput.value) bgmInput.value.value = '';
  }
}

function fmtKb(bytes) {
  if (!bytes) return '大小未知';
  const mb = bytes / (1024 * 1024);
  return mb >= 1 ? `${mb.toFixed(1)} MB` : `${(bytes / 1024).toFixed(0)} KB`;
}

function payload() {
  const data = {
    subtitle_mode: options.value.subtitle_mode,
    prefer_video: options.value.prefer_video,
  };
  if (options.value.bgm_asset_id) {
    data.bgm_asset_id = options.value.bgm_asset_id;
    // 音量只在「确实选了 BGM」且作者填了合法值时才提交；
    // 留空表示使用 backend/.env 默认值，绝不在前端硬编码。
    const volume = Number(options.value.bgm_volume);
    if (options.value.bgm_volume !== null && options.value.bgm_volume !== ''
        && Number.isFinite(volume) && volume >= 0 && volume <= 1) {
      data.bgm_volume = volume;
    }
  }
  // 留空表示使用 backend/.env 默认值，不在这里硬编码分辨率
  for (const key of ['width', 'height', 'fps']) {
    const value = Number(options.value[key]);
    if (Number.isFinite(value) && value > 0) data[key] = value;
  }
  return data;
}

async function startExport() {
  if (!props.episodeId) return;
  submitting.value = true;
  error.value = '';
  notice.value = '';
  try {
    const job = await api.createExport(props.episodeId, payload());
    notice.value = `已提交整集合成任务（${job.shot_count} 个镜头，预计 ${job.planned_duration ?? '?'} 秒），正在后台合成。`;
    await load(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    submitting.value = false;
  }
}

async function cancel() {
  if (!activeJob.value) return;
  busyId.value = activeJob.value.id;
  error.value = '';
  try {
    await api.cancelExportJob(activeJob.value.id);
    notice.value = '已请求停止合成，运行中的 ffmpeg 会被终止，不会留下半成品。';
    await load(true);
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

async function retry() {
  const job =
    activeJob.value && ['failed', 'cancelled'].includes(activeJob.value.status)
      ? activeJob.value
      : latestJob.value;
  if (!job) return;
  busyId.value = job.id;
  error.value = '';
  try {
    await api.retryExportJob(job.id);
    notice.value = '已重新排队，参数快照保持不变，新的成片会作为新版本追加。';
    await load(true);
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

function downloadUrl(item) {
  return api.exportFileUrl(item.id);
}

/** BGM 音量输入：只做范围纠偏，不触发 preflight（音量不影响能否导出）。 */
function onBgmVolumeInput(event) {
  const raw = event.target.value;
  if (raw === '') {
    options.value.bgm_volume = null;
    return;
  }
  const value = Number(raw);
  options.value.bgm_volume = Number.isFinite(value)
    ? Math.min(1, Math.max(0, value))
    : null;
}

/** 清空 BGM 选择（保留素材本身，只是本次不混入音乐）。 */
function clearBgm() {
  options.value.bgm_asset_id = '';
}

/** 素材显示名：后端只存服务端生成的文件名，作者可据此区分多条 BGM。 */
const bgmFileName = (item) => (item.file_path || '').split('/').pop() || item.id;

watch(
  () => props.episodeId,
  () => {
    listing.value = null;
    preflight.value = null;
    // 切集后旧的缺音/补配结论必须失效，否则会用上一集的数据误导导出决策
    missing.value = null;
    fillResult.value = null;
    notice.value = '';
    error.value = '';
    refreshAll();
  }
);

watch(
  () => [options.value.prefer_video, options.value.subtitle_mode, options.value.bgm_asset_id],
  () => {
    loadPreflight();
  }
);

onMounted(async () => {
  await refreshAll();
  loadMissingVoices(true);
  // 补配后配音任务在后台跑：只有**真的还有配音任务在跑**时才轮询清单，
  // 让「还会缺几镜」真实收敛。
  //
  // 为什么不再用 ``unmeasured`` 作为轮询条件：读不出时长（ffprobe 未返回）是
  // 一个不会自己变好的终态。用它驱动定时器会让页面在生命周期内每 5 秒发一次
  // 请求，却永远拿到同一份结论 —— 既是无意义请求，也让作者以为系统在「处理」。
  missingTimer = setInterval(() => {
    if (hasPendingVoiceJob.value) loadMissingVoices(true);
  }, 5000);
  // 只有存在进行中任务时才轮询：导出进度来自真实 ffmpeg 输出
  timer = setInterval(() => {
    if (activeJob.value) load(true);
  }, 2000);
});

onBeforeUnmount(() => {
  clearInterval(timer);
  clearInterval(missingTimer);
});

defineExpose({ load, refreshAll });
</script>

<template>
  <section class="episode-delivery">
    <header class="ed-heading">
      <div>
        <span>FFMPEG · 整集合成</span>
        <h3>合成为完整 MP4</h3>
        <p>
          按分镜顺序合成「定稿视频 → 定稿图片定格」，混入每镜选定配音与字幕，
          输出一集完整 MP4。每次导出新增版本，旧成片不会被覆盖。
        </p>
      </div>
      <div class="ed-heading-actions">
        <button class="btn secondary" :disabled="loading" @click="refreshAll">重新检查</button>
      </div>
    </header>

    <p v-if="!ffmpegReady && capability" class="ed-warn">
      {{ blocker }}（安装 FFmpeg 后点击「重新检查」）
    </p>
    <p v-else-if="!capability" class="ed-warn">正在检测本地 FFmpeg 与导出能力…</p>
    <p v-if="capability && ffmpegReady && capability.subtitle_font_found === false" class="ed-warn">
      {{ capability.subtitle_notice }}
    </p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="ed-notice">{{ notice }}</p>

    <!-- 任务状态：真实阶段 + 真实百分比 -->
    <div v-if="activeJob" class="ed-job">
      <div class="ed-job-head">
        <span class="ed-state" :class="activeJob.status">
          {{ STATUS_LABEL[activeJob.status] || activeJob.status }}
        </span>
        <strong>{{ activeJob.progress_message || '等待合成' }}</strong>
        <span v-if="showRealProgress" class="ed-percent">{{ activeJob.progress }}%</span>
      </div>
      <div
        v-if="showRealProgress"
        class="ed-track"
        role="progressbar"
        :aria-valuenow="activeJob.progress"
        aria-valuemin="0"
        aria-valuemax="100"
      >
        <i :style="{ width: `${activeJob.progress}%` }"></i>
      </div>
      <p v-else class="ed-hint">
        当前阶段没有可测量的比例（排队 / 检查素材 / 校验成片），因此只显示阶段状态，不显示百分比。
      </p>
      <div class="ed-job-actions">
        <button
          class="btn ghost small"
          :disabled="busyId === activeJob.id"
          @click="cancel"
        >
          {{ busyId === activeJob.id ? '正在停止…' : '停止合成' }}
        </button>
        <button
          v-if="['failed', 'cancelled'].includes(activeJob.status)"
          class="btn secondary small"
          :disabled="busyId === activeJob.id"
          @click="retry"
        >
          重新合成
        </button>
      </div>
    </div>

    <!-- 完成回执：任务一结束 active_job 就为空，没有这块作者看不到「做完了没」 -->
    <div v-else-if="justFinished" class="ed-job done">
      <div class="ed-job-head">
        <span class="ed-state completed">已完成</span>
        <strong>
          {{ latestExport
            ? `整集 MP4 第 v${latestExport.version} 版已生成`
            : (latestJob.progress_message || '整集 MP4 已生成') }}
        </strong>
        <span v-if="latestExport?.duration" class="ed-percent">
          {{ latestExport.duration.toFixed(1) }} 秒
        </span>
      </div>
      <p class="ed-hint">
        {{ latestExport
          ? `最近一次合成已完成，成片保存为 v${latestExport.version}；旧版本仍保留在下方列表里，不会被覆盖。`
          : '最近一次合成任务已结束，正在读取成片信息…' }}
      </p>
      <div class="ed-job-actions">
        <a v-if="latestExport" class="btn secondary small" :href="downloadUrl(latestExport)" download>
          下载 MP4
        </a>
        <a
          v-if="latestExport?.subtitle_path"
          class="btn ghost small"
          :href="api.exportSubtitleUrl(latestExport.id)"
          download
        >下载外挂字幕</a>
        <!--
          只在这里说「混入了什么」。未混入 BGM 属于降级项，已在下面 latestDegradations
          列表里如实列出；按钮行再写一遍就是同一结论展示两遍（T6 去重）。
        -->
        <span v-if="latestExport?.config?.bgm_asset_id" class="ed-hint">
          已混入 BGM（音量 {{ latestExport.config?.bgm_volume ?? '默认' }}）
        </span>
      </div>
      <!-- 显式降级：定格图代替视频 / 字幕形态 / 无 BGM，都必须在完成后说清楚 -->
      <ul v-if="latestDegradations.length" class="ed-degrade">
        <li v-for="(text, i) in latestDegradations" :key="i">{{ text }}</li>
      </ul>
    </div>

    <div
      v-else-if="latestJob && ['failed', 'cancelled'].includes(latestJob.status)"
      class="ed-job finished"
    >
      <div class="ed-job-head">
        <span class="ed-state" :class="latestJob.status">
          {{ STATUS_LABEL[latestJob.status] || latestJob.status }}
        </span>
        <strong>{{ latestJob.progress_message || '上次合成未完成' }}</strong>
      </div>
      <p v-if="latestJob.error_message" class="error ed-job-error">{{ latestJob.error_message }}</p>
      <div class="ed-job-actions">
        <button class="btn secondary small" :disabled="busyId === latestJob.id" @click="retry">
          重新合成（新增版本）
        </button>
      </div>
    </div>

    <!-- 导出前体检 -->
    <div class="ed-preflight" :class="{ ready: preflight?.ready }">
      <div class="ed-preflight-head">
        <div>
          <strong>导出前体检</strong>
          <p v-if="!preflight">尚无可检查的内容。</p>
          <p v-else-if="preflight.missing?.length">
            {{ blocker }}
          </p>
          <p v-else-if="preflight.shot_count === 0">
            本集还没有可分镜的素材，请先完成分镜图或分镜视频。
          </p>
          <p v-else>
            共 {{ preflight.shot_count }} 个镜头 · 预计 {{ preflight.total_duration }} 秒 ·
            视频 {{ preflight.video_count }} / 定格图 {{ preflight.image_count }} / 配音 {{ preflight.voice_count }}
          </p>
        </div>
        <button
          v-if="preflight?.notes?.length"
          class="btn ghost small"
          @click="expandedPreflight = !expandedPreflight"
        >
          {{ expandedPreflight ? '收起' : `${preflight.notes.length} 条降级说明` }}
        </button>
      </div>
      <ul v-if="expandedPreflight && preflight?.notes?.length" class="ed-notes">
        <li v-for="(note, index) in preflight.notes" :key="index">{{ note }}</li>
      </ul>

    </div>

    <!-- 导出前缺配音清单（T6）：会没声音的镜头 + 一键补配。
         缺配音不阻断导出（显式降级），但绝不能在作者不知情时静默产出无声片段。 -->
    <div class="ed-missing" :class="{ alert: needsVoiceAttention }">
      <div class="ed-missing-head">
        <div>
          <strong>缺配音镜头</strong>
          <p v-if="missingBusy && !missing">正在读取整集配音完整性…</p>
          <!-- 注意：这里的三个分支必须保持 v-else-if（不能收尾成 v-else），
               否则会吃掉整条条件链，使后面 missingView.* 的分支变成孤立的 v-else-if。 -->
          <p v-else-if="missing === null && effectiveMissingCount">
            独立清单暂不可用，以下结论来自导出前体检：有
            <strong>{{ effectiveMissingCount }}</strong> 个镜头会没有声音，现在导出会得到无声片段。
            点「重新检查」可重试。
          </p>
          <p v-else-if="missing === null && missingFallback?.unmeasured">
            独立清单暂不可用，以下结论来自导出前体检：没有缺人声，但有
            <strong>{{ missingFallback.unmeasured }}</strong> 个镜头读不出配音时长，建议先核对音画长度。
          </p>
          <p v-else-if="missing === null">
            独立清单暂不可用，也无法从导出前体检读到缺音结论。
            点「重新检查」可重试；在此之前不会假称配音完整。
          </p>
          <p v-else-if="missingView.count">
            有 <strong>{{ missingView.count }}</strong> 个镜头会没有声音，现在导出会得到无声片段。
          </p>
          <p v-else-if="missingView.unmeasured">
            没有人声缺失，但有 <strong>{{ missingView.unmeasured }}</strong> 个镜头读不出配音时长，建议先核对音画长度。
          </p>
          <p v-else>
            {{ missingView.total }} 个镜头中，所有台词镜头都有可播放的定稿配音（无台词
            {{ missingView.silent }} 镜）。
          </p>
        </div>
        <div class="ed-missing-actions">
          <button class="btn secondary small" :disabled="missingBusy" @click="loadMissingVoices()">
            {{ missingBusy ? '检查中…' : '重新检查' }}
          </button>
          <button
            class="btn primary small"
            :disabled="!!fillDisabledReason"
            :title="fillDisabledReason || '为缺配音镜头新建配音任务或定稿已有版本'"
            @click="fillMissingVoices"
          >
            {{ fillBusy ? '补配中…' : `一键补配${effectiveMissingCount ? `（${effectiveMissingCount} 镜）` : ''}` }}
          </button>
        </div>
      </div>

      <p v-if="missingView.notice" class="ed-missing-notice">{{ missingView.notice }}</p>

      <!--
        独立清单接口失败时的兜底：用导出前体检里的同口径结论。
        注意「独立清单暂不可用，以下结论来自导出前体检」这句只在上面的标题区说一次，
        这里不再重复——同一句提示连排两遍只会稀释真正要看的内容（T6 去重）。
      -->
      <div v-if="missingFallback" class="ed-missing-fallback">
        <!--
          只有「同时存在缺音镜头」时才需要单独补一句读不出时长：
          单纯读不出时长的情况，上面的标题区已经用同一份数据说过了（不重复）。
        -->
        <p v-if="missingFallback.unmeasured && missingFallback.count" class="ed-hint">
          体检口径另计：读不出配音时长 <strong>{{ missingFallback.unmeasured }}</strong> 镜，建议人工核对音画长度。
        </p>
        <p v-if="missingFallback.notice">{{ missingFallback.notice }}</p>
        <ul class="ed-missing-list">
          <li v-for="item in missingFallback.shots" :key="item.shot_id" :class="item.tone">
            <span class="ed-missing-index">镜头 {{ item.shot_index }}</span>
            <span class="ed-missing-status">{{ item.statusLabel }}</span>
            <span class="ed-missing-reason">{{ item.reason }}</span>
            <span class="ed-missing-hint">
              下一步：{{ item.actionLabel }} · 拟用音色 {{ item.recommended_voice || '全局默认' }}
            </span>
          </li>
        </ul>
      </div>

      <ul v-if="missingView.shots.length" class="ed-missing-list">
        <li v-for="item in missingView.shots" :key="item.shot_id" :class="item.tone">
          <span class="ed-missing-index">镜头 {{ item.shot_index }}</span>
          <span class="ed-missing-status">{{ item.statusLabel }}</span>
          <span class="ed-missing-reason">{{ item.reason }}</span>
          <span class="ed-missing-hint">
            下一步：{{ item.actionLabel }} · 拟用音色 {{ item.recommended_voice || '全局默认' }}
            <template v-if="item.character_name">（{{ item.character_name }} 的档案音色）</template>
          </span>
          <span v-if="item.active_job" class="ed-missing-job">
            补配任务进行中：{{ item.active_job.progress_message || '排队中' }}
          </span>
          <!-- 逐镜补配：真实请求，按钮文案来自后端下发的 action -->
          <span class="ed-missing-inline">
            <button
              v-if="!item.active_job"
              class="btn secondary small"
              :disabled="!!busyId"
              :title="item.hint || '按后端建议的动作补齐这一镜的配音'"
              @click="fillOne(item)"
            >
              {{ busyId === `fill:${item.shot_id}` ? '提交中…' : item.actionLabel }}
            </button>
            <span v-else class="ed-hint">等待配音任务结束</span>
          </span>
        </li>
      </ul>

      <div v-if="fillView" class="ed-fill">
        <p class="ed-fill-notice">{{ fillView.notice }}</p>
        <ul class="ed-fill-list">
          <li v-for="item in fillView.filled" :key="`f-${item.shot_id}`" class="ok">
            镜头 {{ item.shot_index }}：
            {{ item.action === 'select' ? `已定稿 v${item.voice_version}` : '已提交配音任务' }}
          </li>
          <li v-for="item in fillView.skipped" :key="`s-${item.shot_id}`" class="warn">
            镜头 {{ item.shot_index }} 未处理：{{ item.reason }}
          </li>
          <li v-for="item in fillView.failed" :key="`x-${item.shot_id}`" class="danger">
            镜头 {{ item.shot_index }} 补配失败：{{ item.reason }}
          </li>
        </ul>
      </div>
    </div>

    <!-- 导出参数（提交时冻结进任务快照） -->
    <div class="ed-form">
      <label>
        字幕方式
        <select v-model="options.subtitle_mode" :disabled="!!activeJob || submitting">
          <option
            v-for="mode in capability?.subtitle_modes || ['burned']"
            :key="mode"
            :value="mode"
          >
            {{ mode === 'burned' ? '烧录进画面' : mode === 'soft' ? '软字幕封装' : '不处理字幕' }}
          </option>
        </select>
      </label>
      <label>
        素材策略
        <select v-model="options.prefer_video" :disabled="!!activeJob || submitting">
          <option :value="true">优先分镜视频，缺视频用定稿图定格</option>
          <option :value="false">一律使用定稿图片定格</option>
        </select>
      </label>
      <label>
        宽度（留空用默认 {{ capability?.defaults?.width ?? '—' }}）
        <input v-model="options.width" type="number" min="256" max="3840" placeholder="默认" />
      </label>
      <label>
        高度（留空用默认 {{ capability?.defaults?.height ?? '—' }}）
        <input v-model="options.height" type="number" min="256" max="2160" placeholder="默认" />
      </label>
      <label>
        帧率（留空用默认 {{ capability?.defaults?.fps ?? '—' }}）
        <input v-model="options.fps" type="number" min="8" max="60" placeholder="默认" />
      </label>
    </div>

    <!-- 背景音乐：上传 → 后端登记为 Asset → 下拉选择 → 导出时冻结进快照 -->
    <div class="ed-bgm">
      <div class="ed-bgm-head">
        <strong>背景音乐（BGM）</strong>
        <span class="ed-hint">
          音频上传后登记为项目素材，导出时按 {{ capability?.defaults?.bgm_volume ?? 0.18 }} 音量混入；
          不选则成片没有人声以外的音乐。
        </span>
      </div>
      <div class="ed-bgm-row">
        <select v-model="options.bgm_asset_id" :disabled="!!activeJob || submitting || uploadingBgm">
          <option value="">不使用背景音乐</option>
          <option v-for="item in audioAssets" :key="item.id" :value="item.id">
            {{ bgmFileName(item) }} · {{ fmtKb(item.file_size) }}
          </option>
          <!-- 选中的素材已被删除时仍要如实显示，避免下拉框静默跳回「不使用」 -->
          <option v-if="bgmMissing" :value="options.bgm_asset_id">
            {{ options.bgm_asset_id }}（已不在项目音频素材中）
          </option>
        </select>
        <button
          class="btn secondary small"
          type="button"
          :disabled="!!activeJob || submitting || uploadingBgm"
          @click="bgmInput?.click()"
        >
          {{ uploadingBgm ? '正在上传…' : '上传音频素材' }}
        </button>
        <button
          v-if="options.bgm_asset_id"
          class="btn ghost small"
          type="button"
          :disabled="!!activeJob || submitting"
          @click="clearBgm"
        >
          取消选择
        </button>
        <input
          ref="bgmInput"
          class="ed-bgm-input"
          type="file"
          accept="audio/*,.mp3,.wav,.ogg,.flac,.m4a,.aac"
          :disabled="!!activeJob || submitting || uploadingBgm"
          @change="onBgmPicked"
        />
      </div>

      <!-- 音量：提交 bgm_volume；留空表示沿用 backend/.env 默认值 -->
      <div class="ed-bgm-volume">
        <label>
          音乐音量（0–1）
          <input
            :value="options.bgm_volume ?? ''"
            type="number"
            min="0"
            max="1"
            step="0.01"
            :placeholder="defaultBgmVolume == null ? '默认' : String(defaultBgmVolume)"
            :disabled="!options.bgm_asset_id || !!activeJob || submitting"
            @input="onBgmVolumeInput"
          />
        </label>
        <span class="ed-hint">
          本次将按
          <strong>{{ effectiveBgmVolume == null ? '后端默认' : effectiveBgmVolume }}</strong>
          音量混入（人声与逐镜配音保持在原始音量）。
        </span>
      </div>

      <!-- 试听：选了 BGM 就能直接确认是不是这首歌，不用先导出 -->
      <audio
        v-if="options.bgm_asset_id && !bgmMissing"
        class="ed-bgm-audio"
        :src="api.audioFileUrl(options.bgm_asset_id)"
        controls
        preload="none"
      ></audio>

      <p v-if="audioLoading" class="ed-hint">正在读取项目音频素材…</p>
      <p v-else-if="!audioAssets.length" class="ed-hint">
        项目还没有音频素材。支持 MP3 / WAV / OGG / FLAC / AAC / M4A，上传后即可在下拉框选择。
      </p>
      <p v-if="bgmMissing" class="error ed-bgm-error">{{ blocker }}</p>
      <p v-else-if="bgmProblem" class="error ed-bgm-error">{{ bgmProblem }}</p>
      <p v-else-if="options.bgm_asset_id && preflight?.bgm?.ok" class="ed-hint">
        已选择 BGM（{{ preflight.bgm.mime_type }}，{{ fmtKb(preflight.bgm.file_size) }}），
        提交导出时会连同 {{ effectiveBgmVolume }} 音量一起冻结进任务快照。
      </p>
    </div>

    <div class="ed-submit">
      <button
        class="btn primary"
        :disabled="!canExport || submitting"
        @click="startExport"
      >
        {{ submitting ? '正在提交…' : activeJob ? '合成进行中…' : '开始合成整集 MP4' }}
      </button>
      <span class="ed-hint">
        {{ canExport ? '提交后参数会冻结进任务快照，排队期间修改素材不影响本次结果。' : blocker || '正在检查导出条件…' }}
      </span>
    </div>

    <!-- 历史成片版本（只增不改） -->
    <div class="ed-versions">
      <div class="ed-versions-head">
        <strong>成片版本（只增不改）</strong>
        <span v-if="listing">
          共 {{ listing.export_count }} 个版本
          <template v-if="listing.latest_version">· 最新 v{{ listing.latest_version }}</template>
        </span>
      </div>
      <div v-if="loading && !listing" class="ed-empty">正在读取导出记录…</div>
      <div v-else-if="!exports.length" class="ed-empty">
        还没有成片。完成分镜与配音后，点击「开始合成整集 MP4」导出第一版。
      </div>
      <article v-for="item in exports" :key="item.id" class="ed-version">
        <div class="ed-version-head">
          <strong>v{{ item.version }}</strong>
          <span>{{ item.width }}×{{ item.height }} · {{ item.fps }} FPS</span>
          <span>{{ item.duration ? `${item.duration.toFixed(1)} 秒` : '时长未知' }}</span>
          <span>{{ fmtSize(item.file_size) }}</span>
          <span class="ed-mode">
            {{ item.subtitle_mode === 'burned' ? '烧录字幕' : item.subtitle_mode === 'soft' ? '软字幕' : '无字幕' }}
          </span>
          <span class="ed-mode">
            {{ item.config?.bgm_asset_id
              ? `BGM ${item.config?.bgm_volume ?? '默认'}`
              : '无 BGM' }}
          </span>
        </div>
        <p v-if="item.notes" class="ed-version-notes">{{ item.notes }}</p>
        <video
          :src="api.exportFileUrl(item.id)"
          controls
          playsinline
          preload="metadata"
        ></video>
        <div class="ed-version-actions">
          <a class="btn secondary small" :href="downloadUrl(item)" download>下载 MP4</a>
          <a
            v-if="item.subtitle_path"
            class="btn ghost small"
            :href="api.exportSubtitleUrl(item.id)"
            download
          >
            下载外挂字幕 SRT
          </a>
          <span class="ed-hint">
            交付路径：{{ item.file_path }}
          </span>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.episode-delivery{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:20px;margin-bottom:15px}
.ed-heading{display:flex;justify-content:space-between;gap:18px;align-items:flex-start;flex-wrap:wrap}
.ed-heading>div>span{font-size:10px;letter-spacing:1.2px;color:var(--accent);font-weight:700}
.ed-heading h3{font-size:18px;margin:5px 0 6px}
.ed-heading p{font-size:12px;color:var(--text-secondary);margin:0;line-height:1.7;max-width:620px}
.ed-warn{font-size:12px;color:#a15d16;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 12px;margin:12px 0 0}
.ed-notice{font-size:12px;color:#236a47;background:#edf8f2;border-radius:8px;padding:9px 12px;margin:12px 0 0}
.ed-job{margin-top:14px;padding:14px;border:1px solid #c8d2f2;background:#f7f9ff;border-radius:10px}
.ed-job.finished{border-color:#f0d0cc;background:#fff8f7}
.ed-job.done{border-color:#cee7d9;background:#f5fbf8}
.ed-job-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:13px}
.ed-job-head strong{font-size:13px}
.ed-percent{margin-left:auto;font-weight:700;color:var(--accent)}
.ed-state{font-size:10px;padding:4px 9px;border-radius:99px;background:#eef0f4;color:var(--text-secondary);white-space:nowrap}
.ed-state.pending{background:#fff6e7;color:#a15d16}
.ed-state.running{background:#eef2ff;color:#3f4bb5}
.ed-state.failed{background:#fff0ef;color:#a23b35}
.ed-state.completed{background:#edf8f2;color:#236a47}
.ed-state.cancelled{background:#f3f4f6;color:#6b7280}
.ed-track{height:7px;border-radius:99px;background:#e3e7f2;overflow:hidden;margin-top:11px}
.ed-track i{display:block;height:100%;background:var(--accent);transition:width .2s}
.ed-hint{font-size:11px;color:var(--text-tertiary);line-height:1.6}
.ed-job .ed-hint{margin:9px 0 0}
.ed-degrade{margin:10px 0 0;padding:9px 12px 9px 26px;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;font-size:11px;color:#a15d16;line-height:1.75}
.ed-degrade li{margin:0}
.ed-job-actions{display:flex;gap:7px;margin-top:11px}
.ed-job-error{margin:9px 0 0;font-size:12px}
.ed-missing{margin-top:12px;padding:13px 14px;border:1px solid var(--border);border-radius:10px;background:var(--page)}
.ed-missing.alert{border-color:#eed9ac;background:#fffdf7}
.ed-missing-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}
.ed-missing-head strong{font-size:13px}
.ed-missing-head p{margin:4px 0 0;font-size:12px;color:var(--text-secondary);line-height:1.65}
.ed-missing-actions{display:flex;gap:8px;flex-wrap:wrap}
.ed-missing-notice{margin:9px 0 0;font-size:11px;color:#a15d16;line-height:1.65}
.ed-missing-list{list-style:none;padding:0;margin:9px 0 0;display:flex;flex-direction:column;gap:6px}
.ed-missing-list li{display:flex;gap:9px;flex-wrap:wrap;align-items:baseline;font-size:11px;padding:7px 10px;border-radius:7px;background:var(--surface);border-left:3px solid var(--border)}
.ed-missing-list li.danger{border-left-color:#c0392b}
.ed-missing-list li.warn{border-left-color:#d9a441}
.ed-missing-index{font-weight:700}
.ed-missing-status{color:#a3271f;font-weight:600}
.ed-missing-list li.warn .ed-missing-status{color:#a15d16}
.ed-missing-reason{color:var(--text-secondary);flex:1 1 220px}
.ed-missing-hint{color:var(--text-tertiary);flex:1 1 100%;line-height:1.55}
.ed-missing-job{color:var(--accent);flex:1 1 100%}
.ed-missing-inline{flex:0 0 auto;margin-left:auto}
.ed-missing-inline .btn{white-space:nowrap}
.ed-missing-fallback{margin-top:9px;font-size:11px;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 11px;color:#a15d16;line-height:1.7}
.ed-missing-fallback p{margin:0 0 4px}
.ed-fill{margin-top:10px;border-top:1px dashed var(--border);padding-top:9px}
.ed-fill-notice{margin:0 0 6px;font-size:11px;color:var(--text-secondary);line-height:1.65}
.ed-fill-list{list-style:none;padding:0;margin:0;display:flex;flex-direction:column;gap:4px;font-size:11px}
.ed-fill-list li{padding:4px 8px;border-radius:6px;line-height:1.6}
.ed-fill-list li.ok{background:#edf8f2;color:#236a47}
.ed-fill-list li.warn{background:#fff6e7;color:#a15d16}
.ed-fill-list li.danger{background:#fdecea;color:#a3271f}
.ed-preflight{margin-top:14px;padding:13px 14px;border:1px solid var(--border);border-radius:10px;background:var(--page)}
.ed-preflight.ready{border-color:#cee7d9;background:#f5fbf8}
.ed-preflight-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}
.ed-preflight-head strong{font-size:13px}
.ed-preflight-head p{font-size:12px;color:var(--text-secondary);margin:6px 0 0;line-height:1.6}
.ed-notes{margin:10px 0 0;padding-left:18px;font-size:11px;color:var(--text-secondary);line-height:1.9}
.ed-form{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin-top:14px;padding:14px;background:var(--page);border-radius:9px}
.ed-form label{display:block;font-size:11px;color:var(--text-secondary)}
.ed-form select,.ed-form input{width:100%;margin-top:5px;min-height:34px;font-size:12px}
.ed-bgm{margin-top:12px;padding:14px;background:var(--page);border-radius:9px}
.ed-bgm-head{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:9px}
.ed-bgm-head strong{font-size:12px}
.ed-bgm-row{display:flex;gap:9px;align-items:center;flex-wrap:wrap}
.ed-bgm-row select{flex:1 1 260px;min-height:34px;font-size:12px}
.ed-bgm-volume{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:9px}
.ed-bgm-volume label{display:flex;align-items:center;gap:7px;font-size:11px;color:var(--text-secondary)}
.ed-bgm-volume input{width:110px;min-height:32px;font-size:12px}
.ed-bgm-volume .ed-hint{margin:0}
.ed-bgm-volume strong{color:var(--accent)}
.ed-bgm-audio{display:block;width:100%;max-width:420px;margin-top:9px;height:34px}
/* 原生 file input 隐藏，用按钮触发（样式统一，键盘仍可通过按钮访问） */
.ed-bgm-input{display:none}
.ed-bgm p{margin:8px 0 0}
.ed-bgm-error{margin:8px 0 0;font-size:11px}
.ed-submit{display:flex;gap:12px;align-items:center;flex-wrap:wrap;margin-top:14px}
.ed-submit .btn{white-space:nowrap}
.ed-versions{margin-top:18px;padding-top:16px;border-top:1px solid var(--border)}
.ed-versions-head{display:flex;justify-content:space-between;gap:12px;align-items:center;flex-wrap:wrap;font-size:12px}
.ed-versions-head span{color:var(--text-secondary);font-size:11px}
.ed-version{margin-top:11px;padding:13px 14px;border:1px solid var(--border);border-radius:10px;background:#fcfcfe}
.ed-version-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--text-secondary)}
.ed-version-head strong{font-size:13px;color:var(--text)}
.ed-mode{background:var(--accent-soft);color:var(--accent);border-radius:99px;padding:2px 8px;font-size:10px}
.ed-version-notes{margin:8px 0 0;font-size:11px;color:#a15d16;background:#fff6e7;border-radius:7px;padding:8px 10px;line-height:1.7;white-space:pre-wrap}
.ed-version video{display:block;width:100%;max-height:340px;margin-top:10px;background:#151923;border-radius:8px}
.ed-version-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:9px}
.ed-version-actions .btn{text-decoration:none;display:inline-flex;align-items:center}
.ed-version-actions .ed-hint{margin-left:auto;word-break:break-all}
.ed-empty{padding:34px 18px;text-align:center;color:var(--text-secondary);font-size:12px}
.btn.small{font-size:11px;padding:7px 11px}
@media(max-width:900px){.ed-form{grid-template-columns:repeat(2,minmax(0,1fr))}}
@media(max-width:600px){.ed-form{grid-template-columns:1fr}.ed-version-actions .ed-hint{margin-left:0;width:100%}.ed-bgm-audio{max-width:none}}
</style>
