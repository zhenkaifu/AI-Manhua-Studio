<script setup>
/**
 * T9 · 单镜局部返工抽屉（ShotReworkDrawer）。
 *
 * 严格遵循后端 T5 契约（POST /api/v1/shots/{shot_id}/rework）：
 *   - 四个动作（image / video / voice / duration）的禁用态与原因文案全部严格绑定
 *     时间轴下发的 ``shot.blockers``，前端绝不自行放行或制造死按钮；
 *   - 提交成功后通知父组件立即刷新时间轴并自动轮询，直到单镜任务收敛；
 *   - 抽屉内全部音视频播放器在 ``@error`` 时同步复位 URL、播放态与加载态，
 *     并保留独立错误提示与重试加载入口，杜绝黑框半死 UI。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
import {
  REWORK_ACTION_ORDER,
  createMediaPlayerState,
  normalizeShotBlockers,
  resetMediaPlayerOnError,
  seconds,
  validateReworkDuration,
} from './stages/voiceMix';

const props = defineProps({
  open: { type: Boolean, default: false },
  episodeId: { type: String, default: '' },
  shot: { type: Object, default: null },
  exportRunning: { type: Boolean, default: false },
});

const emit = defineEmits(['close', 'submitted', 'refresh']);

const TAB_META = {
  image: { short: '重抽图', title: '改提示词重抽定稿图' },
  video: { short: '重生成视频', title: '重新生成分镜视频' },
  voice: { short: '重配音', title: '改台词 / 换音色重配音' },
  duration: { short: '调整时长', title: '调整镜头时长' },
};

const activeTab = ref('image');
const submittingAction = ref('');
const cancellingJob = ref(false);
const error = ref('');
const notice = ref('');

// 辅助数据源（打开抽屉或切换镜头时按需加载）
const promptLoading = ref(false);
const promptData = ref(null);
const voicesLoading = ref(false);
const voiceOptions = ref([]);
const shotVoiceData = ref(null);
const profiles = ref([]);
let loadSeq = 0;

// 四动作表单草稿
const imageForm = ref({
  prompt: '',
  negative_prompt: '',
  seed: '',
  steps: '',
  width: '',
  height: '',
  profile_id: '',
});

const videoForm = ref({
  motion_prompt: '',
  negative_prompt: '',
  seed: '',
  steps: '',
  fps: '',
  width: '',
  height: '',
  profile_id: '',
});

const voiceForm = ref({
  text: '',
  voice: '',
});

const durationForm = ref({
  duration: '',
});

// 抽屉内媒体预览状态（严格同步复位 onError）
const imageLoadError = ref('');
const imageDisplayUrl = ref('');
const drawerVideoPlayer = ref(createMediaPlayerState());
const drawerVoicePlayer = ref(createMediaPlayerState());
const auditionPlayer = ref({
  ...createMediaPlayerState(),
  voiceName: '',
});
const auditionBusy = ref(false);

const blockers = computed(() => normalizeShotBlockers(props.shot));
const currentBlocker = computed(() => blockers.value.byAction[activeTab.value]);
const activeJob = computed(() => {
  const job = props.shot?.activeJob || props.shot?.active_job || null;
  return job && ['pending', 'running'].includes(job.status) ? job : null;
});
const showRealJobProgress = computed(
  () => activeJob.value?.status === 'running' && Number(activeJob.value?.progress) > 0
);
const durationCheck = computed(() => validateReworkDuration(durationForm.value.duration));

const resolvedImageUrl = computed(() => api.resolveMediaUrl(props.shot?.image_url || ''));
const resolvedVideoUrl = computed(() => api.resolveMediaUrl(props.shot?.video_url || ''));
const resolvedVoiceUrl = computed(() => api.resolveMediaUrl(props.shot?.voice_url || ''));

function releaseAuditionBlob() {
  if (auditionPlayer.value.url && auditionPlayer.value.url.startsWith('blob:')) {
    try {
      URL.revokeObjectURL(auditionPlayer.value.url);
    } catch {}
  }
}

function resetAllMediaPlayers() {
  releaseAuditionBlob();
  imageLoadError.value = '';
  imageDisplayUrl.value = resolvedImageUrl.value;
  drawerVideoPlayer.value = createMediaPlayerState(resolvedVideoUrl.value);
  drawerVoicePlayer.value = createMediaPlayerState(resolvedVoiceUrl.value);
  auditionPlayer.value = { ...createMediaPlayerState(), voiceName: '' };
}

function onDrawerImageError() {
  imageDisplayUrl.value = '';
  imageLoadError.value = '定稿图加载失败：图片文件可能已丢失或尚未落盘，请点击「重新加载」或重抽图。';
}

function reloadDrawerImage() {
  if (!resolvedImageUrl.value) return;
  imageLoadError.value = '';
  imageDisplayUrl.value = `${resolvedImageUrl.value}?t=${Date.now()}`;
}

function onDrawerVideoError() {
  drawerVideoPlayer.value = resetMediaPlayerOnError(
    drawerVideoPlayer.value,
    '分镜视频播放失败：视频文件可能已失效或浏览器无法解码，请点击「重新加载视频」或重新生成视频。',
    props.shot?.shot_id || ''
  );
}

function reloadDrawerVideo() {
  if (!resolvedVideoUrl.value) return;
  drawerVideoPlayer.value = {
    ...createMediaPlayerState(`${resolvedVideoUrl.value}?t=${Date.now()}`),
    loading: true,
  };
}

function onDrawerVoiceError() {
  drawerVoicePlayer.value = resetMediaPlayerOnError(
    drawerVoicePlayer.value,
    '配音音频加载失败：音频文件可能已失效，请点击「重新加载配音」或重新配音。',
    props.shot?.shot_id || ''
  );
}

function reloadDrawerVoice() {
  if (!resolvedVoiceUrl.value) return;
  drawerVoicePlayer.value = {
    ...createMediaPlayerState(`${resolvedVoiceUrl.value}?t=${Date.now()}`),
    loading: true,
  };
}

function onAuditionError() {
  releaseAuditionBlob();
  auditionPlayer.value = {
    ...resetMediaPlayerOnError(
      auditionPlayer.value,
      '试听音频播放失败：临时音频流已失效，请重新点击「试听当前音色」。',
      props.shot?.shot_id || ''
    ),
    voiceName: '',
  };
}

function stopAudition() {
  releaseAuditionBlob();
  auditionPlayer.value = { ...createMediaPlayerState(), voiceName: '' };
}

function initFormsFromShot(shot) {
  error.value = '';
  notice.value = '';
  promptData.value = null;
  shotVoiceData.value = null;
  imageForm.value = {
    prompt: '',
    negative_prompt: '',
    seed: '',
    steps: '',
    width: '',
    height: '',
    profile_id: '',
  };
  videoForm.value = {
    motion_prompt: '',
    negative_prompt: '',
    seed: '',
    steps: '',
    fps: '',
    width: '',
    height: '',
    profile_id: '',
  };
  voiceForm.value = {
    text: shot?.dialogue || '',
    voice: '',
  };
  durationForm.value = {
    duration: shot?.duration != null && shot.duration > 0 ? String(shot.duration) : '4',
  };
}

async function loadDrawerContext(shot) {
  if (!shot?.shot_id) return;
  const seq = ++loadSeq;
  promptLoading.value = true;
  voicesLoading.value = true;

  const [promptRes, voiceListRes, shotVoicesRes, profilesRes] = await Promise.allSettled([
    api.getShotPrompt(shot.shot_id),
    voiceOptions.value.length ? Promise.resolve({ voices: voiceOptions.value }) : api.voiceVoices('zh-'),
    api.shotVoices(shot.shot_id),
    profiles.value.length ? Promise.resolve({ profiles: profiles.value }) : api.profiles(),
  ]);

  if (seq !== loadSeq) return;
  promptLoading.value = false;
  voicesLoading.value = false;

  if (promptRes.status === 'fulfilled' && promptRes.value) {
    promptData.value = promptRes.value;
    if (!imageForm.value.prompt) {
      imageForm.value.prompt = promptRes.value.prompt || '';
    }
    if (!imageForm.value.negative_prompt) {
      imageForm.value.negative_prompt = promptRes.value.negative_prompt || '';
    }
  }
  if (voiceListRes.status === 'fulfilled' && voiceListRes.value) {
    voiceOptions.value = Array.isArray(voiceListRes.value.voices) ? voiceListRes.value.voices : [];
  }
  if (shotVoicesRes.status === 'fulfilled' && shotVoicesRes.value) {
    shotVoiceData.value = shotVoicesRes.value;
    if (!voiceForm.value.text) {
      voiceForm.value.text = shotVoicesRes.value.default_text || shot.dialogue || '';
    }
    if (!voiceForm.value.voice) {
      voiceForm.value.voice =
        shotVoicesRes.value.recommended_voice ||
        shotVoicesRes.value.character_default_voice ||
        '';
    }
  }
  if (profilesRes.status === 'fulfilled' && profilesRes.value) {
    profiles.value = Array.isArray(profilesRes.value.profiles) ? profilesRes.value.profiles : [];
  }
}

function restoreBuiltPrompt() {
  if (!promptData.value) return;
  imageForm.value.prompt = promptData.value.built_prompt || '';
  imageForm.value.negative_prompt = promptData.value.built_negative_prompt || '';
}

function optionalInt(raw) {
  if (raw === null || raw === undefined || String(raw).trim() === '') return undefined;
  const n = Number(raw);
  return Number.isFinite(n) ? Math.trunc(n) : undefined;
}

function buildReworkPayload(action) {
  if (action === 'image') {
    const body = { action: 'image' };
    if (imageForm.value.prompt.trim()) body.prompt = imageForm.value.prompt.trim();
    if (imageForm.value.negative_prompt.trim()) {
      body.negative_prompt = imageForm.value.negative_prompt.trim();
    }
    const seed = optionalInt(imageForm.value.seed);
    const steps = optionalInt(imageForm.value.steps);
    const width = optionalInt(imageForm.value.width);
    const height = optionalInt(imageForm.value.height);
    if (seed !== undefined && seed >= 0) body.seed = seed;
    if (steps !== undefined) body.steps = steps;
    if (width !== undefined) body.width = width;
    if (height !== undefined) body.height = height;
    if (imageForm.value.profile_id) body.profile_id = imageForm.value.profile_id;
    return body;
  }
  if (action === 'video') {
    const body = { action: 'video' };
    if (videoForm.value.motion_prompt.trim()) {
      body.motion_prompt = videoForm.value.motion_prompt.trim();
    }
    if (videoForm.value.negative_prompt.trim()) {
      body.negative_prompt = videoForm.value.negative_prompt.trim();
    }
    const seed = optionalInt(videoForm.value.seed);
    const steps = optionalInt(videoForm.value.steps);
    const fps = optionalInt(videoForm.value.fps);
    const width = optionalInt(videoForm.value.width);
    const height = optionalInt(videoForm.value.height);
    if (seed !== undefined && seed >= 0) body.seed = seed;
    if (steps !== undefined) body.steps = steps;
    if (fps !== undefined) body.fps = fps;
    if (width !== undefined) body.width = width;
    if (height !== undefined) body.height = height;
    if (videoForm.value.profile_id) body.profile_id = videoForm.value.profile_id;
    return body;
  }
  if (action === 'voice') {
    const body = { action: 'voice' };
    if (voiceForm.value.text.trim()) body.text = voiceForm.value.text.trim();
    if (voiceForm.value.voice) body.voice = voiceForm.value.voice;
    return body;
  }
  return {
    action: 'duration',
    duration: durationCheck.value.value,
  };
}

async function submitAction(action) {
  if (!props.shot?.shot_id || submittingAction.value) return;
  const blocker = blockers.value.byAction[action];
  if (!blocker || !blocker.ready) return;
  if (action === 'duration' && !durationCheck.value.valid) return;

  submittingAction.value = action;
  error.value = '';
  notice.value = '';
  try {
    const result = await api.reworkShot(props.shot.shot_id, buildReworkPayload(action));
    notice.value = result?.notice || `已提交镜头 ${props.shot.shot_index} 的${blocker.label}请求。`;
    emit('submitted', { shotId: props.shot.shot_id, action, result });
    emit('refresh');
  } catch (e) {
    error.value = e.message || '提交单镜返工失败';
    emit('refresh');
  } finally {
    submittingAction.value = '';
  }
}

async function previewVoiceAudition() {
  if (!props.shot?.shot_id || auditionBusy.value) return;
  const voiceBlocker = blockers.value.byAction.voice;
  if (!voiceBlocker?.ready) return;
  const text = voiceForm.value.text.trim();
  if (!text) return;

  stopAudition();
  auditionBusy.value = true;
  error.value = '';
  try {
    const res = await api.previewVoice(props.shot.shot_id, {
      text,
      voice: voiceForm.value.voice || undefined,
    });
    auditionPlayer.value = {
      ...createMediaPlayerState(res.url),
      loading: true,
      voiceName: res.voice || voiceForm.value.voice || '',
    };
  } catch (e) {
    auditionPlayer.value = {
      ...resetMediaPlayerOnError(
        auditionPlayer.value,
        `配音试听生成失败：${e.message || '请稍后重试'}`,
        props.shot.shot_id
      ),
      voiceName: '',
    };
  } finally {
    auditionBusy.value = false;
  }
}

async function cancelActiveShotJob() {
  const job = activeJob.value;
  if (!job?.id || cancellingJob.value) return;
  cancellingJob.value = true;
  error.value = '';
  try {
    if (job.target_type === 'voice') {
      await api.cancelVoiceJob(job.id);
    } else {
      await api.cancelJob(job.id);
    }
    notice.value = `已请求停止镜头 ${props.shot?.shot_index} 的${job.kind_label || '生成'}任务。`;
    emit('refresh');
  } catch (e) {
    error.value = `停止任务失败：${e.message || '请重试'}`;
  } finally {
    cancellingJob.value = false;
  }
}

function handleKeydown(event) {
  if (event.key === 'Escape' && props.open) {
    emit('close');
  }
}

watch(
  () => [props.open, props.shot?.shot_id],
  ([isOpen, shotId], [wasOpen, prevShotId] = [false, '']) => {
    if (!isOpen) {
      stopAudition();
      return;
    }
    if (shotId && (!wasOpen || shotId !== prevShotId)) {
      initFormsFromShot(props.shot);
      resetAllMediaPlayers();
      loadDrawerContext(props.shot);
    }
  },
  { immediate: true }
);

// 轮询刷新时间轴后，如果素材 URL 产生新版本，同步更新抽屉预览地址（不覆盖用户草稿）
watch(resolvedImageUrl, (next, prev) => {
  if (props.open && next !== prev) {
    imageLoadError.value = '';
    imageDisplayUrl.value = next ? `${next}?t=${Date.now()}` : '';
  }
});

watch(resolvedVideoUrl, (next, prev) => {
  if (props.open && next !== prev) {
    drawerVideoPlayer.value = createMediaPlayerState(next ? `${next}?t=${Date.now()}` : '');
  }
});

watch(resolvedVoiceUrl, (next, prev) => {
  if (props.open && next !== prev) {
    drawerVoicePlayer.value = createMediaPlayerState(next ? `${next}?t=${Date.now()}` : '');
  }
});

onMounted(() => {
  window.addEventListener('keydown', handleKeydown);
});

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleKeydown);
  releaseAuditionBlob();
});
</script>

<template>
  <Teleport to="body">
    <div
      v-if="open && shot"
      class="srd-backdrop"
      role="dialog"
      aria-modal="true"
      :aria-label="`镜头 ${shot.shot_index} 单镜局部返工`"
      @click.self="emit('close')"
    >
      <aside class="srd-drawer">
        <header class="srd-header">
          <div>
            <span class="srd-overline">单镜局部返工 · 保留历史版本</span>
            <h3>镜头 {{ shot.shot_index }}</h3>
            <div class="srd-meta">
              <span class="srd-chip">{{ shot.timeRangeText }}</span>
              <span class="srd-chip">片段 {{ shot.segmentDurationText }} 秒</span>
              <span v-if="shot.needsRecompose" class="srd-chip recompose">待重合片</span>
              <span
                v-for="badge in shot.degradationBadges"
                :key="badge.key"
                class="srd-chip"
                :class="badge.tone"
                :title="badge.detail"
              >
                {{ badge.label }}
              </span>
            </div>
          </div>
          <button type="button" class="btn ghost small" @click="emit('close')">关闭</button>
        </header>

        <div class="srd-body">
          <p v-if="exportRunning" class="srd-warn">
            整集导出正在进行中：为防止成片与素材不一致，后端已暂时锁定单镜返工，等待导出完成或先停止导出后即可操作。
          </p>
          <p v-if="error" class="error">{{ error }}</p>
          <p v-if="notice" class="srd-notice">{{ notice }}</p>

          <!-- 当前单镜进行中任务（真实状态 + 仅运行中有真实百分比时展示进度条） -->
          <div v-if="activeJob" class="srd-job">
            <div class="srd-job-head">
              <span class="srd-job-pill" :class="activeJob.status">
                {{ activeJob.status === 'running' ? '执行中' : '排队中' }}
              </span>
              <strong>{{ activeJob.kind_label || '生成任务' }}：{{ activeJob.progress_message || '处理中' }}</strong>
              <span v-if="showRealJobProgress" class="srd-job-pct">{{ activeJob.progress }}%</span>
            </div>
            <div
              v-if="showRealJobProgress"
              class="srd-track"
              role="progressbar"
              :aria-valuenow="activeJob.progress"
              aria-valuemin="0"
              aria-valuemax="100"
            >
              <i :style="{ width: `${activeJob.progress}%` }"></i>
            </div>
            <p v-else class="srd-hint">
              任务进行中，时间轴会自动轮询更新结果；如需中断可点击停止。
            </p>
            <div class="srd-job-actions">
              <button
                type="button"
                class="btn ghost small"
                :disabled="cancellingJob"
                @click="cancelActiveShotJob"
              >
                {{ cancellingJob ? '正在停止…' : '停止当前任务' }}
              </button>
            </div>
          </div>

          <!-- 当前素材与剧本回溯预览 -->
          <section class="srd-preview">
            <div class="srd-media-grid">
              <div class="srd-media-box">
                <span class="srd-media-label">定稿图</span>
                <img
                  v-if="imageDisplayUrl"
                  :src="imageDisplayUrl"
                  :alt="`镜头 ${shot.shot_index} 定稿图`"
                  @error="onDrawerImageError"
                />
                <div v-else-if="imageLoadError" class="srd-media-error">
                  <p>{{ imageLoadError }}</p>
                  <button type="button" class="btn secondary small" @click="reloadDrawerImage">
                    重新加载图片
                  </button>
                </div>
                <div v-else class="srd-media-empty">
                  {{ shot.missing_reason || '暂无定稿图' }}
                </div>
              </div>

              <div class="srd-media-box">
                <span class="srd-media-label">分镜视频</span>
                <video
                  v-if="drawerVideoPlayer.url"
                  :key="drawerVideoPlayer.url"
                  :src="drawerVideoPlayer.url"
                  controls
                  playsinline
                  preload="metadata"
                  @canplay="drawerVideoPlayer.loading = false"
                  @play="drawerVideoPlayer.playing = true"
                  @pause="drawerVideoPlayer.playing = false"
                  @ended="drawerVideoPlayer.playing = false"
                  @error="onDrawerVideoError"
                ></video>
                <div v-else-if="drawerVideoPlayer.error" class="srd-media-error">
                  <p>{{ drawerVideoPlayer.error }}</p>
                  <button
                    v-if="resolvedVideoUrl"
                    type="button"
                    class="btn secondary small"
                    @click="reloadDrawerVideo"
                  >
                    重新加载视频
                  </button>
                </div>
                <div v-else class="srd-media-empty">暂无分镜视频（导出将使用定稿图定格）</div>
              </div>
            </div>

            <div class="srd-voice-box">
              <div class="srd-voice-head">
                <span class="srd-media-label">
                  当前配音{{ shot.voice_version ? ` · v${shot.voice_version}` : '' }}
                </span>
                <span v-if="drawerVoicePlayer.playing" class="srd-playing-tag">播放中</span>
              </div>
              <audio
                v-if="drawerVoicePlayer.url"
                :key="drawerVoicePlayer.url"
                :src="drawerVoicePlayer.url"
                controls
                preload="metadata"
                class="srd-audio"
                @canplay="drawerVoicePlayer.loading = false"
                @play="drawerVoicePlayer.playing = true"
                @pause="drawerVoicePlayer.playing = false"
                @ended="drawerVoicePlayer.playing = false"
                @error="onDrawerVoiceError"
              ></audio>
              <div v-else-if="drawerVoicePlayer.error" class="srd-media-error inline">
                <p>{{ drawerVoicePlayer.error }}</p>
                <button
                  v-if="resolvedVoiceUrl"
                  type="button"
                  class="btn secondary small"
                  @click="reloadDrawerVoice"
                >
                  重新加载配音
                </button>
              </div>
              <p v-else class="srd-hint">
                {{ shot.hasDialogue ? '当前镜头尚无可用配音文件' : '该镜头无台词，无需配音' }}
              </p>
            </div>

            <div class="srd-script-meta">
              <p v-if="shot.scene || shot.camera">
                <strong>场景/景别：</strong>{{ [shot.scene, shot.camera].filter(Boolean).join(' · ') }}
              </p>
              <p v-if="shot.action"><strong>动作：</strong>{{ shot.action }}</p>
              <p><strong>台词：</strong>{{ shot.dialogue || '（无台词）' }}</p>
              <p><strong>字幕：</strong>{{ shot.subtitle || '（无字幕）' }}</p>
            </div>
          </section>

          <!-- 四动作标签页（全部严格绑定后端 blockers） -->
          <nav class="srd-tabs" aria-label="返工动作切换">
            <button
              v-for="action in REWORK_ACTION_ORDER"
              :key="action"
              type="button"
              class="srd-tab"
              :class="{
                active: activeTab === action,
                blocked: !blockers.byAction[action].ready,
              }"
              @click="activeTab = action"
            >
              <span>{{ TAB_META[action].short }}</span>
              <em v-if="!blockers.byAction[action].ready" class="srd-tab-lock">受限</em>
            </button>
          </nav>

          <!-- 当前动作的后端 blocker 说明 -->
          <div v-if="!currentBlocker.ready" class="srd-blocker">
            <strong>当前无法执行「{{ currentBlocker.label }}」：</strong>
            <span>{{ currentBlocker.reason }}</span>
          </div>

          <!-- 1. 改提示词重抽图 -->
          <section v-if="activeTab === 'image'" class="srd-panel">
            <div class="srd-panel-head">
              <h4>{{ TAB_META.image.title }}</h4>
              <button
                v-if="promptData?.built_prompt"
                type="button"
                class="btn ghost small"
                :disabled="!blockers.byAction.image.ready || submittingAction !== ''"
                @click="restoreBuiltPrompt"
              >
                恢复档案提示词
              </button>
            </div>
            <p v-if="promptLoading" class="srd-hint">正在读取该镜头当前提示词…</p>
            <label class="srd-field">
              正向提示词（Prompt）
              <textarea
                v-model="imageForm.prompt"
                rows="4"
                placeholder="输入新的画面提示词；留空则沿用当前生效提示词"
                :disabled="submittingAction !== ''"
              ></textarea>
            </label>
            <label class="srd-field">
              反向提示词（Negative Prompt）
              <textarea
                v-model="imageForm.negative_prompt"
                rows="2"
                placeholder="可选，留空沿用默认反向提示词"
                :disabled="submittingAction !== ''"
              ></textarea>
            </label>
            <div class="srd-grid-2">
              <label class="srd-field">
                算力档位（可选）
                <select v-model="imageForm.profile_id" :disabled="submittingAction !== ''">
                  <option value="">沿用当前默认档位</option>
                  <option v-for="p in profiles" :key="p.name" :value="p.name">
                    {{ p.label || p.name }}
                  </option>
                </select>
              </label>
              <label class="srd-field">
                随机种子（留空随机）
                <input
                  v-model="imageForm.seed"
                  type="number"
                  min="0"
                  placeholder="随机"
                  :disabled="submittingAction !== ''"
                />
              </label>
              <label class="srd-field">
                步数（可选，1–60）
                <input
                  v-model="imageForm.steps"
                  type="number"
                  min="1"
                  max="60"
                  placeholder="默认"
                  :disabled="submittingAction !== ''"
                />
              </label>
              <div class="srd-size-row">
                <label class="srd-field">
                  宽
                  <input
                    v-model="imageForm.width"
                    type="number"
                    min="256"
                    max="2048"
                    placeholder="默认"
                    :disabled="submittingAction !== ''"
                  />
                </label>
                <label class="srd-field">
                  高
                  <input
                    v-model="imageForm.height"
                    type="number"
                    min="256"
                    max="2048"
                    placeholder="默认"
                    :disabled="submittingAction !== ''"
                  />
                </label>
              </div>
            </div>
            <div class="srd-submit-row">
              <button
                type="button"
                class="btn primary"
                :disabled="!blockers.byAction.image.ready || submittingAction !== ''"
                :title="blockers.byAction.image.reason || '提交重抽图任务'"
                @click="submitAction('image')"
              >
                {{ submittingAction === 'image' ? '正在提交…' : blockers.byAction.image.label }}
              </button>
              <span class="srd-hint">
                重抽图会新增图片版本，不覆盖历史定稿图；完成后自动刷新时间轴。
              </span>
            </div>
          </section>

          <!-- 2. 重生成视频 -->
          <section v-else-if="activeTab === 'video'" class="srd-panel">
            <div class="srd-panel-head">
              <h4>{{ TAB_META.video.title }}</h4>
            </div>
            <label class="srd-field">
              运动描述（Motion Prompt）
              <textarea
                v-model="videoForm.motion_prompt"
                rows="3"
                placeholder="例如：镜头缓慢推进，人物微微转头，衣角随风轻摆（留空使用后端默认运动词）"
                :disabled="submittingAction !== ''"
              ></textarea>
            </label>
            <label class="srd-field">
              反向提示词（可选）
              <textarea
                v-model="videoForm.negative_prompt"
                rows="2"
                placeholder="可选，留空沿用默认视频反向提示词"
                :disabled="submittingAction !== ''"
              ></textarea>
            </label>
            <div class="srd-grid-2">
              <label class="srd-field">
                算力档位（决定默认分辨率 / FPS / 步数）
                <select v-model="videoForm.profile_id" :disabled="submittingAction !== ''">
                  <option value="">沿用当前默认档位</option>
                  <option v-for="p in profiles" :key="p.name" :value="p.name">
                    {{ p.label || p.name }}
                  </option>
                </select>
              </label>
              <label class="srd-field">
                随机种子（留空随机）
                <input
                  v-model="videoForm.seed"
                  type="number"
                  min="0"
                  placeholder="随机"
                  :disabled="submittingAction !== ''"
                />
              </label>
              <label class="srd-field">
                帧率 FPS（留空跟档位走，4–24）
                <input
                  v-model="videoForm.fps"
                  type="number"
                  min="4"
                  max="24"
                  placeholder="按档位默认"
                  :disabled="submittingAction !== ''"
                />
              </label>
              <label class="srd-field">
                步数（留空跟档位走，1–60）
                <input
                  v-model="videoForm.steps"
                  type="number"
                  min="1"
                  max="60"
                  placeholder="按档位默认"
                  :disabled="submittingAction !== ''"
                />
              </label>
            </div>
            <div class="srd-submit-row">
              <button
                type="button"
                class="btn primary"
                :disabled="!blockers.byAction.video.ready || submittingAction !== ''"
                :title="blockers.byAction.video.reason || '提交重生成视频任务'"
                @click="submitAction('video')"
              >
                {{ submittingAction === 'video' ? '正在提交…' : blockers.byAction.video.label }}
              </button>
              <span class="srd-hint">
                基于当前定稿图重新生成动态视频，旧视频版本原样保留。
              </span>
            </div>
          </section>

          <!-- 3. 改台词 / 换音色重配音 -->
          <section v-else-if="activeTab === 'voice'" class="srd-panel">
            <div class="srd-panel-head">
              <h4>{{ TAB_META.voice.title }}</h4>
              <span v-if="shotVoiceData?.character_name" class="srd-hint">
                说话角色：{{ shotVoiceData.character_name }}
              </span>
            </div>
            <p v-if="voicesLoading" class="srd-hint">正在读取可用音色列表…</p>
            <label class="srd-field">
              音色
              <select v-model="voiceForm.voice" :disabled="submittingAction !== ''">
                <option value="">按角色档案 / 全局默认音色</option>
                <option v-for="v in voiceOptions" :key="v.name" :value="v.name">
                  {{ v.display_name || v.name }}（{{ v.name }}）
                </option>
                <option
                  v-if="voiceForm.voice && !voiceOptions.some((v) => v.name === voiceForm.voice)"
                  :value="voiceForm.voice"
                >
                  {{ voiceForm.voice }}（不在当前声音清单中）
                </option>
              </select>
            </label>
            <label class="srd-field">
              朗读台词（完整原文，不做截断）
              <textarea
                v-model="voiceForm.text"
                rows="4"
                placeholder="输入需要朗读的台词内容；留空则使用当前分镜对白"
                :disabled="submittingAction !== ''"
              ></textarea>
            </label>

            <div class="srd-audition-bar">
              <button
                type="button"
                class="btn secondary small"
                :disabled="
                  !blockers.byAction.voice.ready ||
                  !voiceForm.text.trim() ||
                  auditionBusy ||
                  submittingAction !== ''
                "
                :title="blockers.byAction.voice.reason || '先试听当前台词与音色（不落库）'"
                @click="previewVoiceAudition"
              >
                {{ auditionBusy ? '正在生成试听…' : '试听当前音色（不落库）' }}
              </button>
              <button
                v-if="auditionPlayer.url"
                type="button"
                class="btn ghost small"
                @click="stopAudition"
              >
                关闭试听
              </button>
              <span v-if="auditionPlayer.voiceName" class="srd-hint">
                试听音色：{{ auditionPlayer.voiceName }}
              </span>
            </div>

            <audio
              v-if="auditionPlayer.url"
              :key="auditionPlayer.url"
              :src="auditionPlayer.url"
              controls
              autoplay
              class="srd-audio"
              @canplay="auditionPlayer.loading = false"
              @play="auditionPlayer.playing = true"
              @pause="auditionPlayer.playing = false"
              @ended="auditionPlayer.playing = false"
              @error="onAuditionError"
            ></audio>
            <p v-if="auditionPlayer.error" class="error">{{ auditionPlayer.error }}</p>

            <div class="srd-submit-row">
              <button
                type="button"
                class="btn primary"
                :disabled="!blockers.byAction.voice.ready || submittingAction !== ''"
                :title="blockers.byAction.voice.reason || '提交重新配音任务'"
                @click="submitAction('voice')"
              >
                {{ submittingAction === 'voice' ? '正在提交…' : blockers.byAction.voice.label }}
              </button>
              <span class="srd-hint">
                生成新版本配音后，时间轴会标记「待重合片」，点击「快速重合片」即可仅重渲染本镜。
              </span>
            </div>
          </section>

          <!-- 4. 调整时长 -->
          <section v-else class="srd-panel">
            <div class="srd-panel-head">
              <h4>{{ TAB_META.duration.title }}</h4>
            </div>
            <div class="srd-duration-facts">
              <div>
                <span>当前剧本时长</span>
                <strong>{{ seconds(shot.duration) }} 秒</strong>
              </div>
              <div>
                <span>当前时间轴片段时长</span>
                <strong>{{ shot.segmentDurationText }} 秒</strong>
              </div>
              <div>
                <span>当前起止区间</span>
                <strong>{{ shot.timeRangeText }}</strong>
              </div>
            </div>
            <label class="srd-field">
              目标镜头时长（1–600 整数秒）
              <input
                v-model="durationForm.duration"
                type="number"
                min="1"
                max="600"
                step="1"
                :disabled="submittingAction !== ''"
              />
            </label>
            <p v-if="!durationCheck.valid" class="srd-warn">{{ durationCheck.reason }}</p>
            <p class="srd-hint">
              注意：若该镜配音实测时长更长，导出时仍会自动拉长镜头以避免截断人声；如已有分镜视频，系统会标记下游需复核。
            </p>
            <div class="srd-submit-row">
              <button
                type="button"
                class="btn primary"
                :disabled="
                  !blockers.byAction.duration.ready ||
                  !durationCheck.valid ||
                  submittingAction !== ''
                "
                :title="
                  blockers.byAction.duration.reason ||
                  durationCheck.reason ||
                  '立即应用新的镜头时长'
                "
                @click="submitAction('duration')"
              >
                {{ submittingAction === 'duration' ? '正在保存…' : blockers.byAction.duration.label }}
              </button>
            </div>
          </section>
        </div>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.srd-backdrop{position:fixed;inset:0;background:rgba(15,20,33,.46);z-index:1200;display:flex;justify-content:flex-end}
.srd-drawer{width:min(580px,100vw);height:100vh;background:var(--surface,#fff);border-left:1px solid var(--border,#e5e7eb);display:flex;flex-direction:column;box-shadow:-12px 0 36px rgba(15,23,42,.18)}
.srd-header{display:flex;justify-content:space-between;align-items:flex-start;gap:14px;padding:18px 20px;border-bottom:1px solid var(--border,#e5e7eb);background:var(--page,#f8f9fc)}
.srd-overline{font-size:10px;letter-spacing:1px;color:var(--accent,#4f46e5);font-weight:700}
.srd-header h3{margin:4px 0 8px;font-size:18px}
.srd-meta{display:flex;gap:6px;flex-wrap:wrap}
.srd-chip{font-size:10px;padding:3px 8px;border-radius:99px;background:#eef0f4;color:var(--text-secondary,#525866);white-space:nowrap}
.srd-chip.recompose{background:#e0e7ff;color:#3730a3;font-weight:700}
.srd-chip.warn{background:#fff6e7;color:#a15d16}
.srd-chip.danger{background:#fdecea;color:#a3271f}
.srd-chip.info{background:#eef4ff;color:#2b54a8}
.srd-chip.muted{background:#f3f4f6;color:#6b7280}
.srd-body{flex:1;overflow-y:auto;padding:18px 20px 28px;display:flex;flex-direction:column;gap:14px}
.srd-warn{font-size:12px;color:#a15d16;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 12px;margin:0;line-height:1.6}
.srd-notice{font-size:12px;color:#236a47;background:#edf8f2;border:1px solid #cee7d9;border-radius:8px;padding:9px 12px;margin:0;line-height:1.6}
.srd-job{padding:12px 14px;border-radius:10px;border:1px solid #c8d2f2;background:#f7f9ff}
.srd-job-head{display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:12px}
.srd-job-pill{font-size:10px;padding:3px 8px;border-radius:99px;background:#eef2ff;color:#3f4bb5;font-weight:600}
.srd-job-pill.pending{background:#fff6e7;color:#a15d16}
.srd-job-pct{margin-left:auto;font-weight:700;color:var(--accent,#4f46e5)}
.srd-track{height:6px;border-radius:99px;background:#e3e7f2;overflow:hidden;margin-top:9px}
.srd-track i{display:block;height:100%;background:var(--accent,#4f46e5);transition:width .2s}
.srd-job-actions{margin-top:9px}
.srd-preview{border:1px solid var(--border,#e5e7eb);border-radius:10px;padding:13px;background:var(--page,#f8f9fc);display:flex;flex-direction:column;gap:11px}
.srd-media-grid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.srd-media-box{display:flex;flex-direction:column;gap:6px}
.srd-media-label{font-size:11px;font-weight:600;color:var(--text-secondary,#525866)}
.srd-media-box img,.srd-media-box video{display:block;width:100%;aspect-ratio:16/10;object-fit:cover;border-radius:8px;background:#151923}
.srd-media-empty{display:grid;place-items:center;text-align:center;aspect-ratio:16/10;padding:10px;border-radius:8px;background:#eef1f6;color:var(--text-tertiary,#7a8190);font-size:11px;line-height:1.5}
.srd-media-error{display:flex;flex-direction:column;gap:8px;align-items:flex-start;justify-content:center;padding:10px;border-radius:8px;background:#fff4f3;border:1px solid #f0c9c5;color:#a3271f;font-size:11px;line-height:1.5}
.srd-media-error p{margin:0}
.srd-media-error.inline{flex-direction:row;align-items:center;justify-content:space-between;flex-wrap:wrap}
.srd-voice-box{display:flex;flex-direction:column;gap:6px}
.srd-voice-head{display:flex;align-items:center;gap:8px}
.srd-playing-tag{font-size:10px;padding:2px 7px;border-radius:99px;background:#edf8f2;color:#236a47;font-weight:600}
.srd-audio{display:block;width:100%;height:34px}
.srd-script-meta{display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--text-secondary,#525866);line-height:1.6}
.srd-script-meta p{margin:0;white-space:pre-wrap;word-break:break-word}
.srd-script-meta strong{color:var(--text,#111827)}
.srd-tabs{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:6px}
.srd-tab{display:flex;align-items:center;justify-content:center;gap:5px;padding:9px 8px;border:1px solid var(--border,#e5e7eb);border-radius:8px;background:var(--page,#f8f9fc);font-size:12px;font-weight:600;color:var(--text-secondary,#525866);cursor:pointer;transition:all .15s}
.srd-tab.active{background:var(--accent,#4f46e5);border-color:var(--accent,#4f46e5);color:#fff}
.srd-tab.blocked:not(.active){opacity:.8}
.srd-tab-lock{font-style:normal;font-size:9px;padding:1px 5px;border-radius:99px;background:rgba(163,39,31,.12);color:#a3271f}
.srd-tab.active .srd-tab-lock{background:rgba(255,255,255,.22);color:#fff}
.srd-blocker{padding:10px 12px;border-radius:8px;background:#fff4f3;border:1px solid #f0c9c5;color:#a3271f;font-size:12px;line-height:1.6}
.srd-panel{display:flex;flex-direction:column;gap:11px;padding:14px;border:1px solid var(--border,#e5e7eb);border-radius:10px;background:var(--surface,#fff)}
.srd-panel-head{display:flex;justify-content:space-between;align-items:center;gap:10px}
.srd-panel-head h4{margin:0;font-size:14px}
.srd-field{display:flex;flex-direction:column;gap:5px;font-size:11px;color:var(--text-secondary,#525866)}
.srd-field textarea,.srd-field input,.srd-field select{width:100%;font-size:12px;padding:8px 10px;border:1px solid var(--border,#d1d5db);border-radius:7px;background:var(--surface,#fff);color:var(--text,#111827);font-family:inherit;box-sizing:border-box}
.srd-grid-2{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.srd-size-row{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.srd-audition-bar{display:flex;align-items:center;gap:8px;flex-wrap:wrap}
.srd-duration-facts{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding:10px;background:var(--page,#f8f9fc);border-radius:8px}
.srd-duration-facts div{display:flex;flex-direction:column;gap:3px}
.srd-duration-facts span{font-size:10px;color:var(--text-tertiary,#7a8190)}
.srd-duration-facts strong{font-size:13px;color:var(--text,#111827)}
.srd-submit-row{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-top:4px}
.srd-hint{font-size:11px;color:var(--text-tertiary,#7a8190);margin:0;line-height:1.55}
.btn.small{font-size:11px;padding:7px 11px}
@media(max-width:600px){.srd-media-grid,.srd-grid-2,.srd-duration-facts{grid-template-columns:1fr}.srd-tabs{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
