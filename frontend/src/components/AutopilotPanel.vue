<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
import SvgIcon from './SvgIcon.vue';
import {
  NOVEL_UPLOAD_ACCEPT,
  buildRunBadgeText,
  canStartWithPreflight,
  findEpisodeLabel,
  formatTimestamp,
  isPreflightForProfile,
  isRunActive,
  normalizeAutopilotRun,
  normalizePreflightReport,
  normalizeProfilesPayload,
  pickInitialProfile,
  selectActiveOrLatestRun,
  validateNovelInput,
} from './stages/autopilotState.js';

const props = defineProps({
  projectId: { type: String, required: true },
  project: { type: Object, default: null },
  episodes: { type: Array, default: () => [] },
});

const emit = defineEmits(['close', 'refresh', 'open-delivery', 'active-change']);

const STORAGE_PROFILE_KEY = 'manhua:autopilot-profile';
const runStorageKey = (pid) => `manhua:autopilot-run:${pid}`;

// Profiles & Preflight
const profilesLoading = ref(false);
const profilesError = ref('');
const profilesState = ref(normalizeProfilesPayload(null));
const selectedProfileId = ref('');

const checkLlmNetwork = ref(true);
const preflightLoading = ref(false);
const preflightError = ref('');
const preflightRaw = ref(null);
const preflightDetailsOpen = ref(false);
const copiedHintId = ref('');

// Novel input (never truncated)
const inputMode = ref('text'); // 'text' | 'upload'
const novelName = ref('');
const novelText = ref('');
const selectedFile = ref(null);
const fileInputRef = ref(null);
const loadingProjectNovel = ref(false);

// Autopilot runs & polling
const runsLoading = ref(false);
const runsRaw = ref([]);
const selectedRunId = ref('');
const submitting = ref(false);
const actionBusy = ref(''); // 'cancel' | 'resume' | 'next' | ''
const error = ref('');
const notice = ref('');
const nowMs = ref(Date.now());

// Next episode options
const nextEpisodeExpanded = ref(false);
const nextEpisodeTargetId = ref('');
const nextEpisodeNovelText = ref('');

let pollTimer = null;
let tickTimer = null;
let preflightSeq = 0;
let runsSeq = 0;
let wasActive = false;
const syncedEpisodeIds = new Set();

const selectedProfile = computed(
  () => profilesState.value.profiles.find((p) => p.name === selectedProfileId.value) || null
);

const preflightView = computed(() => {
  const normalized = normalizePreflightReport(preflightRaw.value);
  return isPreflightForProfile(normalized, selectedProfileId.value) ? normalized : null;
});
const preflightDecision = computed(() => canStartWithPreflight(preflightView.value));

const novelValidation = computed(() =>
  inputMode.value === 'upload'
    ? validateNovelInput('', selectedFile.value)
    : validateNovelInput(novelText.value, null)
);

const normalizedRuns = computed(() =>
  runsRaw.value
    .map((run) => normalizeAutopilotRun(run, { nowMs: nowMs.value }))
    .filter(Boolean)
);

const activeRunRaw = computed(() => {
  if (!runsRaw.value.length) return null;
  return selectActiveOrLatestRun(runsRaw.value, selectedRunId.value);
});

const activeRunView = computed(() =>
  activeRunRaw.value ? normalizeAutopilotRun(activeRunRaw.value, { nowMs: nowMs.value }) : null
);

const startDisabledReason = computed(() => {
  if (submitting.value) return '正在提交启动请求…';
  if (activeRunView.value?.isActive) return '当前项目已有进行中的全自动任务，请等待完成或先停止';
  if (preflightLoading.value) return '正在执行环境体检，请稍候…';
  if (preflightDecision.value.blocked) return preflightDecision.value.reason;
  if (!novelValidation.value.valid) return novelValidation.value.reason;
  return '';
});

const canSubmitStart = computed(() => !startDisabledReason.value);

const nextEpisodeBlockedReason = computed(() => {
  if (actionBusy.value) return '正在处理任务请求…';
  if (activeRunView.value?.isActive) return '当前已有进行中的任务';
  if (preflightLoading.value) return '正在执行环境体检，请稍候…';
  if (preflightDecision.value.blocked) return preflightDecision.value.reason;
  return '';
});

function persistSelectedRun(runId) {
  if (!props.projectId) return;
  try {
    if (runId) localStorage.setItem(runStorageKey(props.projectId), runId);
    else localStorage.removeItem(runStorageKey(props.projectId));
  } catch {}
}

function readStoredRunId(pid) {
  if (!pid) return '';
  try {
    return localStorage.getItem(runStorageKey(pid)) || '';
  } catch {
    return '';
  }
}

function emitActiveSummary() {
  const view = activeRunView.value;
  emit('active-change', {
    active: Boolean(view?.isActive),
    badgeText: view ? buildRunBadgeText(view) : '',
    run: view || null,
  });
}

function stopTimers() {
  if (pollTimer) {
    clearInterval(pollTimer);
    pollTimer = null;
  }
  if (tickTimer) {
    clearInterval(tickTimer);
    tickTimer = null;
  }
}

function syncTimers() {
  const active = Boolean(activeRunView.value?.isActive);
  if (active) {
    if (!pollTimer) {
      pollTimer = setInterval(() => {
        pollSelectedRun();
      }, 2500);
    }
    if (!tickTimer) {
      tickTimer = setInterval(() => {
        nowMs.value = Date.now();
      }, 1000);
    }
  } else {
    stopTimers();
  }
}

async function loadProfiles() {
  profilesLoading.value = true;
  profilesError.value = '';
  try {
    const data = await api.profiles();
    profilesState.value = normalizeProfilesPayload(data);
    let stored = '';
    try {
      stored = localStorage.getItem(STORAGE_PROFILE_KEY) || '';
    } catch {}
    selectedProfileId.value = pickInitialProfile(
      profilesState.value,
      selectedProfileId.value || stored
    );
    if (selectedProfileId.value) {
      await runPreflight(selectedProfileId.value);
    }
  } catch (e) {
    profilesError.value = e?.message || '读取算力/模型档位失败';
  } finally {
    profilesLoading.value = false;
  }
}

async function runPreflight(profileId = selectedProfileId.value) {
  const seq = ++preflightSeq;
  preflightLoading.value = true;
  preflightError.value = '';
  try {
    const report = await api.preflight(profileId || '', checkLlmNetwork.value);
    if (seq !== preflightSeq) return;
    preflightRaw.value = report;
    const view = normalizePreflightReport(report);
    if (view && (view.overallStatus === 'error' || view.overallStatus === 'warn')) {
      preflightDetailsOpen.value = true;
    }
  } catch (e) {
    if (seq !== preflightSeq) return;
    preflightRaw.value = null;
    preflightError.value = e?.message || '执行启动前环境体检失败';
  } finally {
    if (seq === preflightSeq) preflightLoading.value = false;
  }
}

function selectProfile(name) {
  if (!name || name === selectedProfileId.value) return;
  selectedProfileId.value = name;
  preflightRaw.value = null;
  preflightError.value = '';
  try {
    localStorage.setItem(STORAGE_PROFILE_KEY, name);
  } catch {}
  runPreflight(name);
}

async function copyFixHint(checkId, text) {
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    copiedHintId.value = checkId;
    setTimeout(() => {
      if (copiedHintId.value === checkId) copiedHintId.value = '';
    }, 1800);
  } catch {
    notice.value = `请手动复制修复建议：${text}`;
  }
}

function onFileChange(event) {
  const file = event?.target?.files?.[0] || null;
  selectedFile.value = file;
  error.value = '';
  if (file && !novelName.value.trim()) {
    const dot = file.name.lastIndexOf('.');
    novelName.value = dot > 0 ? file.name.slice(0, dot) : file.name;
  }
}

function clearFile() {
  selectedFile.value = null;
  if (fileInputRef.value) fileInputRef.value.value = '';
}

async function loadExistingProjectNovel() {
  loadingProjectNovel.value = true;
  error.value = '';
  notice.value = '';
  try {
    const stage1 = await api.stage(props.projectId, 1);
    let existing = stage1?.content?.original_text || '';
    if (!String(existing).trim()) {
      const stage3 = await api.stage(props.projectId, 3);
      existing = stage3?.content?.novel?.text || '';
    }
    if (!String(existing).trim()) {
      notice.value = '当前项目尚未保存小说原文，请直接粘贴或上传小说文档。';
      return;
    }
    inputMode.value = 'text';
    novelText.value = String(existing);
    if (!novelName.value.trim()) {
      novelName.value = props.project?.novel_name || props.project?.name || '';
    }
    notice.value = `已完整载入项目原文（共 ${novelText.value.length.toLocaleString('zh-CN')} 字，未截断）。`;
  } catch (e) {
    error.value = e?.message || '读取项目已有原文失败';
  } finally {
    loadingProjectNovel.value = false;
  }
}

function upsertRun(run) {
  if (!run?.id) return;
  const idx = runsRaw.value.findIndex((item) => item.id === run.id);
  if (idx >= 0) {
    const next = [...runsRaw.value];
    next[idx] = run;
    runsRaw.value = next;
  } else {
    runsRaw.value = [run, ...runsRaw.value];
  }
}

async function loadRuns(preferredId = '') {
  if (!props.projectId) return;
  const seq = ++runsSeq;
  runsLoading.value = true;
  try {
    const res = await api.listAutopilotRuns({ projectId: props.projectId, limit: 20 });
    if (seq !== runsSeq) return;
    const rows = Array.isArray(res?.runs) ? res.runs : [];
    runsRaw.value = rows;
    const targetId = preferredId || selectedRunId.value || readStoredRunId(props.projectId);
    const chosen = selectActiveOrLatestRun(rows, targetId);
    selectedRunId.value = chosen?.id || '';
    persistSelectedRun(selectedRunId.value);
    nowMs.value = Date.now();
    const currentlyActive = Boolean(chosen && isRunActive(chosen));
    if (wasActive && !currentlyActive) {
      emit('refresh');
    }
    wasActive = currentlyActive;
    syncTimers();
    emitActiveSummary();
  } catch (e) {
    if (seq !== runsSeq) return;
    error.value = e?.message || '恢复全自动制作进度失败';
  } finally {
    if (seq === runsSeq) runsLoading.value = false;
  }
}

async function pollSelectedRun() {
  const current = activeRunRaw.value;
  if (!current?.id) return;
  try {
    const fresh = await api.getAutopilotRun(current.id);
    upsertRun(fresh);
    nowMs.value = Date.now();
    const currentlyActive = isRunActive(fresh);
    if (
      fresh.episode_id &&
      !props.episodes.some((ep) => ep.id === fresh.episode_id) &&
      !syncedEpisodeIds.has(fresh.episode_id)
    ) {
      syncedEpisodeIds.add(fresh.episode_id);
      emit('refresh');
    }
    if (wasActive && !currentlyActive) {
      emit('refresh');
      if (fresh.status === 'completed') {
        notice.value = '整集全自动制作已完成，可直接前往成片验收或续跑下一集。';
      }
    }
    wasActive = currentlyActive;
    syncTimers();
    emitActiveSummary();
  } catch {
    // 偶发网络抖动不清空已有进度，等待下一轮轮询恢复
  }
}

function selectRun(runId) {
  selectedRunId.value = runId;
  persistSelectedRun(runId);
  nowMs.value = Date.now();
  wasActive = Boolean(activeRunRaw.value && isRunActive(activeRunRaw.value));
  syncTimers();
  emitActiveSummary();
}

async function startAutopilot() {
  if (!canSubmitStart.value) return;
  submitting.value = true;
  error.value = '';
  notice.value = '';
  try {
    const trimmedName = novelName.value.trim() || props.project?.novel_name || props.project?.name || '';
    let created;
    if (inputMode.value === 'upload' && selectedFile.value) {
      created = await api.uploadAutopilot(selectedFile.value, {
        project_id: props.projectId,
        project_name: props.project?.name || undefined,
        novel_name: trimmedName || undefined,
        profile_id: selectedProfileId.value || undefined,
      });
    } else {
      created = await api.startAutopilot({
        project_id: props.projectId,
        project_name: props.project?.name || undefined,
        novel_name: trimmedName || undefined,
        novel_text: novelText.value,
        profile_id: selectedProfileId.value || undefined,
      });
    }
    upsertRun(created);
    selectedRunId.value = created.id;
    persistSelectedRun(created.id);
    nowMs.value = Date.now();
    wasActive = isRunActive(created);
    syncTimers();
    emitActiveSummary();
    emit('refresh');
    notice.value = '已启动第 1 集全自动制作。离开或刷新页面均可从后端无损恢复进度。';
  } catch (e) {
    error.value = e?.message || '启动全自动制作失败';
  } finally {
    submitting.value = false;
  }
}

async function cancelRun() {
  const run = activeRunView.value;
  if (!run?.canCancel) return;
  if (!window.confirm('确认停止当前全自动制作？已完成的步骤和产物都会保留，后续可随时断点续跑。')) {
    return;
  }
  actionBusy.value = 'cancel';
  error.value = '';
  notice.value = '';
  try {
    const updated = await api.cancelAutopilotRun(run.id);
    upsertRun(updated);
    nowMs.value = Date.now();
    wasActive = isRunActive(updated);
    syncTimers();
    emitActiveSummary();
    emit('refresh');
    notice.value = '已停止当前运行。已完成步骤已安全保存，需要时点击「断点续跑」即可继续。';
  } catch (e) {
    error.value = e?.message || '停止运行失败';
  } finally {
    actionBusy.value = '';
  }
}

async function resumeRun() {
  const run = activeRunView.value;
  if (!run?.canResume) return;
  actionBusy.value = 'resume';
  error.value = '';
  notice.value = '';
  try {
    const updated = await api.resumeAutopilotRun(run.id);
    upsertRun(updated);
    nowMs.value = Date.now();
    wasActive = isRunActive(updated);
    syncTimers();
    emitActiveSummary();
    emit('refresh');
    notice.value = '已从断点恢复全自动制作（已完成步骤自动跳过）。';
  } catch (e) {
    error.value = e?.message || '断点续跑失败';
  } finally {
    actionBusy.value = '';
  }
}

function openDelivery() {
  const run = activeRunView.value;
  if (!run?.canOpenDelivery) return;
  emit('open-delivery', {
    episodeId: run.episodeId,
    exportId: run.exportId,
  });
}

async function startNextEpisode() {
  if (nextEpisodeBlockedReason.value) {
    error.value = nextEpisodeBlockedReason.value;
    return;
  }
  actionBusy.value = 'next';
  error.value = '';
  notice.value = '';
  try {
    const payload = {
      profile_id: selectedProfileId.value || undefined,
    };
    if (nextEpisodeTargetId.value) {
      payload.episode_id = nextEpisodeTargetId.value;
    }
    if (nextEpisodeNovelText.value.trim()) {
      payload.novel_text = nextEpisodeNovelText.value;
    }
    const created = await api.startNextEpisodeAutopilot(props.projectId, payload);
    upsertRun(created);
    selectedRunId.value = created.id;
    persistSelectedRun(created.id);
    nextEpisodeTargetId.value = '';
    nextEpisodeNovelText.value = '';
    nextEpisodeExpanded.value = false;
    nowMs.value = Date.now();
    wasActive = isRunActive(created);
    syncTimers();
    emitActiveSummary();
    emit('refresh');
    notice.value = '已启动下一集全自动制作，已自动复用项目级故事设定与剧集规划。';
  } catch (e) {
    error.value = e?.message || '启动下一集失败';
    if (String(error.value).includes('补充') || String(error.value).includes('正文')) {
      nextEpisodeExpanded.value = true;
    }
  } finally {
    actionBusy.value = '';
  }
}

watch(
  () => props.project?.novel_name,
  (val) => {
    if (val && !novelName.value.trim()) novelName.value = val;
  },
  { immediate: true }
);

watch(
  () => props.projectId,
  (pid) => {
    stopTimers();
    runsRaw.value = [];
    selectedRunId.value = '';
    wasActive = false;
    syncedEpisodeIds.clear();
    if (pid) loadRuns();
  }
);

onMounted(() => {
  loadProfiles();
  loadRuns();
});

onBeforeUnmount(() => {
  stopTimers();
});
</script>

<template>
  <section class="autopilot-panel" aria-label="小说直出一键制作面板">
    <header class="ap-header">
      <div>
        <p class="ap-overline">NOVEL-TO-VIDEO AUTOPILOT</p>
        <h3>小说直出一键制作</h3>
        <p class="ap-desc">
          粘贴或上传完整小说正文（绝不截断），按所选算力档位自动串联 10 步出片流程。全程可随时停止、失败可断点续跑，并可随时进入各阶段人工把关。
        </p>
      </div>
      <div class="ap-header-actions">
        <button class="btn secondary small" :disabled="runsLoading" @click="loadRuns(selectedRunId)">
          <SvgIcon name="refresh" :size="14" />
          {{ runsLoading ? '同步中…' : '同步进度' }}
        </button>
        <button class="icon-btn" title="收起小说直出面板" @click="emit('close')">×</button>
      </div>
    </header>

    <div v-if="error" class="ap-alert error">
      <span>{{ error }}</span>
      <button type="button" @click="error = ''">×</button>
    </div>
    <div v-if="notice" class="ap-alert ok">
      <SvgIcon name="check" :size="16" />
      <span>{{ notice }}</span>
      <button type="button" @click="notice = ''">×</button>
    </div>

    <!-- 1. Profile 选择 + Preflight 三色体检 -->
    <div class="ap-section">
      <div class="ap-section-head">
        <div>
          <h4>1. 算力 / 模型档位与启动前体检</h4>
          <p>切换档位不会丢失已输入的小说正文；红灯缺失项会阻止启动并给出修复建议。</p>
        </div>
        <div class="ap-preflight-controls">
          <label class="ap-checkbox">
            <input v-model="checkLlmNetwork" type="checkbox" @change="runPreflight()" />
            <span>探测大模型连通性</span>
          </label>
          <button
            class="btn secondary small"
            :disabled="preflightLoading || !selectedProfileId"
            @click="runPreflight()"
          >
            <SvgIcon name="refresh" :size="14" />
            {{ preflightLoading ? '体检中…' : '重新体检' }}
          </button>
        </div>
      </div>

      <p v-if="profilesError" class="ap-inline-error">{{ profilesError }}</p>
      <p v-if="!profilesLoading && !profilesState.configurationValid" class="ap-inline-warn">
        后端当前配置的档位「{{ profilesState.configuredProfile || '空' }}」不在已登记目录中，请在下方明确选择可用档位。
      </p>

      <div v-if="profilesLoading && !profilesState.profiles.length" class="ap-muted-box">
        正在读取后端算力档位配置…
      </div>
      <div v-else class="ap-profile-grid">
        <button
          v-for="p in profilesState.profiles"
          :key="p.name"
          type="button"
          class="ap-profile-card"
          :class="{ selected: selectedProfileId === p.name }"
          @click="selectProfile(p.name)"
        >
          <div class="ap-profile-top">
            <span class="ap-tier-badge" :class="p.tier || 'custom'">{{ p.tierLabel }}</span>
            <code>{{ p.name }}</code>
            <span v-if="p.isDefault" class="ap-default-tag">默认档</span>
          </div>
          <strong>{{ p.label }}</strong>
          <p v-if="p.description" class="ap-profile-desc">{{ p.description }}</p>
          <dl class="ap-profile-specs">
            <div><dt>文本大模型</dt><dd>{{ p.llmProviderLabel }} · {{ p.llmModel || '—' }}</dd></div>
            <div><dt>图像模型</dt><dd>{{ p.imageModel || '—' }}</dd></div>
            <div>
              <dt>视频模型</dt>
              <dd>{{ p.videoModelId || '—' }}（{{ p.videoSizeText }} · {{ p.videoSteps }}步 / {{ p.videoFps }}fps）</dd>
            </div>
            <div><dt>成片规格</dt><dd>{{ p.deliveryText }}</dd></div>
          </dl>
        </button>
      </div>

      <!-- 体检灯汇总条 -->
      <div v-if="preflightError" class="ap-preflight-bar error">
        <span class="ap-light red" aria-hidden="true"></span>
        <div class="ap-preflight-summary">
          <strong>环境体检请求失败</strong>
          <span>{{ preflightError }}</span>
        </div>
      </div>
      <div
        v-else-if="preflightView"
        class="ap-preflight-bar"
        :class="preflightView.statusMeta.tone"
      >
        <span class="ap-light" :class="preflightView.statusMeta.light" aria-hidden="true"></span>
        <div class="ap-preflight-summary">
          <strong>{{ preflightView.statusMeta.label }}</strong>
          <span>
            通过 {{ preflightView.counts.ok }} · 警告 {{ preflightView.counts.warn }} · 阻断 {{ preflightView.counts.error }}
            <template v-if="preflightView.checkedAt">
              · 检测于 {{ formatTimestamp(preflightView.checkedAt) }}
            </template>
          </span>
        </div>
        <button
          type="button"
          class="btn secondary small"
          @click="preflightDetailsOpen = !preflightDetailsOpen"
        >
          {{ preflightDetailsOpen ? '收起体检明细' : `查看 ${preflightView.checks.length} 项明细` }}
        </button>
      </div>
      <div v-else-if="preflightLoading" class="ap-muted-box">
        正在体检当前档位（{{ selectedProfile?.name || selectedProfileId }}）的存储、FFmpeg、大模型与 ComfyUI 依赖…
      </div>

      <p
        v-if="preflightDecision.blocked"
        class="ap-inline-error"
      >
        {{ preflightDecision.reason }}
      </p>
      <p
        v-else-if="preflightDecision.warning"
        class="ap-inline-warn"
      >
        {{ preflightDecision.reason }}
      </p>

      <!-- 体检明细清单 -->
      <ul v-if="preflightView && preflightDetailsOpen" class="ap-check-list">
        <li
          v-for="item in preflightView.checks"
          :key="item.id"
          class="ap-check-item"
          :class="item.statusMeta.tone"
        >
          <div class="ap-check-row">
            <span class="ap-light small" :class="item.statusMeta.light" aria-hidden="true"></span>
            <strong>{{ item.label }}</strong>
            <span class="ap-check-tag" :class="item.statusMeta.tone">{{ item.statusMeta.shortLabel }}</span>
            <span class="ap-check-summary">{{ item.summary }}</span>
          </div>
          <p v-if="item.detail" class="ap-check-detail">{{ item.detail }}</p>
          <div v-if="item.missingItems.length" class="ap-missing-list">
            <span class="ap-missing-title">缺失项：</span>
            <code v-for="(m, idx) in item.missingItems" :key="idx">{{ m }}</code>
          </div>
          <div v-if="item.fixHint" class="ap-fix-hint">
            <span>修复建议：{{ item.fixHint }}</span>
            <button
              type="button"
              class="ghost small-copy"
              @click="copyFixHint(item.id, item.fixHint)"
            >
              {{ copiedHintId === item.id ? '已复制' : '复制' }}
            </button>
          </div>
        </li>
      </ul>
    </div>

    <!-- 2. 小说输入与一键启动 -->
    <div class="ap-section">
      <div class="ap-section-head">
        <div>
          <h4>2. 输入完整小说正文或上传文档</h4>
          <p>全文完整落库到故事设定与章节档案，绝不做字数截断或静默删改。</p>
        </div>
        <div class="ap-mode-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            :aria-selected="inputMode === 'text'"
            :class="{ active: inputMode === 'text' }"
            @click="inputMode = 'text'"
          >
            粘贴小说正文
          </button>
          <button
            type="button"
            role="tab"
            :aria-selected="inputMode === 'upload'"
            :class="{ active: inputMode === 'upload' }"
            @click="inputMode = 'upload'"
          >
            上传小说文档
          </button>
        </div>
      </div>

      <div class="ap-input-meta">
        <label class="ap-field">
          <span>小说标题（选填）</span>
          <input
            v-model="novelName"
            type="text"
            placeholder="留空则沿用当前项目名或上传文件名"
          />
        </label>
        <button
          v-if="inputMode === 'text'"
          type="button"
          class="btn secondary small"
          :disabled="loadingProjectNovel"
          @click="loadExistingProjectNovel"
        >
          <SvgIcon name="book" :size="14" />
          {{ loadingProjectNovel ? '载入中…' : '载入本项目已有原文' }}
        </button>
      </div>

      <div v-if="inputMode === 'text'" class="ap-text-input">
        <textarea
          v-model="novelText"
          rows="7"
          placeholder="在此粘贴完整小说正文（支持多章与长篇全文，不限制长度、绝不截断）…"
        />
        <div class="ap-input-foot">
          <span>
            当前字数：<strong>{{ novelText.length.toLocaleString('zh-CN') }}</strong> 字（全文原样保留）
          </span>
          <button v-if="novelText" type="button" class="text-btn" @click="novelText = ''">清空正文</button>
        </div>
      </div>

      <div v-else class="ap-upload-box">
        <input
          ref="fileInputRef"
          type="file"
          :accept="NOVEL_UPLOAD_ACCEPT"
          class="ap-file-input"
          @change="onFileChange"
        />
        <div v-if="selectedFile" class="ap-file-selected">
          <div>
            <strong>{{ selectedFile.name }}</strong>
            <small>{{ (selectedFile.size / 1024).toFixed(1) }} KB</small>
          </div>
          <button type="button" class="btn secondary small" @click="clearFile">更换文件</button>
        </div>
        <p v-else class="ap-upload-tip">
          支持上传 TXT、Markdown（.md）、DOCX、EPUB、PDF 文档，后端完整解析并保存原文。
        </p>
        <p v-if="selectedFile && !novelValidation.valid" class="ap-inline-error">
          {{ novelValidation.reason }}
        </p>
      </div>

      <div class="ap-launch-bar">
        <button
          type="button"
          class="btn primary"
          :disabled="!canSubmitStart"
          @click="startAutopilot"
        >
          <SvgIcon name="spark" :size="16" />
          {{ submitting ? '正在启动全自动制作…' : '一键生成第 1 集（全自动制作）' }}
        </button>
        <span v-if="startDisabledReason" class="ap-launch-hint">{{ startDisabledReason }}</span>
        <span v-else class="ap-launch-hint ok">
          将以「{{ selectedProfile?.name || selectedProfileId || '默认档' }}」启动 10 步全自动编排
        </span>
      </div>
    </div>

    <!-- 3. 实时进度、逐阶段明细与断点控制 -->
    <div class="ap-section">
      <div class="ap-section-head">
        <div>
          <h4>3. 运行进度与 10 步流水线明细</h4>
          <p>所有状态、耗时、镜头计数与产物摘要均来自后端实时轮询，刷新或重进页面自动恢复。</p>
        </div>
        <select
          v-if="normalizedRuns.length > 1"
          class="ap-run-select"
          :value="activeRunView?.id || ''"
          aria-label="切换历史全自动运行记录"
          @change="selectRun($event.target.value)"
        >
          <option v-for="r in normalizedRuns" :key="r.id" :value="r.id">
            {{ findEpisodeLabel(r.episodeId, episodes, '待定剧集') }} · {{ r.statusMeta.label }} · {{ r.completedSteps }}/{{ r.totalSteps }} 步（{{ formatTimestamp(r.createdAt) }}）
          </option>
        </select>
      </div>

      <div v-if="!activeRunView" class="ap-empty-run">
        <SvgIcon name="spark" :size="20" />
        <p>本项目暂无全自动制作记录。输入小说正文或上传文档后，点击上方「一键生成第 1 集」即可开始。</p>
      </div>

      <template v-else>
        <!-- 运行总览卡 -->
        <div class="ap-run-summary" :class="activeRunView.statusMeta.tone">
          <div class="ap-run-title">
            <span class="ap-status-pill" :class="activeRunView.statusMeta.tone">
              <i v-if="activeRunView.isActive" class="ap-pulse-dot" aria-hidden="true"></i>
              {{ activeRunView.statusMeta.label }}
            </span>
            <strong>{{ findEpisodeLabel(activeRunView.episodeId, episodes, '待分配剧集') }}</strong>
            <span class="ap-run-profile">锁定档位：{{ activeRunView.profileLabel || activeRunView.profileId || '—' }}</span>
          </div>

          <div class="ap-run-metrics">
            <div>
              <span>步骤进度</span>
              <strong>{{ activeRunView.stepProgressText }}</strong>
            </div>
            <div>
              <span>当前阶段</span>
              <strong>{{ activeRunView.currentStepLabel || activeRunView.failedStepLabel || '—' }}</strong>
            </div>
            <div>
              <span>当前镜头</span>
              <strong>{{ activeRunView.shotProgressText || '非逐镜阶段' }}</strong>
            </div>
            <div>
              <span>已耗时</span>
              <strong>{{ activeRunView.elapsedText }}</strong>
            </div>
          </div>

          <p v-if="activeRunView.errorMessage" class="ap-run-error">
            {{ activeRunView.errorMessage }}
          </p>

          <div class="ap-run-actions">
            <button
              v-if="activeRunView.canCancel"
              type="button"
              class="btn danger small"
              :disabled="Boolean(actionBusy)"
              @click="cancelRun"
            >
              {{ actionBusy === 'cancel' ? '正在停止…' : '停止制作' }}
            </button>

            <button
              v-if="activeRunView.canResume"
              type="button"
              class="btn primary small"
              :disabled="Boolean(actionBusy)"
              @click="resumeRun"
            >
              <SvgIcon name="refresh" :size="14" />
              {{ actionBusy === 'resume' ? '正在恢复…' : '从断点续跑' }}
            </button>

            <button
              v-if="activeRunView.canOpenDelivery"
              type="button"
              class="btn primary small"
              @click="openDelivery"
            >
              <SvgIcon name="check" :size="15" />
              前往成片验收
            </button>

            <a
              v-if="activeRunView.exportId"
              class="btn secondary small"
              :href="api.exportFileUrl(activeRunView.exportId)"
              target="_blank"
              rel="noopener"
            >
              <SvgIcon name="download" :size="14" />
              下载成片 MP4
            </a>

            <button
              v-if="activeRunView.canStartNextEpisode"
              type="button"
              class="btn secondary small"
              :disabled="Boolean(nextEpisodeBlockedReason)"
              :title="nextEpisodeBlockedReason || '复用故事设定与规划，一键续跑第 2~N 集'"
              @click="startNextEpisode"
            >
              <SvgIcon name="arrow" :size="14" />
              {{ actionBusy === 'next' ? '正在启动下一集…' : '一键续跑下一集' }}
            </button>

            <button
              v-if="activeRunView.canStartNextEpisode"
              type="button"
              class="text-btn"
              @click="nextEpisodeExpanded = !nextEpisodeExpanded"
            >
              {{ nextEpisodeExpanded ? '收起下一集选项' : '指定剧集 / 追加新章正文' }}
            </button>
          </div>

          <!-- 第 2~N 集可选高级配置 -->
          <div v-if="activeRunView.canStartNextEpisode && nextEpisodeExpanded" class="ap-next-episode-box">
            <div class="ap-next-row">
              <label class="ap-field">
                <span>指定目标剧集（选填，留空自动挑选下一未导出剧集）</span>
                <select v-model="nextEpisodeTargetId">
                  <option value="">自动选择下一未导出剧集</option>
                  <option v-for="ep in episodes" :key="ep.id" :value="ep.id">
                    第 {{ ep.episode_number }} 集 · {{ ep.title || '未命名' }}
                  </option>
                </select>
              </label>
            </div>
            <label class="ap-field">
              <span>追加下一集小说正文（选填：已规划剧集全部导出时可直接粘贴新章节全文，绝不截断）</span>
              <textarea
                v-model="nextEpisodeNovelText"
                rows="4"
                placeholder="若已规划剧集都已导出，可在此粘贴下一集完整小说正文…"
              />
            </label>
            <div class="ap-next-actions">
              <button
                type="button"
                class="btn primary small"
                :disabled="Boolean(nextEpisodeBlockedReason)"
                @click="startNextEpisode"
              >
                {{ actionBusy === 'next' ? '正在启动…' : '确认启动下一集全自动制作' }}
              </button>
              <span v-if="nextEpisodeBlockedReason" class="ap-launch-hint">{{ nextEpisodeBlockedReason }}</span>
            </div>
          </div>
        </div>

        <!-- 10 步流水线列表 -->
        <ol class="ap-step-list">
          <li
            v-for="step in activeRunView.steps"
            :key="step.key"
            class="ap-step-row"
            :class="[step.statusMeta.tone, { current: step.isCurrent }]"
          >
            <span class="ap-step-index">
              <SvgIcon v-if="step.status === 'completed'" name="check" :size="13" />
              <template v-else>{{ String(step.index).padStart(2, '0') }}</template>
            </span>
            <div class="ap-step-main">
              <div class="ap-step-head">
                <strong>{{ step.label }}</strong>
                <span class="ap-step-status" :class="step.statusMeta.tone">
                  <i v-if="step.status === 'running'" class="ap-pulse-dot" aria-hidden="true"></i>
                  {{ step.statusMeta.label }}
                </span>
                <span v-if="step.shotProgressText" class="ap-shot-chip">{{ step.shotProgressText }}</span>
                <span class="ap-step-duration">耗时 {{ step.durationText }}</span>
              </div>
              <p v-if="step.summary" class="ap-step-summary">{{ step.summary }}</p>
              <div v-if="step.artifactBadges.length" class="ap-artifact-badges">
                <span v-for="(badge, idx) in step.artifactBadges" :key="idx" class="ap-artifact-chip">
                  <em>{{ badge.label }}</em>
                  <b>{{ badge.value }}</b>
                </span>
              </div>
              <p v-if="step.error" class="ap-step-error">{{ step.error }}</p>
            </div>
          </li>
        </ol>
      </template>
    </div>
  </section>
</template>

<style scoped>
.autopilot-panel {
  background: var(--surface);
  border: 1px solid #d5daf3;
  border-radius: 14px;
  padding: 20px 22px;
  margin-bottom: 18px;
  box-shadow: 0 8px 26px rgba(61, 72, 130, 0.06);
}
.ap-header {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 16px;
  padding-bottom: 16px;
  border-bottom: 1px solid var(--border-light);
}
.ap-overline {
  margin: 0 0 4px;
  font-size: 10px;
  letter-spacing: 1.4px;
  font-weight: 700;
  color: var(--accent);
}
.ap-header h3 {
  margin: 0 0 6px;
  font-size: 18px;
}
.ap-desc {
  margin: 0;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.65;
  max-width: 780px;
}
.ap-header-actions {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.ap-alert {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-top: 14px;
  padding: 10px 13px;
  border-radius: 9px;
  font-size: 12px;
  line-height: 1.6;
}
.ap-alert button {
  margin-left: auto;
  background: transparent;
  color: inherit;
  padding: 0 4px;
}
.ap-alert.error {
  background: #fff0ef;
  color: #a23b35;
  border: 1px solid #f0d0cc;
}
.ap-alert.ok {
  background: #edf8f2;
  color: #236a47;
  border: 1px solid #cde6d9;
}

.ap-section {
  margin-top: 18px;
  padding-top: 16px;
  border-top: 1px solid var(--border-light);
}
.ap-section:first-of-type {
  border-top: 0;
  padding-top: 0;
}
.ap-section-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
  margin-bottom: 12px;
  flex-wrap: wrap;
}
.ap-section-head h4 {
  margin: 0 0 4px;
  font-size: 14px;
}
.ap-section-head p {
  margin: 0;
  font-size: 11.5px;
  color: var(--text-secondary);
}

.ap-preflight-controls {
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.ap-checkbox {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 11.5px;
  color: var(--text-secondary);
  cursor: pointer;
}
.ap-checkbox input {
  padding: 0;
  width: 14px;
  height: 14px;
}

.ap-profile-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 12px;
}
.ap-profile-card {
  text-align: left;
  background: #fbfbfd;
  color: var(--text);
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 14px 15px;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.ap-profile-card:hover {
  border-color: #b7bee9;
  background: #f8f9ff;
}
.ap-profile-card.selected {
  border-color: var(--accent);
  background: #f5f6ff;
  box-shadow: 0 0 0 2px rgba(98, 106, 197, 0.14);
}
.ap-profile-top {
  display: flex;
  align-items: center;
  gap: 7px;
  flex-wrap: wrap;
}
.ap-profile-top code {
  font-size: 11px;
  color: var(--text-secondary);
  background: #eef0f5;
  padding: 2px 6px;
  border-radius: 5px;
}
.ap-tier-badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 99px;
  background: #edf0f5;
  color: #525d70;
}
.ap-tier-badge.local {
  background: #e9f6ee;
  color: #23744e;
}
.ap-tier-badge.cloud {
  background: var(--accent-soft);
  color: var(--accent);
}
.ap-default-tag {
  margin-left: auto;
  font-size: 10px;
  color: var(--accent);
  background: white;
  border: 1px solid #d5daf3;
  border-radius: 99px;
  padding: 1px 7px;
}
.ap-profile-card strong {
  font-size: 13px;
  line-height: 1.45;
}
.ap-profile-desc {
  margin: 0;
  font-size: 11px;
  color: var(--text-secondary);
  line-height: 1.6;
}
.ap-profile-specs {
  margin: 4px 0 0;
  padding-top: 8px;
  border-top: 1px dashed var(--border);
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.ap-profile-specs > div {
  display: flex;
  justify-content: space-between;
  gap: 10px;
  font-size: 11px;
}
.ap-profile-specs dt {
  color: var(--text-tertiary);
  flex-shrink: 0;
}
.ap-profile-specs dd {
  margin: 0;
  color: var(--text-secondary);
  text-align: right;
  overflow-wrap: anywhere;
}

.ap-preflight-bar {
  margin-top: 12px;
  display: flex;
  align-items: center;
  gap: 11px;
  padding: 11px 14px;
  border-radius: 10px;
  border: 1px solid var(--border);
  background: #f9fafc;
}
.ap-preflight-bar.ok {
  background: #f1faf5;
  border-color: #c8e7d6;
}
.ap-preflight-bar.warn {
  background: #fff9ee;
  border-color: #ecd9b5;
}
.ap-preflight-bar.error {
  background: #fff2f1;
  border-color: #f0cbc8;
}
.ap-preflight-summary {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 2px;
}
.ap-preflight-summary strong {
  font-size: 12.5px;
}
.ap-preflight-summary span {
  font-size: 11px;
  color: var(--text-secondary);
}

.ap-light {
  width: 11px;
  height: 11px;
  border-radius: 50%;
  flex-shrink: 0;
  background: #9aa3af;
}
.ap-light.small {
  width: 8px;
  height: 8px;
}
.ap-light.green {
  background: #2fa36b;
  box-shadow: 0 0 0 3px rgba(47, 163, 107, 0.18);
}
.ap-light.yellow {
  background: #d89422;
  box-shadow: 0 0 0 3px rgba(216, 148, 34, 0.2);
}
.ap-light.red {
  background: #d44d46;
  box-shadow: 0 0 0 3px rgba(212, 77, 70, 0.2);
}

.ap-check-list {
  list-style: none;
  margin: 10px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.ap-check-item {
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 10px 12px;
  background: #fcfcfd;
  font-size: 12px;
}
.ap-check-item.error {
  border-color: #efccc9;
  background: #fff7f6;
}
.ap-check-item.warn {
  border-color: #eddcb9;
  background: #fffbf2;
}
.ap-check-row {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
.ap-check-tag {
  font-size: 10px;
  padding: 1px 7px;
  border-radius: 99px;
  background: #eef0f4;
  color: var(--text-secondary);
}
.ap-check-tag.ok {
  background: #e6f6ee;
  color: #21734d;
}
.ap-check-tag.warn {
  background: #fff0d6;
  color: #9b6010;
}
.ap-check-tag.error {
  background: #fde5e3;
  color: #ab3730;
}
.ap-check-summary {
  color: var(--text-secondary);
}
.ap-check-detail {
  margin: 6px 0 0;
  font-size: 11px;
  color: var(--text-secondary);
  white-space: pre-wrap;
  line-height: 1.55;
}
.ap-missing-list {
  margin-top: 7px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 11px;
}
.ap-missing-title {
  color: #a23b35;
  font-weight: 600;
}
.ap-missing-list code {
  background: #fff;
  border: 1px solid #efd2cf;
  color: #8f2d27;
  padding: 2px 7px;
  border-radius: 5px;
  font-size: 11px;
}
.ap-fix-hint {
  margin-top: 8px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 7px 10px;
  border-radius: 7px;
  background: #f3f5fa;
  font-size: 11px;
  color: var(--text);
  line-height: 1.5;
}
.small-copy {
  padding: 4px 9px;
  font-size: 11px;
  flex-shrink: 0;
}

.ap-mode-tabs {
  display: inline-flex;
  background: #eef0f5;
  padding: 3px;
  border-radius: 9px;
  gap: 3px;
}
.ap-mode-tabs button {
  background: transparent;
  color: var(--text-secondary);
  padding: 6px 12px;
  font-size: 12px;
  border-radius: 7px;
}
.ap-mode-tabs button.active {
  background: var(--surface);
  color: var(--accent);
  font-weight: 600;
  box-shadow: 0 1px 4px rgba(28, 36, 56, 0.08);
}

.ap-input-meta {
  display: flex;
  align-items: flex-end;
  gap: 12px;
  margin-bottom: 10px;
  flex-wrap: wrap;
}
.ap-field {
  flex: 1;
  min-width: 220px;
  display: flex;
  flex-direction: column;
  gap: 5px;
}
.ap-field span {
  font-size: 11.5px;
  color: var(--text-secondary);
}
.ap-text-input textarea {
  min-height: 140px;
}
.ap-input-foot {
  margin-top: 6px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  font-size: 11px;
  color: var(--text-secondary);
}
.ap-upload-box {
  border: 1px dashed var(--border-strong);
  border-radius: 10px;
  padding: 16px;
  background: #fafbfd;
}
.ap-file-input {
  width: 100%;
  padding: 8px;
  background: var(--surface);
}
.ap-file-selected {
  margin-top: 10px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.ap-file-selected small {
  display: block;
  color: var(--text-secondary);
  font-size: 11px;
  margin-top: 2px;
}
.ap-upload-tip {
  margin: 10px 0 0;
  font-size: 11.5px;
  color: var(--text-secondary);
}

.ap-launch-bar {
  margin-top: 14px;
  display: flex;
  align-items: center;
  gap: 12px;
  flex-wrap: wrap;
}
.ap-launch-hint {
  font-size: 11.5px;
  color: var(--text-secondary);
}
.ap-launch-hint.ok {
  color: #236a47;
}

.ap-run-select {
  max-width: 380px;
  min-height: 34px;
  font-size: 12px;
  padding: 6px 10px;
}

.ap-empty-run {
  display: flex;
  align-items: center;
  gap: 10px;
  padding: 16px;
  border-radius: 10px;
  background: #f8f9fc;
  color: var(--text-secondary);
  font-size: 12px;
}
.ap-empty-run p {
  margin: 0;
}

.ap-run-summary {
  border: 1px solid var(--border);
  border-radius: 11px;
  padding: 15px 16px;
  background: #fafbfe;
}
.ap-run-summary.running,
.ap-run-summary.info {
  border-color: #cfd5f6;
  background: #f6f7ff;
}
.ap-run-summary.ok {
  border-color: #c8e6d5;
  background: #f3faf6;
}
.ap-run-summary.error {
  border-color: #f0ccc8;
  background: #fff6f5;
}
.ap-run-summary.warn {
  border-color: #ecd9b5;
  background: #fffaf0;
}

.ap-run-title {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}
.ap-run-profile {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-secondary);
}

.ap-status-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 99px;
  font-size: 11px;
  font-weight: 600;
  background: #eceef4;
  color: var(--text-secondary);
}
.ap-status-pill.running,
.ap-status-pill.info {
  background: var(--accent-soft);
  color: var(--accent);
}
.ap-status-pill.ok {
  background: #e3f5eb;
  color: #21734d;
}
.ap-status-pill.error {
  background: #fde6e4;
  color: #ab3730;
}
.ap-status-pill.warn {
  background: #fff0d6;
  color: #9b6010;
}

.ap-pulse-dot {
  display: inline-block;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: currentColor;
  animation: apPulse 1.3s ease-in-out infinite;
}
@keyframes apPulse {
  0%, 100% { opacity: 1; transform: scale(1); }
  50% { opacity: 0.35; transform: scale(0.75); }
}

.ap-run-metrics {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin-top: 13px;
  padding-top: 12px;
  border-top: 1px solid rgba(150, 160, 185, 0.2);
}
.ap-run-metrics span {
  display: block;
  font-size: 10.5px;
  color: var(--text-tertiary);
}
.ap-run-metrics strong {
  display: block;
  margin-top: 3px;
  font-size: 13px;
  color: var(--text);
}

.ap-run-error {
  margin: 11px 0 0;
  padding: 9px 11px;
  border-radius: 8px;
  background: #fff0ef;
  border: 1px solid #f0cbc8;
  color: #a23b35;
  font-size: 12px;
  line-height: 1.55;
}

.ap-run-actions {
  margin-top: 13px;
  display: flex;
  align-items: center;
  gap: 9px;
  flex-wrap: wrap;
}

.ap-next-episode-box {
  margin-top: 13px;
  padding-top: 13px;
  border-top: 1px dashed var(--border-strong);
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.ap-next-actions {
  display: flex;
  align-items: center;
  gap: 10px;
  flex-wrap: wrap;
}

.ap-step-list {
  list-style: none;
  margin: 14px 0 0;
  padding: 0;
  display: flex;
  flex-direction: column;
  gap: 7px;
}
.ap-step-row {
  display: flex;
  align-items: flex-start;
  gap: 11px;
  padding: 10px 12px;
  border-radius: 9px;
  border: 1px solid var(--border-light);
  background: #fbfcfd;
}
.ap-step-row.current,
.ap-step-row.running {
  border-color: #c7cef5;
  background: #f5f6ff;
}
.ap-step-row.ok {
  border-color: #d6ecdf;
  background: #f8fdf9;
}
.ap-step-row.error {
  border-color: #f0cbc8;
  background: #fff7f6;
}
.ap-step-row.warn {
  border-color: #ecd9b5;
  background: #fffbf2;
}

.ap-step-index {
  width: 24px;
  height: 24px;
  border-radius: 7px;
  display: grid;
  place-items: center;
  font-size: 10.5px;
  font-weight: 700;
  flex-shrink: 0;
  background: #eceff5;
  color: var(--text-secondary);
}
.ap-step-row.ok .ap-step-index {
  background: #dff3e8;
  color: #21734d;
}
.ap-step-row.running .ap-step-index {
  background: var(--accent);
  color: white;
}
.ap-step-row.error .ap-step-index {
  background: #fde2e0;
  color: #ab3730;
}

.ap-step-main {
  flex: 1;
  min-width: 0;
}
.ap-step-head {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  font-size: 12.5px;
}
.ap-step-status {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 10.5px;
  padding: 2px 8px;
  border-radius: 99px;
  background: #eef0f4;
  color: var(--text-secondary);
}
.ap-step-status.running {
  background: var(--accent-soft);
  color: var(--accent);
  font-weight: 600;
}
.ap-step-status.ok {
  background: #e6f6ee;
  color: #21734d;
}
.ap-step-status.error {
  background: #fde5e3;
  color: #ab3730;
}
.ap-step-status.warn {
  background: #fff0d6;
  color: #9b6010;
}
.ap-shot-chip {
  font-size: 10.5px;
  font-weight: 600;
  padding: 2px 8px;
  border-radius: 99px;
  background: #e9ecfc;
  color: #4952a8;
}
.ap-step-duration {
  margin-left: auto;
  font-size: 11px;
  color: var(--text-tertiary);
}
.ap-step-summary {
  margin: 5px 0 0;
  font-size: 11.5px;
  color: var(--text-secondary);
  line-height: 1.5;
}
.ap-artifact-badges {
  margin-top: 6px;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.ap-artifact-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 8px;
  border-radius: 6px;
  background: #f1f3f8;
  font-size: 10.5px;
}
.ap-artifact-chip em {
  font-style: normal;
  color: var(--text-tertiary);
}
.ap-artifact-chip b {
  font-weight: 600;
  color: var(--text);
}
.ap-step-error {
  margin: 6px 0 0;
  font-size: 11.5px;
  color: #a23b35;
  line-height: 1.5;
}

.ap-muted-box {
  padding: 12px 14px;
  border-radius: 9px;
  background: #f7f8fb;
  font-size: 12px;
  color: var(--text-secondary);
}
.ap-inline-error {
  margin: 8px 0 0;
  font-size: 11.5px;
  color: #a23b35;
  line-height: 1.55;
}
.ap-inline-warn {
  margin: 8px 0 0;
  font-size: 11.5px;
  color: #955d12;
  line-height: 1.55;
}
.text-btn {
  background: transparent;
  color: var(--accent);
  padding: 4px 6px;
  font-size: 11.5px;
}
.text-btn:hover {
  text-decoration: underline;
}

@media (max-width: 820px) {
  .ap-run-metrics {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
  .ap-run-profile {
    margin-left: 0;
    width: 100%;
  }
}
@media (max-width: 600px) {
  .autopilot-panel {
    padding: 15px 14px;
  }
  .ap-profile-grid {
    grid-template-columns: 1fr;
  }
  .ap-step-duration {
    margin-left: 0;
  }
}
</style>
