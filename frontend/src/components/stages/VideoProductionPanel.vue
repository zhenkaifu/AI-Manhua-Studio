<script setup>
/**
 * Stage 8 · 视频生成（LTX-Video 图生视频）。
 *
 * 数据来源全部是后端真实字段（`GET /episodes/{id}/videos`，见
 * `video_generation_service.episode_videos`），本组件不自行推算任何时长：
 *
 *   voice_status             ready | unmeasured | missing | silent
 *   voice_duration           ffprobe 实测的定稿配音时长（无配音时为 null）
 *   voice_notice             后端给出的可操作中文降级提示
 *   suggested_duration       实测配音时长 + 尾部停顿（浮点秒，无实测时为 null）
 *   suggested_shot_duration  上面这个值取整后「同步按钮真正会写回」的整数秒
 *   active_job / last_job    进行中任务 / 最近一次任务（含失败、已取消）
 *
 * 「先配音后生视频」纪律：
 *   * 缺配音**不阻断**视频生成（作者的自由选择），但必须把代价写清楚：
 *     成片该镜头无人声；
 *   * 默认视频时长优先取配音建议值，让画面长度跟随人声，
 *     而不是继续沿用剧本里可能已经过期的秒数；
 *   * 生成入口不使用没有实测依据的猜测时长。
 *
 * 进度展示纪律（AGENTS.md §2.2）：
 *   仅当 ComfyUI 真正回报了进度（`running` 且 `progress > 0`）才画进度条；
 *   排队阶段只显示后端阶段文案，绝不按时间假装涨进度。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../../services/api';
import {
  canGenerateForMix,
  mixEntryAvailable,
  mixLacksVideo,
  mixLacksVoice,
  mixReadiness,
  seconds,
} from './voiceMix';

const props = defineProps({ projectId: { type: String, required: true }, episodeId: { type: String, default: '' } });
const emit = defineEmits(['error']);
const data = ref(null);
const loading = ref(false);
const busy = ref(false);
const busyId = ref('');
const error = ref('');
const notice = ref('');
const editorId = ref('');
const drafts = ref({});
const selectedVideos = ref({});
let timer = null;
/**
 * 单镜合音预览（T6）：视频阶段是最需要「听到声音对不对」的地方——
 * 画面已定稿、配音已定稿，但两者是否搭只有播一遍才知道。
 * ``mixMap`` 存 mix-info 体检结果，``ready=false`` 时展示后端给的真实原因。
 */
const mixMap = ref({});
const mixBusyId = ref('');
const mixPlayingId = ref('');
/** 合并音轨需要 ffmpeg 现场混流：首次播放会有一段真实等待，必须显示加载态。 */
const mixLoadingId = ref('');
/**
 * 合音 MP4 的内联播放地址（T6）：合音结果是「画面 + 配音」的 MP4，
 * 用 ``<audio>`` 只能听见声音、看不见口型，等于丢了这一阶段最该核对的东西。
 * 地址取 api.mixPreviewUrl() 绝对地址（vite 无 /api 代理）并加时间戳防缓存。
 */
const mixPlayUrl = ref('');
const mixPlayLoading = ref(false);
/** 播放失败原因 + 所属镜头：播放器卸载后提示仍要留在卡片上。 */
const mixPlayError = ref('');
const mixPlayErrorShotId = ref('');
/** 合音块里的「一键补配」真实提交态：按钮必须有加载/失败反馈，不做静默请求。 */
const fillVoiceBusy = ref(false);
const DEFAULTS = {
  motion_prompt: 'clearly visible natural body movement, gentle blinking, hair and clothes swaying, preserve the original character, outfit, background and composition, static camera',
  negative_prompt: 'camera movement, zoom, scene change, different character, changed outfit, changed background, distorted face, extra limbs, morphing, flicker, blurry, low quality, frozen frame',
  seed: '', size: '512x288', width: 512, height: 288, duration: 3, fps: 8, steps: 8,
};

/**
 * 时长出处 ``duration_source`` 的真实枚举（video_generation_service.DURATION_SOURCE_*）。
 * 未知值一律显示「待定」—— 绝不用「跟随配音」这种听起来更好的措辞去美化事实。
 */
const DURATION_SOURCE_LABEL = {
  voice: '配音实测',
  script: '剧本时长',
  missing: '无可用时长',
};

/** 配音状态的展示文案与色调（后端 status 的原样翻译，不改判）。 */
const VOICE_LABEL = {
  ready: { tone: 'ok', text: '已定稿配音' },
  unmeasured: { tone: 'warn', text: '配音时长读取失败' },
  missing: { tone: 'warn', text: '尚未配音' },
  silent: { tone: 'info', text: '无台词 · 无需配音' },
};

/**
 * 面板顶部的模型标识（T6）：**不硬编码模型名**。
 * 优先取已生成视频那一版冻结的 ``video_model_id`` / ``video_model_version``
 * （任务快照，事后可回溯）；还没有任何产物时如实显示「尚未生成」，
 * 而不是把一个写死的模型名当成当前能力展示。
 */
const modelBadge = computed(() => {
  const shots = data.value?.shots || [];
  for (const shot of shots) {
    for (const video of shot.videos || []) {
      if (video.video_model_id) {
        return `视频模型 · ${video.video_model_id}${video.video_model_version ? ` ${video.video_model_version}` : ''}`;
      }
    }
  }
  return '视频生成 · 尚未生成产物';
});

const activeCount = computed(() => data.value?.shots.filter(s => s.active_job).length || 0);
const readyCount = computed(() => data.value?.shots.filter(s => s.selected_image).length || 0);
/** 已定稿配音的镜头数（配音先行的进度指标）。 */
const voicedCount = computed(() => data.value?.shots.filter(s => s.voice_status === 'ready').length || 0);
/** 有台词但还没有定稿配音的镜头：这些镜头生成视频会没人声。 */
const unvoicedCount = computed(
  () => data.value?.shots.filter(s => s.voice_status === 'missing').length || 0
);

/**
 * 合音缺口的判定全部来自 ``./voiceMix``（纯函数、有单测），这里只做模板适配：
 * ``mixLacksVoice`` 需要后端体检的 reasons 作为旁证，所以把当前镜头的体检结果
 * 一并传进去，保证模板里 ``mixLacksVoiceState(shot)`` 的调用点保持简洁。
 */
function mixLacksVoiceState(shot) {
  return mixLacksVoice(shot, mixState(shot));
}

/** 数字展示：真实数值去尾零；未知一律「—」，绝不显示假 0。 */
function num(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '—';
  const parsed = Number(value);
  if (Number.isNaN(parsed)) return '—';
  return String(Number(parsed.toFixed(digits)));
}

/**
 * 该镜头默认的视频时长。
 *
 * 优先用「配音实测时长 + 尾部停顿」的建议值：配音先行流程里，画面长度应当
 * 跟随人声，而不是反过来让作者去改剧本迁就一个猜测值。没有实测配音时回退
 * 剧本时长（`shot.duration`），绝不按台词字数估算。
 */
function defaultDuration(shot) {
  const suggested = Number(shot.suggested_duration);
  if (Number.isFinite(suggested) && suggested > 0) {
    return Math.min(12, Math.max(1, Math.round(suggested * 2) / 2));
  }
  const planned = Number(shot.duration);
  return Number.isFinite(planned) && planned > 0 ? planned : DEFAULTS.duration;
}

function draft(shot) {
  if (!drafts.value[shot.shot_id]) {
    drafts.value[shot.shot_id] = { ...DEFAULTS, duration: defaultDuration(shot) };
  }
  return drafts.value[shot.shot_id];
}

/** 当前草稿时长是否就是配音建议值（用于给出「已对齐」而非死按钮）。 */
function durationFollowsVoice(shot) {
  const suggested = Number(shot.suggested_duration);
  const current = Number(draft(shot).duration);
  if (!Number.isFinite(suggested) || suggested <= 0) return false;
  // 比较的是「点下去真正会提交的值」（默认时长已按 0.5 秒步进取整），
  // 否则会出现「按钮说采用 2.35 秒、点完却变成 2.5 秒」的错位。
  return Math.abs(current - defaultDuration(shot)) < 0.05;
}

function adoptVoiceDuration(shot) {
  drafts.value[shot.shot_id].duration = defaultDuration(shot);
}

function setSize(shot, event) {
  const [width, height] = event.target.value.split('x').map(Number);
  drafts.value[shot.shot_id].width = width;
  drafts.value[shot.shot_id].height = height;
}
function payload(shot) {
  const d = draft(shot);
  return {
    motion_prompt: d.motion_prompt, negative_prompt: d.negative_prompt,
    seed: d.seed === '' ? null : Number(d.seed), width: d.width, height: d.height,
    duration: Number(d.duration), fps: d.fps, steps: d.steps,
  };
}
async function load(silent = false) {
  if (!props.episodeId) { data.value = null; return; }
  if (!silent) loading.value = true;
  try {
    data.value = await api.episodeVideos(props.episodeId);
    for (const shot of data.value.shots) {
      draft(shot);
      // 已有草稿不覆盖：作者手改的时长不该被轮询悄悄重置
      if (shot.videos.length && !selectedVideos.value[shot.shot_id]) selectedVideos.value[shot.shot_id] = shot.videos[0].asset_id;
    }
    error.value = '';
  } catch (e) { error.value = e.message; emit('error', e.message); }
  finally { loading.value = false; }
}
async function generate(shot) {
  busy.value = true; error.value = ''; notice.value = '';
  try {
    const result = await api.generateVideo(shot.shot_id, payload(shot));
    // 后端在缺配音时返回中文降级说明：原样转达，绝不静默
    notice.value = result.voice_notice
      ? `镜头 ${shot.shot_index} 已加入视频队列（${result.voice_notice}）`
      : `镜头 ${shot.shot_index} 已加入视频队列，时长 ${num(draft(shot).duration)} 秒。`;
    editorId.value = '';
    // 新视频让已缓存的合音结论与正在播放的临时 MP4 全部过期
    mixMap.value = {};
    stopMix();
    await load(true);
  } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function generateAll() {
  busy.value = true; error.value = ''; notice.value = '';
  try {
    const first = data.value?.shots[0];
    const params = first ? payload(first) : { ...DEFAULTS, seed: null };
    // 整集批量不传单一时长：每个镜头按自己的配音建议时长在本服务内解析
    const result = await api.generateAllVideos(props.episodeId, { ...params, duration: null });
    notice.value = `已排队 ${result.created.length} 个视频任务，跳过 ${result.skipped.length} 个镜头。`
      + (result.voice_notice ? ` ${result.voice_notice}` : '');
    // 整集重生成：所有镜头的合音结论都必须重查
    mixMap.value = {};
    stopMix();
    await load(true);
  } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function cancel(shot) {
  busyId.value = shot.active_job.id;
  try { await api.cancelJob(busyId.value); await load(true); }
  catch (e) { error.value = e.message; }
  finally { busyId.value = ''; }
}
/**
 * 缺配音的一键补配（T6）：合音块里发现「缺配音」时，真正能推进的动作只有一个
 * ——给缺配音镜头建配音任务 / 定稿已有版本。入口调用后端 ``fill-missing``，
 * 由后端决定每镜是「生成」还是「定稿最新版本」，前端只转达结果。
 * 绝不在这里判断或编造「哪几镜缺音」。
 */
async function fillMissingVoice() {
  if (!props.episodeId) return;
  fillVoiceBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    const result = await api.fillMissingVoices(props.episodeId);
    // 结果文案以后端 notice 为准（它知道每镜是「生成」还是「定稿」，前端不重复推断）
    notice.value =
      (result.notice || `已提交 ${result.filled_count ?? 0} 镜补配`)
      + (result.failed_count ? `（${result.failed_count} 镜失败，原因见配音工作台）` : '')
      + ' 配音完成后回来点「重新检查合音条件」即可试听。';
    // 配音版本变化 → 之前的合音结论全部失效
    mixMap.value = {};
    stopMix();
    await load(true);
  } catch (e) {
    error.value = `一键补配失败：${e.message}`;
  } finally {
    fillVoiceBusy.value = false;
  }
}

/** 失败 / 已取消任务重试：参数沿用任务冻结的快照，结果新增版本不覆盖旧视频。 */
async function retry(shot) {
  const job = shot.last_job;
  if (!job) return;
  busyId.value = job.id;
  error.value = ''; notice.value = '';
  try {
    await api.retryJob(job.id);
    notice.value = `镜头 ${shot.shot_index} 已重新排队（参数快照不变，新视频会作为新版本追加）。`;
    await load(true);
  } catch (e) { error.value = e.message; }
  finally { busyId.value = ''; }
}
function currentVideo(shot) {
  return shot.videos.find(v => v.asset_id === selectedVideos.value[shot.shot_id]) || shot.videos[0];
}
/** 视频真实时长：优先用任务冻结的 actual_duration，缺失时按 帧数/FPS 推算。 */
function videoDuration(video) {
  const frozen = Number(video?.duration);
  if (Number.isFinite(frozen) && frozen > 0) return frozen;
  const frames = Number(video?.frames);
  const fps = Number(video?.fps);
  if (Number.isFinite(frames) && Number.isFinite(fps) && fps > 0) return frames / fps;
  return null; // 未知就显示「—」，不写 NaN
}
/** 仅当任务真的在跑并回报过进度时才画进度条（排队阶段只有阶段文案）。 */
function showRealProgress(job) {
  return Boolean(job) && job.status === 'running' && Number(job.progress) > 0;
}
/** 该镜头的「最近一次任务」是否是一条需要作者处理的失败/取消记录。 */
function failedJob(shot) {
  const job = shot?.last_job;
  return job && ['failed', 'cancelled'].includes(job.status) ? job : null;
}

watch(() => props.episodeId, () => {
  data.value = null;
  drafts.value = {};
  selectedVideos.value = {};
  // 切集必须清空合音结论与正在播放的预览，避免拿上一集的结果误导作者
  mixMap.value = {};
  stopMix();
  error.value = '';
  notice.value = '';
  load();
});
/** 合音体检缓存读取（未查过时返回「不可用 + 提示先说清条件」）。 */
function mixState(shot) {
  return mixReadiness(mixMap.value[shot.shot_id], shot.shot_index);
}

/**
 * 合音预览按钮（T6）：先查 mix-info，再决定播放还是如实告知原因。
 * 预览是后端临时混流的 MP4，不产生版本、不占显存，可反复点。
 */
async function toggleMix(shot) {
  const sid = shot.shot_id;
  if (mixPlayingId.value === sid) {
    stopMix();
    return;
  }
  const cached = mixMap.value[sid];
  if (cached && cached.ready) {
    playMix(sid);
    return;
  }
  mixBusyId.value = sid;
  error.value = '';
  try {
    const info = await api.mixInfo(sid);
    mixMap.value = { ...mixMap.value, [sid]: info };
    const state = mixReadiness(info, shot.shot_index);
    if (!state.ready) return; // 原因渲染在卡片里，绝不假装播放成功
    // 后端给的是根相对路径，前端没有 /api 代理，播放必须用绝对地址
    playMix(sid);
  } catch (e) {
    mixMap.value = { ...mixMap.value, [sid]: null };
    error.value = `合音预览不可用：${e.message}`;
  } finally {
    mixBusyId.value = '';
  }
}

/**
 * 打开合音播放器：先清空上一条地址，再写入带时间戳的新地址。
 * 时间戳不可省——后端每次请求都重新混流，同 URL 会被媒体缓存复用，
 * 换了配音后仍然播旧文件。
 */
function playMix(sid) {
  stopMix();
  mixPlayUrl.value = `${api.mixPreviewUrl(sid)}?t=${Date.now()}`;
  mixPlayLoading.value = true;
  mixPlayError.value = '';
  mixPlayErrorShotId.value = '';
  mixPlayingId.value = sid;
  mixLoadingId.value = sid;
}

/** 播放器元数据就绪 → 收掉加载态。 */
function onMixCanPlay() {
  mixPlayLoading.value = false;
  mixLoadingId.value = '';
}

/** 播放失败：如实提示并作废该镜头的合音结论，避免「看着能播却没声音」。 */
function onMixPlayError() {
  const sid = mixPlayingId.value;
  mixPlayLoading.value = false;
  mixLoadingId.value = '';
  // 地址与播放态必须一起复位：模板的卸载条件是
  // `mixPlayUrl && mixPlayingId === shot.shot_id`，只清 loading 会让这个
  // 已损坏的 <video> 一直留在页面上，形成「黑框播放器 + 下方提示重新生成」
  // 自相矛盾的半死 UI。错误文案靠 mixPlayErrorShotId 挂在播放器容器之外，
  // 所以卸载播放器不影响原因继续显示。
  mixPlayUrl.value = '';
  mixPlayingId.value = '';
  mixPlayError.value = '合音预览播放失败：临时文件可能已过期，请点击「合音预览」重新生成。';
  mixPlayErrorShotId.value = sid;
  if (sid) mixMap.value = { ...mixMap.value, [sid]: null };
}

/** 关闭播放器：清地址即卸载 <video>。 */
function stopMix() {
  mixPlayUrl.value = '';
  mixPlayLoading.value = false;
  mixPlayError.value = '';
  mixPlayErrorShotId.value = '';
  mixPlayingId.value = '';
  mixLoadingId.value = '';
}

onMounted(() => {
  load();
  // 有排队/运行中的任务时轮询；完成后自动停（不再空转请求）
  timer = setInterval(() => { if (activeCount.value) load(true); }, 2000);
});
onBeforeUnmount(() => {
  clearInterval(timer);
  stopMix();
});
</script>

<template>
  <section class="video-production">
    <div class="video-heading">
      <div>
        <span>{{ modelBadge }}</span>
        <h3>让定稿分镜动起来</h3>
        <p>
          以定稿图为首帧生成 MP4。时长默认跟随该镜头的配音实测时长；
          提示词、图片和参数随任务冻结保存，可修改后重新生成。
        </p>
      </div>
      <button class="btn primary" :disabled="busy || !readyCount || !!activeCount" @click="generateAll">整集排队生成</button>
    </div>

    <div class="video-summary">
      <span><strong>{{ readyCount }}</strong> / {{ data?.shots.length || 0 }} 个镜头已定稿</span>
      <span><strong>{{ voicedCount }}</strong> 个镜头已定稿配音</span>
      <span>
        默认 {{ DEFAULTS.width }}×{{ DEFAULTS.height }} · {{ DEFAULTS.steps }} Steps ·
        有实测配音时取配音建议时长，否则沿用剧本时长
      </span>
      <span v-if="activeCount" class="active">{{ activeCount }} 个视频任务进行中</span>
    </div>

    <!-- 配音先行汇总：有台词却没配音的镜头必须显式提示，绝不静默 -->
    <p v-if="unvoicedCount" class="video-warn">
      有 {{ unvoicedCount }} 个镜头还没有定稿配音：现在生成视频，成片对应镜头将没有人声。
      建议先到「配音工作台」补齐配音，配音会同时给出该镜头的建议视频时长。
    </p>

    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="video-notice">{{ notice }}</p>

    <div v-if="loading && !data" class="video-empty">正在读取定稿分镜…</div>
    <div v-else-if="data && !data.shots.length" class="video-empty">本集还没有分镜，请先在「分镜制作」里生成镜头。</div>
    <div v-else-if="data" class="video-list">
      <article v-for="shot in data.shots" :key="shot.shot_id" class="video-shot">
        <div class="shot-source">
          <img v-if="shot.selected_image" :src="api.assetFileUrl(shot.selected_image.asset_id)" :alt="`镜头 ${shot.shot_index} 定稿图`" />
          <div v-else class="missing-image">尚未定稿</div>
          <span>镜头 {{ shot.shot_index }}</span>
        </div>
        <div class="shot-video-main">
          <p>{{ shot.description || '无镜头描述' }}</p>

          <!-- ======= 配音时长 → 视频建议时长（T5 核心展示） ======= -->
          <div class="voice-hint" :class="VOICE_LABEL[shot.voice_status]?.tone || 'info'">
            <div class="vh-head">
              <span class="vh-badge">{{ VOICE_LABEL[shot.voice_status]?.text || shot.voice_status }}</span>
              <span v-if="shot.voice_version" class="vh-version">配音版本 v{{ shot.voice_version }}</span>
              <strong v-if="shot.suggested_duration != null" class="vh-lead">
                建议视频时长 {{ num(shot.suggested_duration) }} 秒
              </strong>
            </div>
            <div class="vh-grid">
              <span>
                配音实测
                <strong>{{ shot.voice_duration == null ? '—' : `${num(shot.voice_duration)} 秒` }}</strong>
              </span>
              <span>
                剧本时长
                <strong>{{ shot.duration == null ? '—' : `${num(shot.duration, 0)} 秒` }}</strong>
              </span>
              <span>
                建议镜头时长
                <strong class="accent">
                  {{ shot.suggested_shot_duration == null ? '—' : `${num(shot.suggested_shot_duration, 0)} 秒` }}
                </strong>
              </span>
              <!-- 时长出处：后端 duration_source 的真实枚举（voice / script / missing） -->
              <span>
                生成时长出处
                <strong>{{ DURATION_SOURCE_LABEL[shot.duration_source] || '待定' }}</strong>
              </span>
            </div>
            <!-- 后端给的可操作提示原样展示（缺配音 / 未定稿 / 读不出时长） -->
            <p v-if="shot.voice_notice" class="vh-notice">{{ shot.voice_notice }}</p>
            <p v-else-if="shot.voice_status === 'ready'" class="vh-notice ok">
              时长由 ffprobe 实测；生成视频时默认使用这个建议时长，画面不会被台词顶穿。
            </p>
            <!--
              时长同步提醒（T6）：后端已下发 duration_sync_notice
              （配音实测时长与剧本时长不一致时给的可操作下一步）。
              不展示它就等于让作者带着错误的镜头时长去生成视频。
            -->
            <p v-if="shot.duration_sync_notice" class="vh-notice warn">
              {{ shot.duration_sync_notice }}
            </p>
          </div>

          <div v-if="shot.active_job" class="video-progress">
            <div>
              <span>{{ shot.active_job.progress_message || '等待视频生成' }}</span>
              <strong v-if="showRealProgress(shot.active_job)">{{ shot.active_job.progress }}%</strong>
            </div>
            <div
              v-if="showRealProgress(shot.active_job)"
              class="track"
              role="progressbar"
              :aria-valuenow="shot.active_job.progress"
              aria-valuemin="0"
              aria-valuemax="100"
            ><i :style="{ width: `${shot.active_job.progress}%` }"></i></div>
            <p v-else class="track-hint">排队/启动阶段没有可测量的比例，因此只显示阶段状态。</p>
          </div>

          <template v-else-if="shot.videos.length">
            <video :src="api.assetFileUrl(currentVideo(shot).asset_id)" controls playsinline preload="metadata"></video>
            <div class="video-meta">
              <select v-if="shot.videos.length > 1" v-model="selectedVideos[shot.shot_id]" aria-label="选择视频版本"><option v-for="(video, index) in shot.videos" :key="video.id" :value="video.asset_id">版本 {{ shot.videos.length - index }} · Seed {{ video.seed }}</option></select>
              <span>
                {{ currentVideo(shot).width }}×{{ currentVideo(shot).height }}
                · {{ videoDuration(currentVideo(shot)) == null ? '时长未知' : `${num(videoDuration(currentVideo(shot)), 1)} 秒` }}
                · {{ currentVideo(shot).frames ?? '—' }} 帧 · {{ currentVideo(shot).fps ?? '—' }} FPS
              </span>
              <!-- 视频比配音短/长都要说清楚：成片可能被切人声或画面拖长 -->
              <span
                v-if="shot.suggested_duration != null && videoDuration(currentVideo(shot)) != null
                  && videoDuration(currentVideo(shot)) + 0.35 < shot.suggested_duration"
                class="meta-warn"
              >视频短于配音建议时长 {{ num(shot.suggested_duration) }} 秒，合成时可能切到人声</span>
              <a :href="api.assetFileUrl(currentVideo(shot).asset_id)" download>下载 MP4</a>
            </div>
          </template>
          <p v-else class="video-placeholder">{{ shot.selected_image ? '还没有视频，确认时长后开始生成。' : '请回到上一步选择最终图片。' }}</p>

          <!-- 失败 / 已取消：必须可见且可重试，否则作者只能干等 -->
          <div v-if="failedJob(shot) && !shot.active_job" class="video-failed">
            <span class="vf-state" :class="failedJob(shot).status">
              {{ failedJob(shot).status === 'cancelled' ? '已取消' : '生成失败' }}
            </span>
            <span class="vf-msg">
              {{ failedJob(shot).status === 'cancelled'
                ? '上一次视频生成已被你停止，没有产生新版本。'
                : (failedJob(shot).error_message || '视频生成失败，未返回具体原因。') }}
            </span>
            <button class="btn ghost small" :disabled="busyId === failedJob(shot).id" @click="retry(shot)">
              {{ busyId === failedJob(shot).id ? '重新排队中…' : '按原参数重试' }}
            </button>
          </div>

          <div v-if="editorId === shot.shot_id" class="motion-editor">
            <label>Motion Prompt<textarea v-model="drafts[shot.shot_id].motion_prompt" rows="3"></textarea></label>
            <label>Negative Prompt<textarea v-model="drafts[shot.shot_id].negative_prompt" rows="2"></textarea></label>
            <div class="video-params">
              <label>Seed<input v-model="drafts[shot.shot_id].seed" placeholder="随机" /></label>
              <label>分辨率<select v-model="drafts[shot.shot_id].size" @change="setSize(shot, $event)"><option value="512x512">512×512</option><option value="512x288">512×288 横版</option></select></label>
              <label>
                时长（秒）
                <input v-model="drafts[shot.shot_id].duration" type="number" min="1" max="12" step="0.5" />
                <small v-if="shot.suggested_duration != null" class="param-hint">
                  配音建议 {{ num(shot.suggested_duration) }} 秒
                </small>
              </label>
              <label>FPS<select v-model="drafts[shot.shot_id].fps"><option :value="8">8</option><option :value="12">12</option></select></label>
              <label>Steps<select v-model="drafts[shot.shot_id].steps"><option :value="8">8</option><option :value="12">12</option><option :value="16">16</option></select></label>
            </div>
            <button
              v-if="shot.suggested_duration != null && !durationFollowsVoice(shot)"
              class="btn ghost small adopt-btn"
              @click="adoptVoiceDuration(shot)"
            >
              采用配音建议时长 {{ num(defaultDuration(shot)) }} 秒
            </button>
            <span v-else-if="shot.suggested_duration != null" class="param-hint ok">
              当前时长已与配音建议时长（{{ num(defaultDuration(shot)) }} 秒）一致
            </span>
            <span v-if="shot.active_job" class="param-hint">
              该镜头有进行中的视频任务：这里的改动要等任务结束后重新生成才会生效。
            </span>
          </div>

          <div class="video-actions">
            <button class="btn secondary" :disabled="!shot.selected_image || busy || !!shot.active_job" @click="editorId = editorId === shot.shot_id ? '' : shot.shot_id; draft(shot)">{{ editorId === shot.shot_id ? '收起参数' : 'Motion / 参数' }}</button>
            <button v-if="!shot.active_job" class="btn primary" :disabled="!shot.selected_image || busy" @click="generate(shot)">{{ shot.videos.length ? '重新生成视频' : '生成视频' }}</button>
            <button v-else class="btn danger" :disabled="busyId === shot.active_job.id" @click="cancel(shot)">{{ busyId === shot.active_job.id ? '正在停止…' : '停止生成' }}</button>
            <!--
              单镜合音预览（T6）：画面定稿 + 配音定稿后，播一遍确认声画是否搭。
              无台词镜头（voice_status=silent）后端没有可混音的音频，混音永远做不出来，
              所以这里不给按钮，只留一句说明——否则就是必然落空的死按钮。
            -->
            <button
              v-if="mixEntryAvailable(shot)"
              class="btn secondary"
              :disabled="mixBusyId === shot.shot_id"
              :title="mixState(shot).ready ? '播放该镜头的画面+配音合音预览（临时文件，不产生版本）' : (mixState(shot).reasons[0] || '先检查合音条件')"
              @click="toggleMix(shot)"
            >
              {{
                mixBusyId === shot.shot_id
                  ? '检查合音条件…'
                  : mixLoadingId === shot.shot_id
                    ? '合成中…'
                    : mixPlayingId === shot.shot_id
                      ? '停止合音预览'
                      : '合音预览'
              }}
            </button>
            <span v-else class="param-hint">
              无台词镜头没有可混音的音频，合音预览只在有配音的镜头上可用（本镜可直接导出静音画面）。
            </span>
          </div>

          <!-- 合音条件：要么给出可播放结论，要么如实说明缺什么（不留死按钮） -->
          <div v-if="mixMap[shot.shot_id] !== undefined && !mixState(shot).ready" class="mix-block">
            <strong>暂时不能播放合音预览</strong>
            <ul>
              <li v-for="(reason, i) in mixState(shot).reasons" :key="i">{{ reason }}</li>
            </ul>
            <p>合音预览只做本地音视频混流，不调用生成模型、不占用显存，也不会产生新版本。</p>
            <!--
              说完「为什么不能播」必须给出真能点的下一步，否则就是死 UI（T6）。
              缺口分两种，各自只给对应的动作，绝不给「缺配音却让你重新生视频」的误导：
                * 缺配音（有台词没配音）→ 一键补配 + 重新检查；
                * 缺视频（有定稿图、无进行中任务）→ 生成/重新生成视频 + 重新检查；
                * 缺定稿图 → 只说明要回上一步选图，不给假按钮。
            -->
            <div class="mix-actions">
              <button class="btn ghost" :disabled="mixBusyId === shot.shot_id" @click="toggleMix(shot)">
                {{ mixBusyId === shot.shot_id ? '检查中…' : '重新检查合音条件' }}
              </button>
              <button
                v-if="mixLacksVoiceState(shot)"
                class="btn secondary"
                :disabled="fillVoiceBusy || !!shot.active_job"
                :title="
                  shot.active_job
                    ? '该镜头已有配音任务在进行，等它结束再检查合音条件'
                    : '为整集缺配音的镜头提交补配（已有版本则定稿最新版本）'
                "
                @click="fillMissingVoice()"
              >
                {{ fillVoiceBusy ? '正在补配…' : '一键补配缺配音镜头' }}
              </button>
              <button
                v-if="canGenerateForMix(shot)"
                class="btn secondary"
                :disabled="busy || !!shot.active_job"
                @click="generate(shot)"
              >
                {{ shot.videos.length ? '重新生成视频' : '先按当前条件生成视频' }}
              </button>
              <!--
                提示的优先级即「最该先解决的那件事」，顺序不能随意调换：
                缺配音 → 进行中任务 → 缺定稿图。否则「有任务在跑」的镜头会被
                误报成「还没有定稿图」（分支顺序写错就会给出完全错误的下一步）。
              -->
              <span v-if="mixLacksVoiceState(shot)" class="param-hint">
                镜头 {{ shot.shot_index }} 缺定稿配音，所以合不出人声：补配完成后回来点「重新检查合音条件」即可试听。
              </span>
              <span v-else-if="shot.active_job" class="param-hint">
                该镜头有任务在进行中（{{ shot.active_job.progress_message || '排队中' }}），等它结束（或先停止）再检查合音条件。
              </span>
              <span v-else-if="mixLacksVideo(shot) && !shot.selected_image" class="param-hint">
                镜头 {{ shot.shot_index }} 还没有定稿图，无法生成视频：请回到「图像审核」确定最终图片。
              </span>
            </div>
          </div>
          <div v-else-if="mixState(shot).ready" class="mix-ready">
            合音条件已就绪：画面 {{ seconds(mixState(shot).videoDuration) }} 秒 · 配音
            {{ seconds(mixState(shot).voiceDuration) }} 秒
            <template v-if="mixState(shot).fellBack">（配音未定稿，用最新版本兜底）</template>
          </div>

          <!-- 合音播放器（T6）：真实「画面+配音」MP4，用 <video> 才能核对口型 -->
          <div v-if="mixPlayUrl && mixPlayingId === shot.shot_id" class="mix-player">
            <div class="mix-player-head">
              <strong>镜头 {{ shot.shot_index }} 合音预览</strong>
              <span v-if="mixPlayLoading" class="param-hint">正在混流并加载…（纯 CPU，不占用显存）</span>
              <button class="btn ghost" @click="stopMix">关闭预览</button>
            </div>
            <video
              :key="mixPlayUrl"
              :src="mixPlayUrl"
              controls
              playsinline
              preload="metadata"
              class="mix-video"
              @canplay="onMixCanPlay"
              @loadedmetadata="onMixCanPlay"
              @error="onMixPlayError"
            ></video>
            <p class="param-hint">临时文件：每次播放都会重新混流，不落库、不产生版本。</p>
          </div>

          <!-- 播放失败提示挂在常驻区域：播放器已卸载，原因仍要说清 -->
          <p v-if="mixPlayError && mixPlayErrorShotId === shot.shot_id" class="mix-error">
            {{ mixPlayError }}
          </p>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.video-production{margin-bottom:22px}.video-heading{display:flex;justify-content:space-between;align-items:center;gap:20px;background:var(--surface);border:1px solid var(--border);border-radius:13px 13px 0 0;padding:22px}.video-heading>div>span{font-size:10px;letter-spacing:1.2px;color:var(--accent);font-weight:700}.video-heading h3{font-size:20px;margin:5px 0 6px}.video-heading p{font-size:12px;color:var(--text-secondary);margin:0;line-height:1.6;max-width:640px}.video-summary{display:flex;gap:20px;align-items:center;padding:11px 22px;background:var(--accent-soft);color:var(--text-secondary);font-size:11px;border:1px solid #dfe3fa;border-top:0;flex-wrap:wrap}.video-summary strong{color:var(--accent)}.video-summary .active{margin-left:auto;color:var(--accent)}.video-warn{margin:12px 0 0;padding:10px 14px;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;font-size:12px;color:#a15d16;line-height:1.7}.video-notice{padding:10px 14px;background:#edf8f2;color:#236a47;border-radius:8px;font-size:12px;margin:12px 0 0}.video-list{display:flex;flex-direction:column;gap:12px;margin-top:14px}.video-shot{display:grid;grid-template-columns:210px minmax(0,1fr);gap:18px;padding:16px;background:var(--surface);border:1px solid var(--border);border-radius:12px}.shot-source{position:relative;align-self:start}.shot-source img,.missing-image{display:block;width:100%;aspect-ratio:16/10;object-fit:cover;background:#eef1f5;border-radius:8px}.shot-source>span{position:absolute;left:8px;top:8px;background:rgba(24,29,42,.82);color:#fff;padding:3px 8px;border-radius:5px;font-size:10px}.missing-image{display:grid;place-items:center;color:var(--text-tertiary);font-size:12px}.shot-video-main>p:first-child{font-size:12px;color:var(--text-secondary);margin:0 0 10px;line-height:1.6}.shot-video-main video{display:block;width:100%;max-height:330px;background:#151923;border-radius:8px}
/* 配音时长卡片 */
.voice-hint{margin:0 0 10px;padding:10px 12px;border-radius:9px;background:#f5f7fb;border:1px solid #e3e7f0;font-size:11px;color:var(--text-secondary)}
.voice-hint.ok{background:#f3faf6;border-color:#cee7d9}
.voice-hint.warn{background:#fff8ee;border-color:#eed9ac}
.voice-hint.info{background:#f5f7fb;border-color:#e3e7f0}
.vh-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:7px}
.vh-badge{font-size:10px;padding:3px 8px;border-radius:99px;background:#eef0f4;color:var(--text-secondary);white-space:nowrap}
.voice-hint.ok .vh-badge{background:#e4f4ea;color:#236a47}
.voice-hint.warn .vh-badge{background:#fdeed6;color:#a15d16}
.vh-version{font-size:10px;color:var(--text-tertiary)}
.vh-lead{margin-left:auto;font-size:12px;color:var(--accent)}
.vh-grid{display:flex;gap:16px;flex-wrap:wrap;font-size:10px;color:var(--text-tertiary);margin-bottom:6px}
.vh-grid strong{display:block;font-size:12px;color:var(--text);margin-top:2px}
.vh-grid strong.accent{color:var(--accent)}
.vh-notice{margin:0;font-size:11px;line-height:1.65;color:var(--text-secondary)}
.vh-notice.ok{color:#236a47}
.video-progress>div:first-child{display:flex;justify-content:space-between;font-size:11px;color:var(--text-secondary);margin-bottom:7px}.video-progress strong{color:var(--accent)}.track{height:6px;border-radius:99px;background:#e7eaf0;overflow:hidden}.track i{display:block;height:100%;background:var(--accent);transition:width .2s}.track-hint{margin:6px 0 0;font-size:10px;color:var(--text-tertiary)}
.video-meta{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:7px;color:var(--text-secondary);font-size:10px}.video-meta select{max-width:190px;min-height:30px;font-size:10px}.video-meta a{margin-left:auto;color:var(--accent);font-size:11px}.meta-warn{color:#a15d16;background:#fff6e7;border-radius:6px;padding:2px 7px}.video-placeholder{color:var(--text-tertiary);font-size:12px}
.video-failed{display:flex;align-items:center;gap:9px;flex-wrap:wrap;margin-top:10px;padding:9px 12px;background:#fff8f7;border:1px solid #f0d0cc;border-radius:8px;font-size:11px}
.vf-state{font-size:10px;padding:3px 8px;border-radius:99px;background:#fff0ef;color:#a23b35;white-space:nowrap}
.vf-state.cancelled{background:#f3f4f6;color:#6b7280}
.vf-msg{flex:1 1 220px;color:var(--text-secondary);line-height:1.6}
.mix-block{margin-top:9px;font-size:11px;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 11px;color:#a15d16;line-height:1.7}.mix-block ul{margin:5px 0;padding-left:16px}.mix-block p{margin:4px 0 0;color:#8a6a3a}
.mix-actions{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}
.mix-actions .param-hint{margin:0;flex:1 1 220px}
.vh-notice.warn{color:#a15d16}.mix-ready{margin-top:9px;font-size:11px;color:#236a47;background:#f3faf6;border:1px solid #cee7d9;border-radius:8px;padding:8px 11px}
.mix-player{margin-top:10px;border:1px solid #e3e8ef;border-radius:10px;padding:10px;background:#fff}
.mix-player-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.mix-video{width:100%;max-width:520px;border-radius:8px;background:#000;display:block}
.mix-error{margin:6px 0 0;font-size:11px;color:#c0392b}
.video-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}.video-actions .btn{font-size:11px;padding:8px 12px}.btn.danger{background:#fff0ef;color:#a23b35;border:1px solid #f0d0cc}.btn.small{font-size:11px;padding:6px 10px}
.motion-editor{padding:12px;background:var(--page);border-radius:9px}.motion-editor>label{display:block;font-size:11px;color:var(--text-secondary);margin-bottom:10px}.motion-editor textarea{width:100%;margin-top:5px;font-size:12px;line-height:1.5}.video-params{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}.video-params label{font-size:10px;color:var(--text-secondary)}.video-params input,.video-params select{width:100%;margin-top:4px;min-height:34px;font-size:11px}.param-hint{display:block;margin-top:4px;font-size:10px;color:var(--text-tertiary)}.param-hint.ok{color:#236a47}.adopt-btn{margin-top:9px}.video-empty{padding:40px;text-align:center;color:var(--text-secondary)}
@media(max-width:700px){.video-heading{align-items:flex-start;flex-direction:column}.video-heading .btn{width:100%}.video-summary{flex-wrap:wrap;gap:8px 14px}.video-summary .active{margin-left:0}.video-shot{grid-template-columns:1fr}.shot-source{max-width:320px}.video-params{grid-template-columns:repeat(2,1fr)}.video-meta a{margin-left:0}.vh-lead{margin-left:0}}
</style>
