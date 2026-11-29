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
  await Promise.all([loadCapability(), loadAudioAssets(), loadPreflight(), load()]);
}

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
  // 只有存在进行中任务时才轮询：导出进度来自真实 ffmpeg 输出
  timer = setInterval(() => {
    if (activeJob.value) load(true);
  }, 2000);
});

onBeforeUnmount(() => clearInterval(timer));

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
        <span v-if="latestExport && !latestExport.config?.bgm_asset_id" class="ed-hint">
          本次成片未混入 BGM
        </span>
        <span v-else-if="latestExport?.config?.bgm_asset_id" class="ed-hint">
          已混入 BGM（音量 {{ latestExport.config?.bgm_volume ?? '默认' }}）
        </span>
      </div>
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
.ed-job-actions{display:flex;gap:7px;margin-top:11px}
.ed-job-error{margin:9px 0 0;font-size:12px}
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
