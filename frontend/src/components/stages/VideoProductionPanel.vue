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
const DEFAULTS = {
  motion_prompt: 'clearly visible natural body movement, gentle blinking, hair and clothes swaying, preserve the original character, outfit, background and composition, static camera',
  negative_prompt: 'camera movement, zoom, scene change, different character, changed outfit, changed background, distorted face, extra limbs, morphing, flicker, blurry, low quality, frozen frame',
  seed: '', size: '512x288', width: 512, height: 288, duration: 3, fps: 8, steps: 8,
};

/** 配音状态的展示文案与色调（后端 status 的原样翻译，不改判）。 */
const VOICE_LABEL = {
  ready: { tone: 'ok', text: '已定稿配音' },
  unmeasured: { tone: 'warn', text: '配音时长读取失败' },
  missing: { tone: 'warn', text: '尚未配音' },
  silent: { tone: 'info', text: '无台词 · 无需配音' },
};

const activeCount = computed(() => data.value?.shots.filter(s => s.active_job).length || 0);
const readyCount = computed(() => data.value?.shots.filter(s => s.selected_image).length || 0);
/** 已定稿配音的镜头数（配音先行的进度指标）。 */
const voicedCount = computed(() => data.value?.shots.filter(s => s.voice_status === 'ready').length || 0);
/** 有台词但还没有定稿配音的镜头：这些镜头生成视频会没人声。 */
const unvoicedCount = computed(
  () => data.value?.shots.filter(s => s.voice_status === 'missing').length || 0
);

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
  error.value = '';
  notice.value = '';
  load();
});
onMounted(() => {
  load();
  // 有排队/运行中的任务时轮询；完成后自动停（不再空转请求）
  timer = setInterval(() => { if (activeCount.value) load(true); }, 2000);
});
onBeforeUnmount(() => clearInterval(timer));
</script>

<template>
  <section class="video-production">
    <div class="video-heading">
      <div>
        <span>LTX-VIDEO · 2B</span>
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
      <span>默认 512×288 · 8 Steps · 时长取配音建议值</span>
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
            </div>
            <!-- 后端给的可操作提示原样展示（缺配音 / 未定稿 / 读不出时长） -->
            <p v-if="shot.voice_notice" class="vh-notice">{{ shot.voice_notice }}</p>
            <p v-else-if="shot.voice_status === 'ready'" class="vh-notice ok">
              时长由 ffprobe 实测；生成视频时默认使用这个建议时长，画面不会被台词顶穿。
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
          </div>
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
.video-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}.video-actions .btn{font-size:11px;padding:8px 12px}.btn.danger{background:#fff0ef;color:#a23b35;border:1px solid #f0d0cc}.btn.small{font-size:11px;padding:6px 10px}
.motion-editor{padding:12px;background:var(--page);border-radius:9px}.motion-editor>label{display:block;font-size:11px;color:var(--text-secondary);margin-bottom:10px}.motion-editor textarea{width:100%;margin-top:5px;font-size:12px;line-height:1.5}.video-params{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}.video-params label{font-size:10px;color:var(--text-secondary)}.video-params input,.video-params select{width:100%;margin-top:4px;min-height:34px;font-size:11px}.param-hint{display:block;margin-top:4px;font-size:10px;color:var(--text-tertiary)}.param-hint.ok{color:#236a47}.adopt-btn{margin-top:9px}.video-empty{padding:40px;text-align:center;color:var(--text-secondary)}
@media(max-width:700px){.video-heading{align-items:flex-start;flex-direction:column}.video-heading .btn{width:100%}.video-summary{flex-wrap:wrap;gap:8px 14px}.video-summary .active{margin-left:0}.video-shot{grid-template-columns:1fr}.shot-source{max-width:320px}.video-params{grid-template-columns:repeat(2,1fr)}.video-meta a{margin-left:0}.vh-lead{margin-left:0}}
</style>
