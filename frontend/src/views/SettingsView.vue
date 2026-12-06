<script setup>
import { computed, onMounted, ref } from 'vue';
import { api } from '../services/api';
import SvgIcon from '../components/SvgIcon.vue';
import {
  canStartWithPreflight,
  formatTimestamp,
  isPreflightForProfile,
  normalizePreflightReport,
  normalizeProfilesPayload,
  pickInitialProfile,
} from '../components/stages/autopilotState.js';

const STORAGE_PROFILE_KEY = 'manhua:autopilot-profile';

const backend = ref('checking');
const checkingAll = ref(false);

const profilesLoading = ref(false);
const profilesError = ref('');
const profilesState = ref(normalizeProfilesPayload(null));
const selectedProfileId = ref('');

const checkLlmNetwork = ref(true);
const preflightLoading = ref(false);
const preflightError = ref('');
const preflightRaw = ref(null);
const copiedHintId = ref('');
const notice = ref('');

let preflightSeq = 0;

const selectedProfile = computed(
  () => profilesState.value.profiles.find((p) => p.name === selectedProfileId.value) || null
);

const preflightView = computed(() => {
  const normalized = normalizePreflightReport(preflightRaw.value);
  return isPreflightForProfile(normalized, selectedProfileId.value) ? normalized : null;
});

const preflightDecision = computed(() => canStartWithPreflight(preflightView.value));

async function runPreflight(profileId = selectedProfileId.value) {
  const seq = ++preflightSeq;
  preflightLoading.value = true;
  preflightError.value = '';
  try {
    const report = await api.preflight(profileId || '', checkLlmNetwork.value);
    if (seq !== preflightSeq) return;
    preflightRaw.value = report;
  } catch (e) {
    if (seq !== preflightSeq) return;
    preflightRaw.value = null;
    preflightError.value = e?.message || '获取环境体检报告失败';
  } finally {
    if (seq === preflightSeq) preflightLoading.value = false;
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
    return true;
  } catch (e) {
    profilesError.value = e?.message || '读取算力 / 模型 Profile 清单失败';
    return false;
  } finally {
    profilesLoading.value = false;
  }
}

async function checkAll() {
  checkingAll.value = true;
  notice.value = '';
  try {
    await api.dashboard();
    backend.value = 'online';
    const loaded = await loadProfiles();
    if (loaded) {
      await runPreflight(selectedProfileId.value);
    }
  } catch (e) {
    // 只有「网络层失败」才代表后端连不上。后端活着但返回 4xx/5xx
    // （例如迁移未跑完、某个诊断接口报错）时，若也标成「未连接」，
    // 用户会被引去「启动后端」，排查方向与真实原因完全相反。
    backend.value = e?.isNetworkError ? 'offline' : 'online';
    preflightRaw.value = null;
    if (!e?.isNetworkError) {
      profilesError.value = e?.message || '后端已连接，但该接口返回错误';
    }
  } finally {
    checkingAll.value = false;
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

onMounted(checkAll);
</script>

<template>
  <div class="page-container settings-page">
    <header>
      <p class="overline">PROFILES &amp; PREFLIGHT</p>
      <h1>系统设置与环境体检</h1>
      <p>
        实时读取后端算力 / 模型 Profile（<code>/api/v1/profiles</code>）与启动前环境体检报告（<code>/api/v1/preflight</code>），按档位核验文本、图像、视频、存储与 FFmpeg 依赖。
      </p>
    </header>

    <div v-if="notice" class="settings-notice">
      <span>{{ notice }}</span>
      <button type="button" @click="notice = ''">×</button>
    </div>

    <!-- 1. 后端连接与当前配置档位 -->
    <section class="settings-section">
      <div class="section-title">
        <div>
          <h2>服务状态</h2>
          <p>创作工作台控制平台与环境体检接口</p>
        </div>
        <button class="btn secondary small" :disabled="checkingAll || preflightLoading" @click="checkAll">
          <SvgIcon name="refresh" :size="15" />
          {{ checkingAll ? '检测中…' : '全部重新检测' }}
        </button>
      </div>

      <div class="service-row">
        <span class="service-icon"><SvgIcon name="settings" /></span>
        <div>
          <strong>FastAPI 控制平台</strong>
          <small>
            已对接 <code>/api/v1/profiles</code> 与 <code>/api/v1/preflight</code>
            <template v-if="profilesState.configuredProfile">
              · 后端生效配置：<code>{{ profilesState.configuredProfile }}</code>
            </template>
          </small>
        </div>
        <span class="connection" :class="backend">
          <i></i>{{ backend === 'online' ? '已连接' : backend === 'offline' ? '未连接' : '检测中' }}
        </span>
      </div>

      <p v-if="backend === 'offline'" class="inline-alert error">
        无法连接到后端服务。请确认 FastAPI 后端已启动（默认
        <code>{{ 'http://127.0.0.1:8000' }}</code>），并确认后端 CORS 已放行当前前端地址；然后重新检测。
      </p>
      <p v-else-if="!profilesLoading && !profilesState.configurationValid && profilesState.configuredProfile" class="inline-alert warn">
        后端环境变量 PROFILE_NAME 当前值「{{ profilesState.configuredProfile }}」不在已登记档位目录中，请在下方选择有效档位并检查配置。
      </p>
    </section>

    <!-- 2. 算力 / 模型 Profile 档位（真实来自 /api/v1/profiles） -->
    <section class="settings-section">
      <div class="section-title">
        <div>
          <h2>算力 / 模型 Profile</h2>
          <p>点击任意档位即可切换核验对应的文本、图像、视频与成片交付规格</p>
        </div>
      </div>

      <p v-if="profilesError" class="inline-alert error">{{ profilesError }}</p>
      <div v-else-if="profilesLoading && !profilesState.profiles.length" class="muted-state">
        正在读取后端 Profile 清单…
      </div>
      <div v-else-if="!profilesState.profiles.length" class="muted-state">
        暂无可用 Profile 数据，请确认后端服务已启动并重新检测。
      </div>
      <div v-else class="profile-grid">
        <button
          v-for="p in profilesState.profiles"
          :key="p.name"
          type="button"
          class="profile-card"
          :class="{ selected: selectedProfileId === p.name }"
          @click="selectProfile(p.name)"
        >
          <div class="profile-top">
            <span class="tier-badge" :class="p.tier || 'custom'">{{ p.tierLabel }}</span>
            <code>{{ p.name }}</code>
            <span v-if="p.name === profilesState.defaultProfile" class="tag-pill active">当前生效</span>
            <span v-else-if="p.isDefault" class="tag-pill">默认档</span>
          </div>
          <h3>{{ p.label }}</h3>
          <p v-if="p.description" class="profile-desc">{{ p.description }}</p>
          <dl>
            <div><dt>文本大模型</dt><dd>{{ p.llmProviderLabel }} · {{ p.llmModel || '—' }}</dd></div>
            <div><dt>图像模型</dt><dd>{{ p.imageModel || '—' }}</dd></div>
            <div>
              <dt>视频模型</dt>
              <dd>{{ p.videoModelId || '—' }}（{{ p.videoSizeText }} · {{ p.videoSteps }}步 / {{ p.videoFps }}fps）</dd>
            </div>
            <div><dt>成片交付</dt><dd>{{ p.deliveryText }}</dd></div>
          </dl>
        </button>
      </div>
    </section>

    <!-- 3. 启动前环境体检（真实来自 /api/v1/preflight） -->
    <section class="settings-section">
      <div class="section-title">
        <div>
          <h2>启动前环境体检（Preflight Doctor）</h2>
          <p>
            当前核验档位：
            <strong>{{ selectedProfile?.label || selectedProfileId || '未选择' }}</strong>
          </p>
        </div>
        <div class="preflight-controls">
          <label class="checkbox-label">
            <input v-model="checkLlmNetwork" type="checkbox" @change="runPreflight()" />
            <span>探测大模型连通性</span>
          </label>
          <button
            class="btn secondary small"
            :disabled="preflightLoading || !selectedProfileId || backend === 'offline'"
            @click="runPreflight()"
          >
            <SvgIcon name="refresh" :size="15" />
            {{ preflightLoading ? '体检中…' : '重新体检' }}
          </button>
        </div>
      </div>

      <div v-if="preflightError" class="preflight-summary error">
        <span class="light red" aria-hidden="true"></span>
        <div>
          <strong>环境体检请求失败</strong>
          <p>{{ preflightError }}</p>
        </div>
      </div>
      <div v-else-if="preflightLoading && !preflightView" class="muted-state">
        正在核验「{{ selectedProfile?.name || selectedProfileId }}」的 Profile、存储可写性、FFmpeg/字体、大模型与 ComfyUI 节点和权重…
      </div>
      <template v-else-if="preflightView">
        <div class="preflight-summary" :class="preflightView.statusMeta.tone">
          <span class="light" :class="preflightView.statusMeta.light" aria-hidden="true"></span>
          <div class="preflight-summary-body">
            <strong>{{ preflightView.statusMeta.label }}</strong>
            <p>
              通过 {{ preflightView.counts.ok }} · 警告 {{ preflightView.counts.warn }} · 阻断 {{ preflightView.counts.error }}
              <template v-if="preflightView.checkedAt">
                · 检测时间 {{ formatTimestamp(preflightView.checkedAt) }}
              </template>
            </p>
          </div>
          <span class="ready-pill" :class="preflightView.ready ? 'ok' : 'error'">
            {{ preflightView.ready ? '允许开工' : '存在阻断项' }}
          </span>
        </div>

        <p v-if="preflightDecision.blocked" class="inline-alert error">{{ preflightDecision.reason }}</p>
        <p v-else-if="preflightDecision.warning" class="inline-alert warn">{{ preflightDecision.reason }}</p>

        <div v-if="preflightView.profileSummary.delivery || preflightView.profileSummary.videoModelLabel" class="summary-specs">
          <span v-if="preflightView.profileSummary.llmProvider">
            大模型：{{ preflightView.profileSummary.llmProvider }} / {{ preflightView.profileSummary.llmModel || '—' }}
          </span>
          <span v-if="preflightView.profileSummary.videoModelLabel">
            视频档案：{{ preflightView.profileSummary.videoModelLabel }}
          </span>
          <span v-if="preflightView.profileSummary.delivery">
            成片规格：{{ preflightView.profileSummary.delivery }}
          </span>
        </div>

        <ul class="check-list">
          <li
            v-for="item in preflightView.checks"
            :key="item.id"
            class="check-item"
            :class="item.statusMeta.tone"
          >
            <div class="check-head">
              <span class="light small" :class="item.statusMeta.light" aria-hidden="true"></span>
              <strong>{{ item.label }}</strong>
              <span class="check-badge" :class="item.statusMeta.tone">{{ item.statusMeta.shortLabel }}</span>
              <span class="check-summary">{{ item.summary }}</span>
            </div>
            <p v-if="item.detail" class="check-detail">{{ item.detail }}</p>
            <div v-if="item.missingItems.length" class="missing-row">
              <span>缺失项：</span>
              <code v-for="(m, idx) in item.missingItems" :key="idx">{{ m }}</code>
            </div>
            <div v-if="item.fixHint" class="fix-row">
              <span>修复提示：{{ item.fixHint }}</span>
              <button type="button" class="ghost copy-btn" @click="copyFixHint(item.id, item.fixHint)">
                {{ copiedHintId === item.id ? '已复制' : '复制' }}
              </button>
            </div>
          </li>
        </ul>
      </template>
      <div v-else class="muted-state">
        尚未获取到体检报告，请选择上方档位后点击「重新体检」。
      </div>
    </section>

    <p class="settings-note">
      以上档位参数、存储可写性、FFmpeg / 中文字体、大模型与 ComfyUI 节点权重状态均实时来自后端
      <code>/api/v1/profiles</code> 与 <code>/api/v1/preflight</code>。API Key 仅在后端脱敏检测，绝不返回或存储在前端。
    </p>
  </div>
</template>

<style scoped>
.settings-page { max-width: 1060px; }
.settings-page > header { margin: 18px 0 26px; }
.overline { font-size: 10px; letter-spacing: 1.6px; color: var(--accent); font-weight: 700; margin: 0; }
.settings-page h1 { font-size: 28px; margin: 6px 0 8px; }
.settings-page > header > p:not(.overline) { color: var(--text-secondary); font-size: 13px; line-height: 1.65; }
.settings-page code { font-size: 11px; background: #eef0f5; color: var(--text); padding: 1px 6px; border-radius: 5px; }

.settings-notice { display: flex; align-items: center; gap: 10px; padding: 10px 14px; border-radius: 9px; margin-bottom: 14px; font-size: 12px; background: #eef0fc; color: var(--accent); border: 1px solid #d4daf6; }
.settings-notice button { margin-left: auto; background: transparent; color: inherit; padding: 0 4px; }

.settings-section { background: var(--surface); border: 1px solid var(--border); border-radius: 12px; padding: 22px; margin-bottom: 16px; }
.section-title { display: flex; align-items: flex-start; justify-content: space-between; gap: 15px; margin-bottom: 16px; flex-wrap: wrap; }
.section-title h2 { font-size: 17px; margin: 0; }
.section-title p { font-size: 12px; color: var(--text-secondary); margin: 5px 0 0; }
.section-title .btn { display: inline-flex; gap: 6px; align-items: center; }

.service-row { display: flex; align-items: center; gap: 12px; border-top: 1px solid var(--border); padding-top: 16px; }
.service-icon { display: grid; place-items: center; width: 38px; height: 38px; background: var(--accent-soft); color: var(--accent); border-radius: 9px; flex-shrink: 0; }
.service-row strong, .service-row small { display: block; }
.service-row strong { font-size: 13px; }
.service-row small { font-size: 11px; color: var(--text-secondary); margin-top: 4px; line-height: 1.5; }
.connection { margin-left: auto; font-size: 11.5px; color: var(--text-secondary); white-space: nowrap; }
.connection i { display: inline-block; width: 7px; height: 7px; background: #9aa3af; border-radius: 50%; margin-right: 6px; }
.connection.online { color: #277b55; }
.connection.online i { background: #35a772; }
.connection.offline { color: #ae4942; }
.connection.offline i { background: #d5665e; }

.inline-alert { margin: 12px 0 0; padding: 10px 12px; border-radius: 8px; font-size: 12px; line-height: 1.55; }
.inline-alert.error { background: #fff1f0; border: 1px solid #f0cbc8; color: #a23b35; }
.inline-alert.warn { background: #fff8eb; border: 1px solid #ecd9b5; color: #8f5a12; }
.muted-state { padding: 14px; border-radius: 9px; background: #f7f8fb; color: var(--text-secondary); font-size: 12px; }

.profile-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(310px, 1fr)); gap: 14px; }
.profile-card { text-align: left; background: #fbfbfd; color: var(--text); border: 1px solid var(--border); border-radius: 11px; padding: 17px; display: flex; flex-direction: column; gap: 8px; }
.profile-card:hover { border-color: #b7bee9; background: #f8f9ff; }
.profile-card.selected { border-color: var(--accent); background: #f5f6ff; box-shadow: 0 0 0 2px rgba(98, 106, 197, 0.14); }
.profile-top { display: flex; align-items: center; gap: 7px; flex-wrap: wrap; }
.tier-badge { font-size: 10.5px; font-weight: 600; padding: 2px 8px; border-radius: 99px; background: #edf0f5; color: #525d70; }
.tier-badge.local { background: #e9f6ee; color: #23744e; }
.tier-badge.cloud { background: var(--accent-soft); color: var(--accent); }
.tag-pill { margin-left: auto; font-size: 10px; padding: 2px 8px; border-radius: 99px; background: white; border: 1px solid var(--border); color: var(--text-secondary); }
.tag-pill.active { border-color: #cbd2f5; color: var(--accent); background: #ffffff; font-weight: 600; }
.profile-card h3 { font-size: 15px; margin: 2px 0 0; line-height: 1.45; }
.profile-desc { font-size: 12px; color: var(--text-secondary); line-height: 1.65; margin: 0; }
.profile-card dl { margin: 6px 0 0; padding-top: 6px; border-top: 1px dashed var(--border); }
.profile-card dl > div { display: flex; justify-content: space-between; gap: 12px; padding: 6px 0; font-size: 11.5px; border-top: 1px solid var(--border-light); }
.profile-card dl > div:first-child { border-top: 0; }
.profile-card dt { color: var(--text-secondary); flex-shrink: 0; }
.profile-card dd { margin: 0; text-align: right; overflow-wrap: anywhere; color: var(--text); }

.preflight-controls { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.checkbox-label { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--text-secondary); cursor: pointer; }
.checkbox-label input { width: 14px; height: 14px; padding: 0; }

.preflight-summary { display: flex; align-items: center; gap: 12px; padding: 13px 15px; border-radius: 10px; border: 1px solid var(--border); background: #f9fafc; }
.preflight-summary.ok { background: #f1faf5; border-color: #c8e7d6; }
.preflight-summary.warn { background: #fff9ee; border-color: #ecd9b5; }
.preflight-summary.error { background: #fff2f1; border-color: #f0cbc8; }
.preflight-summary-body { flex: 1; min-width: 0; }
.preflight-summary strong { display: block; font-size: 13.5px; }
.preflight-summary p { margin: 3px 0 0; font-size: 11.5px; color: var(--text-secondary); }
.ready-pill { font-size: 11px; font-weight: 600; padding: 4px 10px; border-radius: 99px; flex-shrink: 0; }
.ready-pill.ok { background: #e3f5eb; color: #21734d; }
.ready-pill.error { background: #fde6e4; color: #ab3730; }

.light { width: 11px; height: 11px; border-radius: 50%; flex-shrink: 0; background: #9aa3af; }
.light.small { width: 8px; height: 8px; }
.light.green { background: #2fa36b; box-shadow: 0 0 0 3px rgba(47, 163, 107, 0.18); }
.light.yellow { background: #d89422; box-shadow: 0 0 0 3px rgba(216, 148, 34, 0.2); }
.light.red { background: #d44d46; box-shadow: 0 0 0 3px rgba(212, 77, 70, 0.2); }

.summary-specs { margin-top: 10px; display: flex; flex-wrap: wrap; gap: 8px 16px; font-size: 11.5px; color: var(--text-secondary); }

.check-list { list-style: none; margin: 12px 0 0; padding: 0; display: flex; flex-direction: column; gap: 9px; }
.check-item { border: 1px solid var(--border); border-radius: 10px; padding: 12px 14px; background: #fcfcfd; font-size: 12px; }
.check-item.error { border-color: #efccc9; background: #fff7f6; }
.check-item.warn { border-color: #eddcb9; background: #fffbf2; }
.check-head { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
.check-badge { font-size: 10px; padding: 2px 7px; border-radius: 99px; background: #eef0f4; color: var(--text-secondary); }
.check-badge.ok { background: #e6f6ee; color: #21734d; }
.check-badge.warn { background: #fff0d6; color: #9b6010; }
.check-badge.error { background: #fde5e3; color: #ab3730; }
.check-summary { color: var(--text-secondary); }
.check-detail { margin: 7px 0 0; font-size: 11.5px; color: var(--text-secondary); white-space: pre-wrap; line-height: 1.6; }
.missing-row { margin-top: 8px; display: flex; flex-wrap: wrap; align-items: center; gap: 6px; font-size: 11px; color: #a23b35; font-weight: 600; }
.missing-row code { background: #fff; border: 1px solid #efd2cf; color: #8f2d27; padding: 2px 7px; font-weight: 400; }
.fix-row { margin-top: 8px; display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 8px 10px; border-radius: 7px; background: #f3f5fa; font-size: 11.5px; line-height: 1.55; }
.copy-btn { padding: 4px 10px; font-size: 11px; flex-shrink: 0; }

.settings-note { font-size: 11px; line-height: 1.7; color: var(--text-tertiary); }

@media (max-width: 650px) {
  .profile-grid { grid-template-columns: 1fr; }
  .settings-page h1 { font-size: 24px; }
  .preflight-summary { flex-wrap: wrap; }
}
</style>
