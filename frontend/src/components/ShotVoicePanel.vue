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
 */
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../../services/api';

const props = defineProps({
  shotId: { type: String, default: '' },
  shotIndex: { type: Number, default: 0 },
  dialogue: { type: String, default: '' },
});
const emit = defineEmits(['error', 'refresh']);

const config = ref(null);
const voices = ref([]);
const voiceList = ref(null); // { source, degraded, notice, ... }
const draft = ref({ voice: '', rate: '+0%', pitch: '+0Hz', volume: '+0%', text: '' });
const shotData = ref(null);
const loading = ref(false);
const busy = ref(false);
const previewing = ref(false);
const error = ref('');
const notice = ref('');
const previewUrl = ref('');
const previewVoice = ref('');
let previewAudio = null;
let timer = null;

const STATUS_LABEL = {
  pending: '排队中',
  running: '合成中',
  completed: '已完成',
  failed: '失败',
  cancelled: '已取消',
};

const versions = computed(() => shotData.value?.voices ?? []);
const activeJob = computed(() => shotData.value?.active_job ?? null);
const selectedId = computed(() => shotData.value?.selected_voice_id ?? null);
const selectedVoice = computed(
  () => versions.value.find((v) => v.id === selectedId.value) || null
);
const hasDialogue = computed(() => Boolean((shotData.value?.default_text || '').trim()));
const totalDuration = computed(() =>
  versions.value.reduce((sum, v) => sum + (v.duration || 0), 0)
);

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

async function loadShot(silent = false) {
  if (!props.shotId) return;
  if (!silent) loading.value = true;
  try {
    shotData.value = await api.shotVoices(props.shotId);
    // 只在用户还没选过声音时套用默认值，避免轮询覆盖用户选择
    if (!draft.value.voice) {
      draft.value.voice = shotData.value.default_voice || '';
    }
    if (!silent) error.value = '';
  } catch (e) {
    if (!silent) error.value = e.message;
  } finally {
    loading.value = false;
  }
}

/** 组装请求体：文本留空表示「使用分镜台词」，不硬编码副本。 */
function payload() {
  const text = (draft.value.text || '').trim();
  return {
    voice: draft.value.voice || null,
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
    await loadShot(true);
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
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

async function retryJob() {
  if (!activeJob.value) return;
  busy.value = true;
  try {
    await api.retryVoiceJob(activeJob.value.id);
    notice.value = '已重新排队，冻结参数保持不变。';
    await loadShot(true);
  } catch (e) {
    error.value = e.message;
  } finally {
    busy.value = false;
  }
}

watch(
  () => props.shotId,
  () => {
    releasePreview();
    shotData.value = null;
    draft.value.text = '';
    notice.value = '';
    error.value = '';
    loadShot();
  }
);

onMounted(async () => {
  await Promise.all([loadConfig(), loadVoices()]);
  await loadShot();
  // 只有存在进行中任务时才轮询，避免无意义请求
  timer = setInterval(() => {
    if (activeJob.value) loadShot(true);
  }, 2500);
});

onBeforeUnmount(() => {
  clearInterval(timer);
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
        <button class="btn secondary" :disabled="busy || !hasDialogue" @click="generateEpisode">
          整集配音
        </button>
        <button class="btn primary" :disabled="busy || !hasDialogue || !!activeJob" @click="generate()">
          {{ versions.length ? '生成新版本' : '生成配音' }}
        </button>
      </div>
    </header>

    <p v-if="voiceList?.degraded" class="voice-warn">
      {{ voiceList.notice }}（当前展示的是内置中文声音清单，非实时结果）
    </p>
    <p v-if="!hasDialogue" class="voice-warn">
      该镜头还没有台词，请先在「分镜制作」里填写对白。
    </p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="voice-notice">{{ notice }}</p>

    <div class="voice-form">
      <label>
        声音
        <select v-model="draft.voice" :disabled="busy">
          <option v-for="v in voices" :key="v.name" :value="v.name">
            {{ v.display_name }}（{{ v.name }}）
          </option>
        </select>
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
      <button class="btn ghost" :disabled="loading" @click="loadShot()">刷新状态</button>
      <span class="voice-hint">
        声音来自 {{ voiceList?.provider || config?.provider || 'edge-tts' }} ·
        当前共 {{ versions.length }} 个版本 · 合计 {{ totalDuration.toFixed(1) }} 秒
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
        <button
          v-if="['failed', 'cancelled'].includes(activeJob.status)"
          class="btn secondary"
          :disabled="busy"
          @click="retryJob"
        >
          重新排队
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
          <span>{{ voice.duration ? `${voice.duration} 秒` : '时长未知' }}</span>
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
.voice-form{display:grid;grid-template-columns:2fr 1fr 1fr 1fr;gap:10px;margin-top:16px}
.voice-form label{font-size:11px;color:var(--text-secondary);display:block}
.voice-form select,.voice-form input{width:100%;margin-top:5px}
.voice-text{grid-column:1/-1}
.voice-text textarea{width:100%;margin-top:5px;font-size:12px;line-height:1.6}
.voice-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:14px}
.voice-hint{font-size:11px;color:var(--text-tertiary)}
.voice-warn{background:#fff7e8;border:1px solid #eed9ac;color:#8a5a12;padding:10px 12px;border-radius:8px;font-size:12px;margin:14px 0 0}
.voice-notice{background:#edf8f2;color:#236a47;padding:10px 12px;border-radius:8px;font-size:12px}
.voice-preview{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:12px;padding:12px;background:var(--page);border-radius:9px}
.voice-preview>div{display:flex;flex-direction:column;gap:3px;font-size:12px}
.voice-preview span{font-size:11px;color:var(--text-tertiary)}
.voice-preview audio{flex:1;min-width:220px;height:34px}
.voice-job{margin-top:14px;padding:13px;border:1px solid var(--border);border-radius:9px;background:var(--page)}
.voice-job-head{display:flex;align-items:center;gap:10px;font-size:13px}
.job-state{background:var(--accent-soft);color:var(--accent);padding:3px 9px;border-radius:99px;font-size:11px;font-weight:600}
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
@media(max-width:820px){.voice-heading{flex-direction:column}.voice-heading-actions{width:100%}.voice-heading-actions .btn{flex:1}.voice-form{grid-template-columns:1fr 1fr}.voice-version{grid-template-columns:1fr}.voice-version .btn{justify-self:start}}
</style>
