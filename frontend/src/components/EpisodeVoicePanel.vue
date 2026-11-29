<script setup>
/**
 * 整集配音工作台（P1 · Edge-TTS 的整集视图）。
 *
 * 数据来源全部是后端真实字段（``GET /episodes/{id}/voices``）。
 *
 * 展示纪律（AGENTS.md §2.2「前端不得伪造进度」）：
 *   - 配音合成没有精确百分比。后端只在 ``progress_message`` 里更新真实阶段，
 *     ``progress`` 始终为 0，因此这里**只显示阶段文本**，不渲染任何进度条；
 *   - 排队 / 运行 / 失败 / 完成 / 取消 五种状态都如实显示；
 *   - 轮询只在存在进行中任务时进行，避免无意义请求；
 *   - 声音清单若来自内置降级，会明确标注，不伪装成实时结果。
 *
 * T4 新增（逐镜配音时长同步）：
 *   - 每镜展示「实测配音时长 / 建议镜头时长 / 当前剧本时长 / 差值」，
 *     数字全部来自 ffprobe 实测，缺失时显示「—」而不是 0；
 *   - 整集同步是两步：先 ``apply=false`` 预览逐镜结果，确认后才写库；
 *   - 声音默认「按角色默认音色」逐镜解析（不再把整集强行套成同一个声音），
 *     只有作者显式切换成「统一指定声音」时才传固定音色。
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';

const props = defineProps({
  episodeId: { type: String, default: '' },
  episodes: { type: Array, default: () => [] },
});
const emit = defineEmits(['error', 'select-episode', 'refresh']);

const data = ref(null);
const config = ref(null);
const voiceList = ref(null);
const loading = ref(false);
const busyId = ref('');
const batchBusy = ref(false);
const error = ref('');
const notice = ref('');
const previewState = ref({ shotId: '', url: '', voice: '' });
const draft = ref({ voice: '', rate: '+0%', pitch: '+0Hz', volume: '+0%' });
/**
 * ``character``（默认）= 逐镜按角色默认音色解析；
 * ``fixed`` = 整集统一用一个声音（作者显式选择，覆盖角色音色）。
 */
const voiceMode = ref('character');
const openShotId = ref('');
const syncPreview = ref(null);
const syncBusy = ref(false);
let timer = null;
let previewAudio = null;

const STATUS_LABEL = {
  pending: '排队中',
  running: '合成中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

const episodeLabel = computed(() => {
  const meta = props.episodes.find((e) => e.id === props.episodeId);
  const number = meta?.episode_number;
  const title = data.value?.title || meta?.title || '';
  if (number != null && title) return `第 ${number} 集《${title}》 · `;
  if (number != null) return `第 ${number} 集 · `;
  return title ? `《${title}》 · ` : '';
});

const shots = computed(() => data.value?.shots ?? []);
const activeShots = computed(() => shots.value.filter((s) => s.active_job));
const doneShots = computed(() =>
  shots.value.filter((s) => s.selected_voice_id).length
);
const voiceShots = computed(() => shots.value.filter((s) => s.has_dialogue));
const allBusy = computed(() => batchBusy.value || activeShots.value.length > 0);
const needsSyncCount = computed(() => data.value?.needs_sync_count ?? 0);
const voicedCount = computed(() => data.value?.voiced_count ?? 0);

function selectedVersion(shot) {
  return shot.voices.find((v) => v.id === shot.selected_voice_id) || null;
}

/** 数字展示：未知一律「—」，绝不显示假 0 或假百分比。 */
function num(value, digits = 2) {
  if (value === null || value === undefined || value === '') return '—';
  const parsed = Number(value);
  if (Number.isNaN(parsed)) return '—';
  return String(Number(parsed.toFixed(digits)));
}

function releasePreview() {
  if (previewState.value.url) URL.revokeObjectURL(previewState.value.url);
  previewState.value = { shotId: '', url: '', voice: '' };
  if (previewAudio) {
    previewAudio.pause();
    previewAudio = null;
  }
}

/**
 * 组装请求体。``character`` 模式下声音传 ``null``：由后端逐镜按角色默认音色
 * 解析并冻结进快照，避免整集被强行套成同一个声音。
 */
function payload() {
  return {
    voice: voiceMode.value === 'fixed' ? draft.value.voice || null : null,
    rate: draft.value.rate || null,
    pitch: draft.value.pitch || null,
    volume: draft.value.volume || null,
  };
}

function previewPayload(shot) {
  return {
    ...payload(),
    voice:
      voiceMode.value === 'fixed'
        ? draft.value.voice || null
        : shot.recommended_voice || null,
  };
}

async function loadConfig() {
  try {
    config.value = await api.voiceConfig();
    if (!draft.value.voice && config.value.default_voice) {
      draft.value.voice = config.value.default_voice;
    }
    if (config.value.default_rate) draft.value.rate = config.value.default_rate;
    if (config.value.default_pitch) draft.value.pitch = config.value.default_pitch;
    if (config.value.default_volume) draft.value.volume = config.value.default_volume;
  } catch (e) {
    error.value = e.message;
  }
}

async function loadVoices() {
  try {
    voiceList.value = await api.voiceVoices('zh-');
    if (!draft.value.voice && voiceList.value.default_voice) {
      draft.value.voice = voiceList.value.default_voice;
    }
  } catch (e) {
    // 声音清单失败不阻塞版本查看，但必须如实告知
    error.value = e.message;
  }
}

async function load(silent = false) {
  if (!props.episodeId) {
    data.value = null;
    return;
  }
  if (!silent) loading.value = true;
  try {
    data.value = await api.episodeVoices(props.episodeId);
    if (!draft.value.voice && data.value.default_voice) {
      draft.value.voice = data.value.default_voice;
    }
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

async function preview(shot) {
  if (!shot.has_dialogue) return;
  busyId.value = `preview:${shot.shot_id}`;
  error.value = '';
  notice.value = '';
  releasePreview();
  try {
    const result = await api.previewVoice(shot.shot_id, previewPayload(shot));
    previewState.value = {
      shotId: shot.shot_id,
      url: result.url,
      voice: result.voice || draft.value.voice || '默认声音',
    };
    previewAudio = new Audio(result.url);
    try {
      await previewAudio.play();
    } catch {
      // 浏览器可能阻止自动播放：音频控件仍然可用，不算失败
    }
    notice.value = `镜头 ${shot.shot_index} 试听已生成（${previewState.value.voice}），不落库、不产生版本。`;
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

async function generate(shot, { regenerate = false } = {}) {
  if (!shot.has_dialogue) return;
  busyId.value = shot.shot_id;
  error.value = '';
  notice.value = '';
  try {
    const fn = regenerate ? api.regenerateVoice : api.generateVoice;
    await fn(shot.shot_id, previewPayload(shot));
    const voice = voiceMode.value === 'fixed' ? draft.value.voice : shot.recommended_voice;
    notice.value = regenerate
      ? `镜头 ${shot.shot_index} 已提交新版本配音（${voice || '默认声音'}），历史版本完整保留。`
      : `镜头 ${shot.shot_index} 已加入配音队列（${voice || '默认声音'}）。`;
    await load(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

async function selectVersion(shot, voice) {
  busyId.value = shot.shot_id;
  error.value = '';
  try {
    await api.selectVoice(voice.id);
    notice.value = `镜头 ${shot.shot_index} 已把版本 ${voice.version} 设为最终配音。`;
    await load(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

async function cancel(shot) {
  if (!shot.active_job) return;
  busyId.value = shot.shot_id;
  try {
    await api.cancelVoiceJob(shot.active_job.id);
    notice.value = `镜头 ${shot.shot_index} 已请求停止配音。`;
    await load(true);
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

/** 重试：``active_job`` 只含 pending/running，失败任务必须从 ``last_job`` 取。 */
async function retry(shot) {
  const job = shot.active_job || shot.last_job;
  if (!job) return;
  busyId.value = shot.shot_id;
  error.value = '';
  try {
    await api.retryVoiceJob(job.id);
    notice.value = `镜头 ${shot.shot_index} 已重新排队，冻结参数保持不变。`;
    await load(true);
  } catch (e) {
    error.value = e.message;
  } finally {
    busyId.value = '';
  }
}

async function generateAll() {
  if (!props.episodeId) return;
  batchBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    const result = await api.generateEpisodeVoices(props.episodeId, payload());
    notice.value =
      `整集配音：已排队 ${result.created.length} 个镜头` +
      (result.skipped.length
        ? `，跳过 ${result.skipped.length} 个（${result.skipped
            .map((s) => `镜头 ${s.shot_index}：${s.reason}`)
            .join('；')}）`
        : '。') +
      (voiceMode.value === 'character'
        ? ' 声音按各角色默认音色逐镜解析。'
        : ` 整集统一使用 ${draft.value.voice}。`);
    await load(true);
    emit('refresh');
  } catch (e) {
    error.value = e.message;
  } finally {
    batchBusy.value = false;
  }
}

function toggleShot(shot) {
  openShotId.value = openShotId.value === shot.shot_id ? '' : shot.shot_id;
}

// ------------------------------------------------ 整集配音时长同步

/** 第一步：只预览逐镜「将会改成多少」，不写库。 */
async function previewSync() {
  if (!props.episodeId) return;
  syncBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    syncPreview.value = await api.syncEpisodeVoiceDurations(props.episodeId, false);
  } catch (e) {
    syncPreview.value = null;
    error.value = e.message;
  } finally {
    syncBusy.value = false;
  }
}

/** 第二步：作者显式确认后才真正写回所有镜头时长。 */
async function applySync() {
  if (!props.episodeId) return;
  syncBusy.value = true;
  error.value = '';
  notice.value = '';
  try {
    const result = await api.syncEpisodeVoiceDurations(props.episodeId, true);
    syncPreview.value = result;
    await load(true);
    notice.value =
      `整集同步完成：已写入 ${result.applied_count} 个镜头，` +
      `跳过 ${result.skipped_count} 个（跳过原因见下方逐镜列表）。`;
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

/** 预览结果里按 shot_id 快速取「将会改成多少」。 */
const syncPreviewMap = computed(() => {
  const map = {};
  for (const item of syncPreview.value?.shots || []) map[item.shot_id] = item;
  return map;
});

/** 预览里「时长会变化」的镜头数，供确认按钮文案与禁用态使用。 */
const syncPreviewChangedCount = computed(
  () =>
    (syncPreview.value?.shots || []).filter(
      (item) => item.new_duration != null && item.new_duration !== item.previous_duration
    ).length
);

function rowSyncPreview(shot) {
  const item = syncPreviewMap.value[shot.shot_id];
  if (!item) return '';
  if (item.applied) return `已写入：${item.previous_duration} 秒 → ${item.new_duration} 秒`;
  return item.skipped_reason || '无需同步';
}

watch(
  () => props.episodeId,
  () => {
    releasePreview();
    data.value = null;
    syncPreview.value = null;
    notice.value = '';
    error.value = '';
    load();
  }
);

onMounted(async () => {
  await Promise.all([loadConfig(), loadVoices()]);
  await load();
  // 只在存在进行中任务时轮询：配音阶段没有数字进度，只需刷新真实阶段文本
  timer = setInterval(() => {
    if (activeShots.value.length) load(true);
  }, 2500);
});

onBeforeUnmount(() => {
  clearInterval(timer);
  releasePreview();
});

defineExpose({ load });
</script>

<template>
  <section class="episode-voice">
    <header class="ev-heading">
      <div>
        <span>EDGE-TTS · 整集配音</span>
        <h3>{{ episodeLabel }}配音进度</h3>
        <p>
          按剧本台词逐镜生成 MP3。参数在提交时冻结进任务快照，重新生成只追加版本，
          已选定的最终配音不会被覆盖。
        </p>
      </div>
      <div class="ev-heading-actions">
        <select
          :value="episodeId"
          aria-label="选择剧集"
          @change="emit('select-episode', $event.target.value)"
        >
          <option v-for="e in episodes" :key="e.id" :value="e.id">
            第 {{ e.episode_number }} 集 · {{ e.title }}
          </option>
        </select>
        <button class="btn secondary" :disabled="loading" @click="load()">刷新状态</button>
        <button
          class="btn primary"
          :disabled="allBusy || !voiceShots.length"
          @click="generateAll"
        >
          {{ batchBusy ? '正在排队…' : '整集配音' }}
        </button>
      </div>
    </header>

    <p v-if="voiceList?.degraded" class="ev-warn">
      {{ voiceList.notice }}（当前展示内置中文声音清单，非实时结果）
    </p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="ev-notice">{{ notice }}</p>

    <div class="ev-form">
      <label>
        声音策略
        <select v-model="voiceMode" :disabled="allBusy">
          <option value="character">按角色默认音色（逐镜解析）</option>
          <option value="fixed">整集统一指定声音</option>
        </select>
        <small class="ev-source">
          {{
            voiceMode === 'character'
              ? '每个镜头使用其说话人角色的档案音色，未设置则回退全局默认'
              : '本集全部台词镜头都会使用下面这个声音，覆盖角色音色'
          }}
        </small>
      </label>
      <label>
        声音
        <select v-model="draft.voice" :disabled="allBusy || voiceMode === 'character'">
          <option v-for="v in voiceList?.voices || []" :key="v.name" :value="v.name">
            {{ v.display_name }}（{{ v.name }}）
          </option>
          <option v-if="!(voiceList?.voices || []).length" :value="draft.voice">
            {{ draft.voice || '默认声音' }}
          </option>
        </select>
      </label>
      <label>语速<input v-model="draft.rate" placeholder="+0%" :disabled="allBusy" /></label>
      <label>音调<input v-model="draft.pitch" placeholder="+0Hz" :disabled="allBusy" /></label>
      <label>音量<input v-model="draft.volume" placeholder="+0%" :disabled="allBusy" /></label>
    </div>

    <div class="ev-summary">
      <span><strong>{{ doneShots }}</strong> / {{ shots.length }} 个镜头已有最终配音</span>
      <span>已选配音总时长 <strong>{{ num(data?.selected_total_duration) }}</strong> 秒</span>
      <span>
        已实测 {{ voicedCount }} 镜 ·
        <strong>{{ needsSyncCount }}</strong> 镜建议同步镜头时长
      </span>
      <span v-if="activeShots.length" class="ev-live">
        {{ activeShots.length }} 个配音任务进行中
      </span>
    </div>

    <!-- 整集时长同步：预览 → 确认写入，两步走，绝不静默改写剧本 -->
    <div class="ev-sync">
      <div class="ev-sync-head">
        <strong>配音时长 → 镜头时长</strong>
        <span class="ev-hint">
          配音实测总长（仅已配音镜头）{{ num(data?.suggested_total_duration) }} 秒 /
          当前剧本 {{ data?.shot_total_duration ?? '—' }} 秒 ·
          整集剧本总长 {{ data?.episode_total_duration ?? '—' }} 秒
        </span>
      </div>
      <div class="ev-sync-actions">
        <button
          class="btn secondary small"
          :disabled="syncBusy || needsSyncCount === 0"
          @click="previewSync"
        >
          {{ syncBusy ? '核对中…' : `预览整集时长同步（${needsSyncCount} 镜）` }}
        </button>
        <button v-if="syncPreview" class="btn ghost small" @click="dismissSyncPreview">
          关闭预览
        </button>
        <span class="ev-hint">
          时长由 ffprobe 实测；缺失时显示「—」，不按字数估算。
        </span>
      </div>
      <div v-if="syncPreview" class="ev-sync-preview">
        <p>
          <strong>{{ syncPreview.dry_run ? '预览结果（尚未写入）' : '已写入' }}</strong>
          · 将有 {{ syncPreviewChangedCount }} 个镜头时长变化，逐镜结果见下方每一行的提示。
        </p>
        <div class="ev-sync-preview-actions">
          <button
            v-if="syncPreview.dry_run"
            class="btn primary small"
            :disabled="syncBusy || syncPreviewChangedCount === 0"
            @click="applySync"
          >
            {{ syncBusy ? '写入中…' : '确认把配音时长写入镜头时长' }}
          </button>
        </div>
        <p class="ev-hint">
          写入只改镜头的「时长」这一个整数；已有图片/视频的镜头会被标记
          「下游需复核」，不会删除或覆盖任何已有产物。
        </p>
      </div>
    </div>

    <div v-if="loading && !data" class="ev-empty">正在读取整集配音状态…</div>
    <div v-else-if="data && !shots.length" class="ev-empty">
      本集还没有分镜，请先在「分镜制作」生成镜头。
    </div>

    <div v-else-if="data" class="ev-list">
      <article
        v-for="shot in shots"
        :key="shot.shot_id"
        class="ev-shot"
        :class="{ selected: !!shot.selected_voice_id }"
      >
        <div class="ev-shot-head">
          <span class="ev-index">{{ String(shot.shot_index).padStart(2, '0') }}</span>
          <div class="ev-shot-info">
            <strong>
              镜头 {{ shot.shot_index }}
              <em>{{ shot.duration || '?' }} 秒</em>
              <em v-if="shot.character_name" class="ev-char">
                角色：{{ shot.character_name }} · {{ shot.recommended_voice || '全局默认' }}
              </em>
            </strong>
            <p v-if="shot.has_dialogue">
              {{ shot.speaker ? `${shot.speaker}：` : '' }}{{ shot.default_text }}
            </p>
            <p v-else class="ev-muted">该镜头没有台词，无需配音</p>
            <small>
              {{ shot.voices.length }} 个版本
              <template v-if="selectedVersion(shot)">
                · 当前选定 v{{ selectedVersion(shot).version }}（{{
                  selectedVersion(shot).duration ? `${selectedVersion(shot).duration} 秒` : '时长未知'
                }}）
              </template>
              <template v-else>· 尚未选定最终配音</template>
            </small>
          </div>
          <span
            v-if="shot.active_job"
            class="ev-state"
            :class="shot.active_job.status"
          >
            {{ STATUS_LABEL[shot.active_job.status] || shot.active_job.status }}
          </span>
          <span v-else-if="shot.selected_voice_id" class="ev-state completed">已完成</span>
          <span v-else-if="shot.voice_duration" class="ev-state pending">未定稿</span>
          <span v-else class="ev-state idle">未生成</span>
        </div>

        <!-- 配音时长 ↔ 镜头时长（逐镜实测值） -->
        <div class="ev-timing" :class="{ needs: shot.needs_sync }">
          <span>
            配音 <strong>{{ num(shot.voice_duration) }}</strong> 秒
            <template v-if="shot.timing?.voice_fell_back">（未定稿，用最新版本）</template>
          </span>
          <span>
            建议镜头 <strong>{{ num(shot.suggested_shot_duration, 0) }}</strong> 秒
          </span>
          <span>
            当前剧本
            <strong>{{ num(shot.timing?.shot_duration ?? shot.duration, 0) }}</strong> 秒
          </span>
          <span v-if="shot.duration_delta != null" :class="shot.needs_sync ? 'ev-delta warn' : 'ev-delta ok'">
            {{ shot.duration_delta > 0 ? '+' : '' }}{{ num(shot.duration_delta) }} 秒
          </span>
          <span v-else class="ev-delta unknown">时长未知</span>
          <span
            v-if="(shot.downstream?.has_images || shot.downstream?.has_videos) && shot.needs_sync"
            class="ev-downstream"
          >
            已有图/视频，同步后需复核
          </span>
        </div>
        <p v-if="rowSyncPreview(shot)" class="ev-hint ev-sync-row">
          {{ rowSyncPreview(shot) }}
        </p>

        <!-- 配音没有精确百分比：只显示后端真实阶段文本，不画进度条 -->
        <div v-if="shot.active_job" class="ev-job">
          <span class="ev-stage">{{ shot.active_job.progress_message || '等待配音' }}</span>
          <span class="ev-hint">配音合成没有精确进度，这里显示真实阶段状态。</span>
          <div class="ev-job-actions">
            <button class="btn ghost small" :disabled="busyId === shot.shot_id" @click="cancel(shot)">停止配音</button>
          </div>
        </div>

        <!-- 失败 / 已取消：真实原因 + 重新排队（由 last_job 驱动） -->
        <div
          v-else-if="shot.last_job && ['failed', 'cancelled'].includes(shot.last_job.status)"
          class="ev-job"
          :class="shot.last_job.status"
        >
          <span class="ev-state" :class="shot.last_job.status">
            {{ STATUS_LABEL[shot.last_job.status] || shot.last_job.status }}
          </span>
          <span class="ev-stage">
            {{
              shot.last_job.status === 'cancelled'
                ? '该次配音已被停止，未产生新版本'
                : `失败原因：${shot.last_job.error_message || '后端未返回具体原因，请查看任务详情'}`
            }}
          </span>
          <div class="ev-job-actions">
            <button class="btn secondary small" :disabled="busyId === shot.shot_id" @click="retry(shot)">
              重新排队
            </button>
          </div>
        </div>

        <div class="ev-actions">
          <button
            class="btn secondary small"
            :disabled="!shot.has_dialogue || busyId === `preview:${shot.shot_id}` || allBusy"
            @click="preview(shot)"
          >
            {{ busyId === `preview:${shot.shot_id}` ? '试听合成中…' : '试听' }}
          </button>
          <button
            class="btn primary small"
            :disabled="!shot.has_dialogue || !!shot.active_job || busyId === shot.shot_id"
            @click="generate(shot, { regenerate: shot.voices.length > 0 })"
          >
            {{ shot.voices.length ? '重新生成（新增版本）' : '生成配音' }}
          </button>
          <button class="btn ghost small" @click="toggleShot(shot)">
            {{ openShotId === shot.shot_id ? '收起版本' : `查看 ${shot.voices.length} 个版本` }}
          </button>
        </div>

        <div v-if="previewState.shotId === shot.shot_id" class="ev-preview">
          <div>
            <strong>试听片段</strong>
            <span>{{ previewState.voice }} · 不落库、不产生版本</span>
          </div>
          <audio :src="previewState.url" controls></audio>
          <button class="btn ghost small" @click="releasePreview">关闭</button>
        </div>

        <div v-if="openShotId === shot.shot_id" class="ev-versions">
          <div v-if="!shot.voices.length" class="ev-muted">
            该镜头还没有配音版本。先试听确认声音，再生成正式版本。
          </div>
          <article
            v-for="voice in shot.voices"
            :key="voice.id"
            class="ev-version"
            :class="{ chosen: voice.id === shot.selected_voice_id }"
          >
            <div class="ev-version-info">
              <strong>v{{ voice.version }}</strong>
              <span v-if="voice.id === shot.selected_voice_id" class="ev-badge">当前选定</span>
              <span>{{ voice.voice }}</span>
              <span>{{ voice.rate }} / {{ voice.pitch }} / {{ voice.volume }}</span>
              <span>{{ voice.duration ? `${voice.duration} 秒` : '时长未知' }}</span>
            </div>
            <p class="ev-version-text">{{ voice.text }}</p>
            <audio :src="api.voiceFileUrl(voice.id)" controls preload="none"></audio>
            <button
              class="btn secondary small"
              :disabled="busyId === shot.shot_id || voice.id === shot.selected_voice_id"
              @click="selectVersion(shot, voice)"
            >
              {{ voice.id === shot.selected_voice_id ? '已选定' : '设为最终配音' }}
            </button>
          </article>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.episode-voice{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:20px;margin-top:14px}
.ev-heading{display:flex;justify-content:space-between;gap:18px;align-items:flex-start;flex-wrap:wrap}
.ev-heading>div>span{font-size:10px;letter-spacing:1.2px;color:var(--accent);font-weight:700}
.ev-heading h3{font-size:18px;margin:5px 0 6px}
.ev-heading p{font-size:12px;color:var(--text-secondary);margin:0;line-height:1.7;max-width:560px}
.ev-heading-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.ev-heading-actions select{min-width:210px;max-width:260px}
.ev-heading-actions .btn{white-space:nowrap}
.ev-warn{font-size:12px;color:#a15d16;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 12px;margin:12px 0 0}
.ev-notice{font-size:12px;color:#236a47;background:#edf8f2;border-radius:8px;padding:9px 12px;margin:12px 0 0}
.ev-form{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:10px;margin-top:14px;padding:14px;background:var(--page);border-radius:9px}
.ev-form label{display:block;font-size:11px;color:var(--text-secondary)}
.ev-form select,.ev-form input{width:100%;margin-top:5px;min-height:34px;font-size:12px}
.ev-source{display:block;margin-top:5px;font-size:10px;color:var(--text-tertiary);line-height:1.5}
.ev-summary{display:flex;gap:18px;align-items:center;flex-wrap:wrap;margin:14px 0 0;padding:10px 14px;background:var(--accent-soft);border-radius:8px;font-size:11px;color:var(--text-secondary)}
.ev-summary strong{color:var(--accent)}
.ev-live{margin-left:auto;color:var(--accent);font-weight:600}
.ev-sync{margin-top:12px;padding:12px 14px;border:1px solid var(--border);border-radius:9px;background:var(--page)}
.ev-sync-head{display:flex;align-items:center;gap:10px;flex-wrap:wrap;font-size:12px}
.ev-sync-head strong{font-size:13px}
.ev-sync-actions{display:flex;align-items:center;gap:8px;flex-wrap:wrap;margin-top:10px}
.ev-sync-preview{margin-top:10px;padding:11px 12px;background:var(--accent-soft);border-radius:8px;font-size:12px}
.ev-sync-preview p{margin:0;line-height:1.7}
.ev-sync-preview-actions{display:flex;gap:8px;margin-top:9px}
.ev-sync-preview .ev-hint{margin-top:8px}
.ev-list{display:flex;flex-direction:column;gap:10px;margin-top:14px}
.ev-shot{border:1px solid var(--border);border-radius:10px;padding:14px 16px;background:var(--surface)}
.ev-shot.selected{border-color:#c8d2f2;background:#fbfcff}
.ev-shot-head{display:grid;grid-template-columns:38px minmax(0,1fr) auto;gap:12px;align-items:start}
.ev-index{display:grid;place-items:center;width:32px;height:32px;border-radius:8px;background:var(--page);color:var(--text-secondary);font-size:12px;font-weight:700}
.ev-shot-info strong{font-size:13px;display:block}
.ev-shot-info strong em{font-style:normal;font-size:11px;color:var(--text-tertiary);margin-left:7px;font-weight:500}
.ev-shot-info strong em.ev-char{color:var(--accent)}
.ev-shot-info p{margin:6px 0 0;font-size:12px;color:var(--text);line-height:1.6;word-break:break-word}
.ev-shot-info small{display:block;margin-top:6px;font-size:11px;color:var(--text-secondary)}
.ev-muted{color:var(--text-tertiary);font-size:12px;margin:6px 0 0}
.ev-state{font-size:10px;padding:4px 9px;border-radius:99px;background:#eef0f4;color:var(--text-secondary);white-space:nowrap}
.ev-state.pending{background:#fff6e7;color:#a15d16}
.ev-state.running{background:#eef2ff;color:#3f4bb5}
.ev-state.failed{background:#fff0ef;color:#a23b35}
.ev-state.completed{background:#edf8f2;color:#236a47}
.ev-state.cancelled{background:#f3f4f6;color:#6b7280}
.ev-state.idle{background:#f3f4f6;color:#9096a1}
.ev-timing{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:11px;padding:8px 12px;background:var(--page);border:1px solid var(--border-light);border-radius:8px;font-size:11px;color:var(--text-secondary)}
.ev-timing.needs{border-color:#eed9ac;background:#fffdf6}
.ev-timing strong{font-size:12px;color:var(--text)}
.ev-delta{font-weight:700}
.ev-delta.warn{color:#a15d16}
.ev-delta.ok{color:#236a47}
.ev-delta.unknown{color:var(--text-tertiary);font-weight:500}
.ev-downstream{font-size:10px;background:#fff3dd;color:#8a5a12;padding:2px 8px;border-radius:99px}
.ev-sync-row{margin-top:6px}
.ev-job{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:11px;padding:10px 12px;background:var(--page);border-radius:8px}
.ev-job.failed{background:#fff8f7;border:1px solid #f0cdc9}
.ev-stage{font-size:12px;font-weight:600;color:var(--text)}
.ev-hint{font-size:11px;color:var(--text-tertiary)}
.ev-job-actions{margin-left:auto;display:flex;gap:7px}
.ev-actions{display:flex;gap:7px;margin-top:11px;flex-wrap:wrap}
.ev-preview{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:11px;padding:10px 12px;background:#f7f8fb;border-radius:8px}
.ev-preview>div{display:flex;flex-direction:column;gap:3px;font-size:11px}
.ev-preview>div strong{font-size:12px}
.ev-preview>div span{color:var(--text-secondary)}
.ev-preview audio{flex:1;min-width:220px;height:34px}
.ev-versions{margin-top:11px;display:flex;flex-direction:column;gap:8px}
.ev-version{border:1px solid var(--border-light);border-radius:9px;padding:11px 12px;background:#fcfcfe}
.ev-version.chosen{border-color:#bfe3cf;background:#f6fdf9}
.ev-version-info{display:flex;gap:9px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--text-secondary)}
.ev-version-info strong{font-size:12px;color:var(--text)}
.ev-badge{background:#dff2e7;color:#28815a;border-radius:99px;padding:2px 8px;font-size:10px;font-weight:600}
.ev-version-text{margin:7px 0;font-size:12px;line-height:1.6;color:var(--text);word-break:break-word}
.ev-version audio{width:100%;max-width:360px;height:32px}
.ev-version .btn{margin-top:7px}
.ev-empty{padding:50px 20px;text-align:center;color:var(--text-secondary);font-size:13px}
.btn.small{font-size:11px;padding:7px 11px}
@media(max-width:1000px){.ev-form{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
