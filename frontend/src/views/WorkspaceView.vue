<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
import SvgIcon from '../components/SvgIcon.vue';
import StoryBibleStage from '../components/stages/StoryBibleStage.vue';
import PlanningStage from '../components/stages/PlanningStage.vue';
import ChaptersStage from '../components/stages/ChaptersStage.vue';
import ScriptStage from '../components/stages/ScriptStage.vue';
import AssetsStage from '../components/stages/AssetsStage.vue';
import StoryboardStage from '../components/stages/StoryboardStage.vue';
import ImagesStage from '../components/stages/ImagesStage.vue';
import ReadyStage from '../components/stages/ReadyStage.vue';
import AutopilotPanel from '../components/AutopilotPanel.vue';
import QueueView from './QueueView.vue';
import {
  buildRunBadgeText,
  normalizeAutopilotRun,
  selectActiveOrLatestRun,
  shouldAutoOpenAutopilot,
} from '../components/stages/autopilotState.js';
import {
  REQUIRED_GATE_POLICY_VERSION, TOTAL_API_STAGES, WORKFLOW_STEPS,
  stageMeta, stagePositionInStep, stepOfStage,
} from '../workflow/stages.js';

const props = defineProps({ projectId: { type: String, required: true }, initialStage: { type: Number, default: 1 } });
const emit = defineEmits(['back', 'project-change', 'stage-change']);
const STATUS = { NOT_STARTED: '未开始', IN_PROGRESS: '制作中', AI_GENERATING: 'AI 生成中', REVIEW_REQUIRED: '待人工审批', APPROVED: '已审批', NEEDS_REVISION: '需要修订', FAILED: '生成失败' };
const workflow = ref(null); const project = ref(null); const episodes = ref([]); const currentStage = ref(1); const currentEpisodeId = ref(''); const stageData = ref(null); const loading = ref(true); const stageLoading = ref(false); const busy = ref(false); const error = ref(''); const notice = ref(''); const stageRef = ref(null); const queueOpen = ref(false); const activeCount = ref(0); const mobileSteps = ref(false);
/** 展开显示「工序」子阶段的步骤 key（默认展开当前步）。 */
const expandedSteps = ref([]);
/** 右侧「门槛说明」面板是否展开。 */
const gatePanelOpen = ref(false);
/** 「小说直出一键制作（Autopilot）」面板开关与顶栏实时状态。 */
const autopilotOpen = ref(false);
const autopilotActive = ref(false);
const autopilotBadge = ref('');
const autopilotOpenKey = (pid) => `manhua:autopilot-open:${pid}`;
const autopilotRunKey = (pid) => `manhua:autopilot-run:${pid}`;
let queueTimer = null;
const episodeScoped = computed(() => [4, 6, 7, 8].includes(currentStage.value));
const activeMeta = computed(() => stageMeta(currentStage.value));
const activeStep = computed(() => stepOfStage(currentStage.value));
const activePosition = computed(() => stagePositionInStep(currentStage.value));
const activeHint = computed(() => activeStep.value.stages.find(item => item.id === currentStage.value)?.hint || '');
const activeState = computed(() => stageData.value?.episode_state || stageData.value);
const currentEpisode = computed(() => episodes.value.find(e => e.id === currentEpisodeId.value));
const stageStates = computed(() => workflow.value?.stages || []);
const stateOf = stage => stageStates.value.find(s => s.stage === stage) || null;
/** 被弱化 / 仍保留的门槛：全部来自后端，UI 只负责展示，不自行编造。 */
const gatePolicy = computed(() => workflow.value?.gate_policy || null);
const gatePolicyReady = computed(() => gatePolicy.value?.version === REQUIRED_GATE_POLICY_VERSION);
const relaxedGates = computed(() => gatePolicy.value?.relaxed || []);
const retainedChecks = computed(() => gatePolicy.value?.retained || []);
const relaxedReasons = computed(() => {
  const map = {};
  for (const item of relaxedGates.value) map[item.stage] = item.note;
  return map;
});
/** 每个步骤的完成度：按该步后端阶段里 APPROVED 的比例统计。 */
function stepProgress(step) {
  const total = step.stages.length;
  const approved = step.stages.filter(item => stateOf(item.id)?.status === 'APPROVED').length;
  return { approved, total, done: approved === total, percent: total ? Math.round(approved / total * 100) : 0 };
}
function stepHasRevision(step) {
  return step.stages.some(item => stateOf(item.id)?.status === 'NEEDS_REVISION');
}
function stepLocked(step) {
  return step.stages.every(item => !stateOf(item.id)?.unlocked);
}
function isStepExpanded(step) {
  return expandedSteps.value.includes(step.key);
}
function toggleStep(step) {
  expandedSteps.value = isStepExpanded(step)
    ? expandedSteps.value.filter(key => key !== step.key)
    : [...expandedSteps.value, step.key];
}
/** 点步骤标题 = 进入该步主入口；已有展开的子阶段时再次点击收起。 */
function enterStep(step) {
  const expanded = isStepExpanded(step);
  if (!expanded) expandedSteps.value = [...expandedSteps.value, step.key];
  // 已经停在本步主入口且已展开时，再点一次才收起，避免「点了没反应」。
  if (expanded && currentStage.value === step.primary) { toggleStep(step); return; }
  openStage(step.primary);
}

function persist() {
  const payload = { projectId: props.projectId, stage: currentStage.value, episodeId: currentEpisodeId.value };
  localStorage.setItem('manhua:last-project', JSON.stringify(payload));
  emit('stage-change', currentStage.value);
}
function persistAutopilotOpen(open) {
  try {
    localStorage.setItem(autopilotOpenKey(props.projectId), open ? '1' : '0');
  } catch {}
}
function toggleAutopilot() {
  autopilotOpen.value = !autopilotOpen.value;
  persistAutopilotOpen(autopilotOpen.value);
}
function closeAutopilot() {
  autopilotOpen.value = false;
  persistAutopilotOpen(false);
}
function onAutopilotActiveChange(summary) {
  autopilotActive.value = Boolean(summary?.active);
  autopilotBadge.value = summary?.badgeText || '';
}
async function loadAutopilotSummary(autoExpand = false) {
  try {
    const res = await api.listAutopilotRuns({ projectId: props.projectId, limit: 10 });
    const rows = Array.isArray(res?.runs) ? res.runs : [];
    let preferredId = '';
    try {
      preferredId = localStorage.getItem(autopilotRunKey(props.projectId)) || '';
    } catch {}
    const chosen = selectActiveOrLatestRun(rows, preferredId);
    const view = chosen ? normalizeAutopilotRun(chosen) : null;
    autopilotActive.value = Boolean(view?.isActive);
    autopilotBadge.value = view ? buildRunBadgeText(view) : '';
    if (autoExpand) {
      let storedOpen = '';
      try {
        storedOpen = localStorage.getItem(autopilotOpenKey(props.projectId)) || '';
      } catch {}
      autopilotOpen.value = shouldAutoOpenAutopilot(view, storedOpen);
    }
  } catch {}
}
async function openAutopilotDelivery({ episodeId } = {}) {
  try {
    const [freshWorkflow, freshEpisodes] = await Promise.all([
      api.workflow(props.projectId),
      api.listEpisodes(props.projectId),
    ]);
    workflow.value = freshWorkflow;
    episodes.value = freshEpisodes;
    if (episodeId) {
      currentEpisodeId.value = episodeId;
    } else if (!currentEpisodeId.value && freshEpisodes.length) {
      currentEpisodeId.value = freshEpisodes[0].id;
    }
    closeAutopilot();
    await openStage(TOTAL_API_STAGES);
    notice.value = '已跳转至成片验收阶段，可播放、检查字幕或下载导出的整集 MP4。';
  } catch (e) {
    error.value = e?.message || '跳转成片验收失败';
  }
}
async function loadQueueCount() {
  try { const jobs = await api.listJobs(props.projectId); activeCount.value = jobs.filter(j => ['pending', 'running'].includes(j.status)).length; } catch {}
  if (!autopilotOpen.value && autopilotActive.value) {
    await loadAutopilotSummary(false);
  }
}
async function loadBase() {
  loading.value = true; error.value = '';
  try {
    [workflow.value, project.value, episodes.value] = await Promise.all([api.workflow(props.projectId), api.listProjects().then(rows => rows.find(p => p.id === props.projectId)), api.listEpisodes(props.projectId)]);
    currentEpisodeId.value = episodes.value.some(e => e.id === workflow.value.last_active_episode_id) ? workflow.value.last_active_episode_id : episodes.value[0]?.id || '';
    // 直接进「当前阶段」；不再因为上游未审批而强制弹回第 1 步。
    const requested = Number(props.initialStage) || 1;
    const target = stateOf(requested)?.unlocked ? requested : workflow.value.current_stage;
    currentStage.value = stateOf(target)?.unlocked ? target : WORKFLOW_STEPS[0].primary;
    expandedSteps.value = [stepOfStage(currentStage.value).key];
    await Promise.all([openStage(currentStage.value, false), loadAutopilotSummary(true)]);
  } catch (e) { error.value = e.message; }
  finally { loading.value = false; }
}
async function loadStage() {
  if (!currentStage.value) return;
  stageLoading.value = true; error.value = '';
  try {
    stageData.value = await api.stage(props.projectId, currentStage.value, episodeScoped.value ? currentEpisodeId.value : null);
    persist();
  } catch (e) { error.value = e.message; }
  finally { stageLoading.value = false; }
}
/**
 * 进入阶段。
 *
 * 门槛说明必须来自后端 ``lock_reason``，不再本地拼一句「请先审批 X」：
 * 现在的锁只代表「缺数据会写坏结果」，措辞要能直接指导下一步动作。
 */
async function openStage(stage, record = true) {
  const target = stateOf(stage);
  if (target && !target.unlocked) {
    error.value = target.lock_reason || `「${stageMeta(stage).name}」还缺前置内容，请先补齐再进入`;
    const dependency = gatePolicy.value?.prerequisites?.[String(stage)]?.depends_on;
    if (dependency) {
      expandedSteps.value = [stepOfStage(dependency).key];
    }
    return;
  }
  currentStage.value = stage; notice.value = ''; error.value = ''; mobileSteps.value = false;
  const step = stepOfStage(stage);
  if (!isStepExpanded(step)) expandedSteps.value = [...expandedSteps.value, step.key];
  try { if (record) workflow.value = await api.resumeProject(props.projectId, stage, currentEpisodeId.value || null); } catch (e) { error.value = e.message; }
  await loadStage();
}
async function selectEpisode(id) {
  currentEpisodeId.value = id; error.value = ''; notice.value = '';
  try { workflow.value = await api.resumeProject(props.projectId, currentStage.value, id); } catch (e) { error.value = e.message; }
  await loadStage();
}
async function refresh() {
  try {
    const [freshWorkflow, freshEpisodes] = await Promise.all([api.workflow(props.projectId), api.listEpisodes(props.projectId)]);
    workflow.value = freshWorkflow; episodes.value = freshEpisodes;
    if (!currentEpisodeId.value && freshEpisodes.length) currentEpisodeId.value = freshEpisodes[0].id;
    await loadStage(); await loadQueueCount(); emit('project-change');
  } catch (e) { error.value = e.message; }
}
async function approve() {
  busy.value = true; error.value = ''; notice.value = '';
  try {
    if (stageRef.value?.save) await stageRef.value.save();
    await api.approveStage(props.projectId, currentStage.value, episodeScoped.value ? currentEpisodeId.value : null);
    const approvedName = activeMeta.value.name;
    await refresh();
    notice.value = `「${approvedName}」已通过人工审批。`;
    // 自动前进只发生在「下一阶段的数据前置条件已满足」时；
    // 否则停在当前步并说明原因，避免把用户弹到一个 409 错误页。
    if (currentStage.value < TOTAL_API_STAGES) {
      const next = currentStage.value + 1;
      if (stateOf(next)?.unlocked) await openStage(next);
      else notice.value = `「${approvedName}」已通过人工审批。下一步「${stageMeta(next).name}」还缺少前置内容，补齐后可从左侧导航直接进入。`;
    }
  } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function reject() {
  if (!window.confirm('将本阶段退回为“需要修订”？已保存的内容和版本不会丢失。')) return;
  busy.value = true; error.value = '';
  try { await api.rejectStage(props.projectId, currentStage.value, episodeScoped.value ? currentEpisodeId.value : null); await refresh(); notice.value = '已退回修改，完善后可再次提交审批。'; }
  catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
function onPlannedEpisodes(items) {
  if (!items?.length) return;
  items.forEach(item => { const existing = episodes.value.find(e => e.id === item.id); if (existing) Object.assign(existing, item); else episodes.value.push(item); });
  if (!currentEpisodeId.value) currentEpisodeId.value = items[0].id;
}
/** 主链路顺序：跳过「可选」阶段（如小说章节），只推进必经关卡。 */
const OPTIONAL_STAGES = new Set(
  WORKFLOW_STEPS.flatMap(step => step.stages.filter(item => item.optional).map(item => item.id)),
);
function nextStageTarget() {
  for (let stage = currentStage.value + 1; stage <= TOTAL_API_STAGES; stage += 1) {
    if (OPTIONAL_STAGES.has(stage)) continue;
    if (stateOf(stage)?.unlocked) return stage;
  }
  return null;
}
/** 下一步按钮文案：跨越了不可进入的阶段时要说清楚，而不是静默跳步。 */
const nextStageLabel = computed(() => {
  const target = nextStageTarget();
  if (!target) return '';
  const skipped = [];
  for (let stage = currentStage.value + 1; stage < target; stage += 1) skipped.push(stageMeta(stage).name);
  return skipped.length ? `下一步（跳过 ${skipped.join('、')}）` : '下一步';
});
watch(() => props.initialStage, stage => {
  if (!loading.value && Number(stage) && Number(stage) !== currentStage.value) openStage(Number(stage), false);
});
onMounted(() => { loadBase(); loadQueueCount(); queueTimer = setInterval(loadQueueCount, 2500); });
onBeforeUnmount(() => clearInterval(queueTimer));
</script>

<template>
  <div class="workspace-shell">
    <header class="workspace-topbar">
      <div class="workspace-project"><button class="icon-btn back-button" title="返回项目" @click="emit('back')"><SvgIcon name="back" :size="19" /></button><div><span>项目工作台</span><h1>{{ project?.name || '正在读取项目' }}</h1></div></div>
      <div class="topbar-right">
        <span v-if="currentEpisode && episodeScoped" class="episode-context">第 {{ currentEpisode.episode_number }} 集</span>
        <button class="autopilot-button" :class="{ active: autopilotOpen, running: autopilotActive }" @click="toggleAutopilot"><SvgIcon name="spark" :size="15" /><span>小说直出</span><b v-if="autopilotBadge">{{ autopilotBadge }}</b></button>
        <button class="gate-button" :class="{ dim: !gatePolicyReady }" @click="gatePanelOpen = !gatePanelOpen"><SvgIcon name="lock" :size="15" /><span>门槛说明</span><b>{{ relaxedGates.length }}</b></button>
        <button class="queue-button" @click="queueOpen = true"><SvgIcon name="queue" :size="17" /><span>生成队列</span><b v-if="activeCount">{{ activeCount }}</b></button>
      </div>
    </header>

    <div class="mobile-stage-select"><button @click="mobileSteps = !mobileSteps"><span>STEP {{ activeStep.step }} / {{ WORKFLOW_STEPS.length }} · {{ activeStep.name }}</span><SvgIcon name="chevron" :size="16" /></button></div>
    <div class="workspace-body">
      <aside class="stage-sidebar" :class="{ open: mobileSteps }">
        <div class="sidebar-caption">5 步核心工作流 <span>README</span></div>
        <nav>
          <div v-for="step in WORKFLOW_STEPS" :key="step.key" class="step-group" :class="{ current: activeStep.key === step.key }">
            <button class="step-head" :class="{ current: activeStep.key === step.key }" @click="enterStep(step)">
              <span class="step-number"><SvgIcon v-if="stepProgress(step).done" name="check" :size="15" /><template v-else>{{ step.step }}</template></span>
              <span class="step-label"><strong>{{ step.name }}</strong><small>{{ step.short }}</small></span>
              <span class="step-state"><i v-if="stepHasRevision(step)" class="revise-dot" title="需要修订"></i><SvgIcon v-if="stepLocked(step)" name="lock" :size="13" /><span v-else>{{ stepProgress(step).approved }}/{{ stepProgress(step).total }}</span></span>
            </button>
            <div v-if="isStepExpanded(step)" class="step-stages">
              <button v-for="item in step.stages" :key="item.id" class="stage-nav-item" :class="{ active: currentStage === item.id, locked: !stateOf(item.id)?.unlocked, advisory: stateOf(item.id)?.lock_mode === 'advisory' }" @click="openStage(item.id)">
                <span class="stage-number"><SvgIcon v-if="stateOf(item.id)?.status === 'APPROVED'" name="check" :size="14" /><SvgIcon v-else-if="!stateOf(item.id)?.unlocked" name="lock" :size="13" /><template v-else>{{ String(item.id).padStart(2, '0') }}</template></span>
                <span class="stage-label"><strong>{{ stageMeta(item.id).name }}</strong><small>{{ item.hint }}</small></span>
                <em v-if="item.optional" class="optional-tag">可选</em>
              </button>
            </div>
          </div>
        </nav>
        <div class="workflow-note"><SvgIcon name="lock" :size="15" /><p>人工审批仍保留<br />只锁会写坏数据的关卡</p><button class="note-link" @click="gatePanelOpen = true">查看门槛说明</button></div>
      </aside>

      <main class="workspace-main">
        <div v-if="loading" class="workspace-loading">正在恢复上次的制作位置…</div>
        <template v-else>
          <AutopilotPanel
            v-if="autopilotOpen"
            :project-id="projectId"
            :project="project"
            :episodes="episodes"
            @close="closeAutopilot"
            @refresh="refresh"
            @open-delivery="openAutopilotDelivery"
            @active-change="onAutopilotActiveChange"
          />

          <header class="stage-heading">
            <div>
              <p>STEP {{ activeStep.step }} / {{ WORKFLOW_STEPS.length }} · STAGE {{ String(currentStage).padStart(2, '0') }} / {{ String(TOTAL_API_STAGES).padStart(2, '0') }}</p>
              <h2>{{ activeMeta.name }}</h2>
              <span>{{ activeStep.description }}</span>
              <small class="stage-hint">{{ activeHint }} · 本步第 {{ activePosition.index }} / {{ activePosition.total }} 个阶段</small>
            </div>
            <div class="stage-state"><span v-if="activeState" class="status-chip" :class="activeState.status?.toLowerCase()">{{ STATUS[activeState.status] || activeState.status }}</span><small v-if="activeState?.version">内容版本 v{{ activeState.version }}</small></div>
          </header>

          <section v-if="gatePanelOpen" class="gate-panel">
            <header class="gate-heading"><div><h3>审批门槛说明</h3><p>对齐 README「保留人工定稿，削减多余卡点」：前序非关键审批不再阻塞本阶段，但会写坏数据的关卡仍然保留。</p></div><button class="icon-btn" @click="gatePanelOpen = false">×</button></header>
            <p v-if="!gatePolicyReady" class="gate-warning">后端未返回门槛策略（{{ gatePolicy?.version || '缺失' }}），请重启后端后再确认以下说明是否生效。</p>
            <div class="gate-grid">
              <div class="gate-column"><h4>已弱化的审批门槛 <span>{{ relaxedGates.length }}</span></h4><ul><li v-for="item in relaxedGates" :key="item.stage"><strong>「{{ item.stage_name }}」</strong><span>{{ item.note }}</span></li></ul></div>
              <div class="gate-column"><h4>仍然保留的强校验 <span>{{ retainedChecks.length }}</span></h4><ul class="retained"><li v-for="(item, index) in retainedChecks" :key="index"><SvgIcon name="lock" :size="13" /><span>{{ item }}</span></li></ul></div>
            </div>
          </section>

          <div v-if="error" class="workspace-alert error-alert"><span>{{ error }}</span><button @click="error = ''">×</button></div>
          <div v-if="notice" class="workspace-alert notice-alert"><SvgIcon name="check" :size="17" /><span>{{ notice }}</span><button @click="notice = ''">×</button></div>
          <div v-if="activeState?.outdated" class="workspace-alert warning-alert">上游内容有更新，建议复核本阶段后再审批；此处不强制阻塞，版本历史都保留。</div>
          <div v-if="activeState && !activeState.unlocked" class="workspace-alert warning-alert">{{ activeState.lock_reason }}</div>

          <div class="stage-content" :class="{ refreshing: stageLoading }">
            <StoryBibleStage v-if="currentStage === 1" ref="stageRef" :project-id="projectId" :state="stageData" @refresh="refresh" @error="error = $event" />
            <PlanningStage v-else-if="currentStage === 2" ref="stageRef" :project-id="projectId" :state="stageData" @refresh="refresh" @error="error = $event" @episodes="onPlannedEpisodes" />
            <ChaptersStage v-else-if="currentStage === 3" ref="stageRef" :project-id="projectId" :state="stageData" @refresh="refresh" @error="error = $event" />
            <ScriptStage v-else-if="currentStage === 4" ref="stageRef" :project-id="projectId" :state="stageData" :episode-id="currentEpisodeId" :episodes="episodes" @refresh="refresh" @error="error = $event" @select-episode="selectEpisode" />
            <AssetsStage v-else-if="currentStage === 5" ref="stageRef" :project-id="projectId" :state="stageData" @refresh="refresh" @error="error = $event" />
            <StoryboardStage v-else-if="currentStage === 6" ref="stageRef" :project-id="projectId" :state="stageData" :episode-id="currentEpisodeId" :episodes="episodes" @refresh="refresh" @error="error = $event" @select-episode="selectEpisode" />
            <ImagesStage v-else-if="currentStage === 7" ref="stageRef" :project-id="projectId" :episode-id="currentEpisodeId" @select-episode="selectEpisode" />
            <ReadyStage v-else-if="currentStage === 8" ref="stageRef" :project-id="projectId" :episode-id="currentEpisodeId" :episodes="episodes" @refresh="refresh" @error="error = $event" @select-episode="selectEpisode" />
          </div>

          <footer class="stage-footer">
            <button class="btn secondary" :disabled="currentStage === 1 || busy" @click="openStage(currentStage - 1)"><SvgIcon name="back" :size="16" />上一步</button>
            <div class="approval-actions">
              <button v-if="activeState?.content && Object.keys(activeState.content).length" class="text-action" :disabled="busy" @click="reject">退回修改</button>
              <button class="btn primary approve-button" :disabled="busy || !activeState" @click="approve"><SvgIcon name="check" :size="17" />{{ busy ? '正在提交…' : activeState?.status === 'APPROVED' ? '重新审批并继续' : currentStage === TOTAL_API_STAGES ? '审批并完成制作准备' : '审批并进入下一阶段' }}</button>
            </div>
            <button v-if="nextStageTarget()" class="btn secondary next-button" :disabled="busy" @click="openStage(nextStageTarget())">{{ nextStageLabel }}<SvgIcon name="arrow" :size="16" /></button>
            <span v-else class="next-hint">已到最后一步</span>
          </footer>
        </template>
      </main>
    </div>

    <div v-if="queueOpen" class="queue-drawer-mask" @click.self="queueOpen = false"><aside class="queue-drawer"><div class="drawer-heading"><span>项目实时任务</span><button class="icon-btn" @click="queueOpen = false">×</button></div><QueueView :project-id="projectId" @active-change="activeCount = $event" /></aside></div>
  </div>
</template>

<style scoped>
.workspace-shell{min-height:100vh;background:var(--page)}.workspace-topbar{height:68px;background:var(--surface);border-bottom:1px solid var(--border);display:flex;align-items:center;justify-content:space-between;padding:0 26px;position:sticky;top:0;z-index:8}.workspace-project{display:flex;align-items:center;gap:12px}.back-button{border:1px solid var(--border);background:var(--surface)}.workspace-project span{display:block;font-size:10px;color:var(--text-tertiary);margin-bottom:2px}.workspace-project h1{font-size:15px;margin:0}.topbar-right{display:flex;align-items:center;gap:14px}.episode-context{font-size:12px;color:var(--text-secondary)}.autopilot-button,.gate-button,.queue-button{display:flex;align-items:center;gap:7px;background:var(--surface);border:1px solid var(--border);color:var(--text);padding:8px 12px;font-size:12px}.autopilot-button{border-color:#d1d6f2;color:var(--accent);background:#f7f8ff}.autopilot-button:hover{background:#eef0fc;border-color:#b8c0ec}.autopilot-button.active{background:var(--accent);color:white;border-color:var(--accent)}.autopilot-button.active b{background:rgba(255,255,255,.22);color:white}.autopilot-button.running:not(.active){box-shadow:0 0 0 2px rgba(98,106,197,.18)}.autopilot-button b,.gate-button b,.queue-button b{display:inline-flex;align-items:center;justify-content:center;background:var(--accent);color:white;border-radius:99px;min-width:18px;height:18px;padding:0 6px;font-size:10px}.gate-button.dim{border-color:#e6c9a4;color:#8b5b18}.workspace-body{display:grid;grid-template-columns:250px minmax(0,1fr);min-height:calc(100vh - 68px)}.stage-sidebar{position:sticky;top:68px;height:calc(100vh - 68px);background:#fbfbfc;border-right:1px solid var(--border);padding:22px 12px;display:flex;flex-direction:column;overflow:auto}.sidebar-caption{font-size:11px;color:var(--text-secondary);padding:0 10px 14px;display:flex;justify-content:space-between}.sidebar-caption span{font-size:9px;letter-spacing:1.3px;color:var(--text-tertiary)}.stage-sidebar nav{display:flex;flex-direction:column;gap:6px}.step-group{border-radius:10px}.step-head{display:flex;align-items:center;gap:10px;width:100%;padding:10px;background:transparent;color:var(--text);text-align:left;border-radius:10px}.step-head:hover{background:#f0f1f5}.step-head.current{background:var(--accent-soft)}.step-number{display:grid;place-items:center;width:26px;height:26px;flex-shrink:0;font-size:11px;font-weight:700;border-radius:8px;background:#eceff5;color:var(--text-secondary)}.step-head.current .step-number{background:var(--accent);color:white}.step-label strong,.step-label small{display:block}.step-label strong{font-size:12.5px;font-weight:650}.step-head.current .step-label strong{color:var(--accent)}.step-label small{font-size:10px;color:var(--text-tertiary);margin-top:2px}.step-state{margin-left:auto;display:flex;align-items:center;gap:5px;font-size:10px;color:var(--text-tertiary)}.revise-dot{width:6px;height:6px;background:#d88a27;border-radius:50%}.step-stages{display:flex;flex-direction:column;gap:3px;margin:2px 0 6px;padding-left:13px;border-left:1px solid var(--border)}.stage-nav-item{position:relative;display:flex;align-items:center;gap:9px;width:100%;padding:8px 8px;background:transparent;color:var(--text-secondary);text-align:left;border-radius:8px}.stage-nav-item:hover:not(.locked){background:#f0f1f5}.stage-nav-item.active{background:var(--accent-soft);color:var(--accent)}.stage-nav-item.locked{opacity:.55}.stage-number{display:grid;place-items:center;width:24px;height:24px;flex-shrink:0;font-size:9.5px;font-weight:650;border:1px solid var(--border);border-radius:7px;background:var(--surface)}.active .stage-number{border-color:#ccd2fa}.stage-label{min-width:0}.stage-label strong,.stage-label small{display:block}.stage-label strong{font-size:11.5px;font-weight:600}.stage-label small{font-size:9.5px;color:var(--text-tertiary);margin-top:2px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.active .stage-label small{color:#737dc1}.optional-tag{position:absolute;right:7px;top:7px;font-size:8.5px;font-style:normal;padding:1px 5px;border-radius:99px;background:#eef0f4;color:var(--text-tertiary)}.workflow-note{margin-top:auto;border-top:1px solid var(--border);padding:16px 9px 0;display:flex;flex-wrap:wrap;align-items:flex-start;gap:8px;color:var(--text-tertiary)}.workflow-note p{font-size:10px;line-height:1.6;margin:0;flex:1}.note-link{background:transparent;color:var(--accent);padding:0;font-size:10px;width:100%;text-align:left}.workspace-main{min-width:0;padding:28px clamp(20px,3vw,42px) 0;max-width:1500px;width:100%;margin:0 auto}.stage-heading{display:flex;justify-content:space-between;align-items:flex-start;margin-bottom:18px}.stage-heading p{font-size:10px;letter-spacing:1.5px;color:var(--accent);font-weight:700;margin:0 0 7px}.stage-heading h2{font-size:26px;margin:0 0 7px;letter-spacing:-.4px}.stage-heading>div>span{font-size:13px;color:var(--text-secondary);display:block;max-width:760px;line-height:1.6}.stage-hint{display:block;margin-top:7px;font-size:11px;color:var(--text-tertiary)}.stage-state{text-align:right;flex-shrink:0}.status-chip{display:inline-block;padding:5px 10px;background:#eef0f4;color:#667085;border-radius:99px;font-size:11px}.status-chip.approved{background:#e9f6ee;color:#21734d}.status-chip.review_required{background:#eeefff;color:#575fb0}.status-chip.needs_revision,.status-chip.failed{background:#fff0e7;color:#a75c22}.status-chip.ai_generating{background:#edf0ff;color:#5363bb}.stage-state small{display:block;color:var(--text-tertiary);font-size:10px;margin-top:7px}.gate-panel{background:var(--surface);border:1px solid var(--border);border-radius:12px;padding:18px 20px;margin-bottom:16px}.gate-heading{display:flex;justify-content:space-between;align-items:flex-start;gap:16px}.gate-heading h3{margin:0 0 5px;font-size:15px}.gate-heading p{margin:0;font-size:12px;color:var(--text-secondary);line-height:1.6}.gate-heading .icon-btn{background:transparent}.gate-warning{margin:12px 0 0;padding:9px 11px;background:#fff7e9;border:1px solid #eddfc3;color:#8b5b18;border-radius:8px;font-size:11.5px}.gate-grid{display:grid;grid-template-columns:1.35fr 1fr;gap:22px;margin-top:16px}.gate-column h4{margin:0 0 10px;font-size:12.5px;display:flex;align-items:center;gap:7px}.gate-column h4 span{background:#eef0f4;color:var(--text-secondary);border-radius:99px;padding:1px 7px;font-size:10px}.gate-column ul{list-style:none;margin:0;padding:0;display:flex;flex-direction:column;gap:9px}.gate-column li{display:flex;gap:8px;font-size:11.5px;line-height:1.65;color:var(--text-secondary)}.gate-column li strong{color:var(--text);flex-shrink:0;font-weight:650}.retained li{color:#5d6779}.retained li svg{color:#b3853c;flex-shrink:0;margin-top:3px}.workspace-alert{display:flex;align-items:center;gap:8px;padding:11px 14px;border-radius:9px;margin-bottom:14px;font-size:12px;line-height:1.6}.workspace-alert button{margin-left:auto;background:transparent;color:inherit;padding:0 3px}.error-alert{background:#fff0ef;color:#a23b35;border:1px solid #f0d0cc}.notice-alert{background:#edf8f2;color:#236a47;border:1px solid #cde6d9}.warning-alert{background:#fff7e9;color:#8b5b18;border:1px solid #eddfc3}.stage-content{transition:opacity .15s;min-height:360px}.stage-content.refreshing{opacity:.55;pointer-events:none}.stage-footer{display:grid;grid-template-columns:1fr auto 1fr;align-items:center;gap:16px;border-top:1px solid var(--border);padding:20px 0 26px;margin-top:26px}.stage-footer>.btn{display:flex;align-items:center;gap:7px;justify-self:start}.approval-actions{display:flex;align-items:center;gap:14px}.text-action{background:transparent;color:var(--text-secondary);padding:8px;font-size:12px}.approve-button{display:flex;align-items:center;gap:7px}.stage-footer .next-button{justify-self:end}.next-hint{justify-self:end;font-size:11px;color:var(--text-tertiary)}.workspace-loading{padding:140px 0;text-align:center;color:var(--text-secondary)}.queue-drawer-mask{position:fixed;inset:0;background:rgba(28,32,42,.28);z-index:30;display:flex;justify-content:flex-end}.queue-drawer{width:min(620px,100%);height:100%;overflow:auto;background:var(--page);padding:0 24px 30px;box-shadow:-10px 0 35px rgba(30,38,55,.12)}.drawer-heading{height:65px;display:flex;justify-content:space-between;align-items:center;border-bottom:1px solid var(--border);margin-bottom:24px;font-size:13px;font-weight:600}.mobile-stage-select{display:none}@media(max-width:1100px){.gate-grid{grid-template-columns:1fr}}@media(max-width:950px){.workspace-body{grid-template-columns:208px minmax(0,1fr)}.stage-sidebar{padding:18px 8px}.workspace-main{padding:24px 20px 0}.stage-footer{grid-template-columns:auto 1fr}.approval-actions{justify-self:end}.next-button,.next-hint{display:none!important}}@media(max-width:700px){.workspace-topbar{height:60px;padding:0 14px}.autopilot-button span,.gate-button span{display:none}.workspace-body{display:block}.stage-sidebar{display:none}.mobile-stage-select{display:block;padding:10px 14px;background:var(--surface);border-bottom:1px solid var(--border)}.mobile-stage-select>button{width:100%;display:flex;justify-content:space-between;background:transparent;color:var(--text);padding:7px}.stage-sidebar.open{display:flex;position:relative;top:0;height:auto;border-bottom:1px solid var(--border)}.workflow-note{display:none}.workspace-main{padding:20px 14px 0}.stage-heading h2{font-size:22px}.stage-heading{gap:12px}.stage-heading>div>span{font-size:12px}.stage-footer{display:flex;justify-content:space-between;gap:8px}.stage-footer>.btn{font-size:0;padding:11px}.approval-actions{gap:5px}.approve-button{font-size:11px;padding:10px 12px}.text-action{display:none}.queue-button span{display:none}.episode-context{display:none}}
</style>

<style scoped>
.queue-drawer :deep(.queue-tabs){border-color:var(--border)}
.queue-drawer :deep(.queue-tabs button){color:var(--text-secondary)}
.queue-drawer :deep(.queue-tabs button.selected){color:var(--accent);background:var(--accent-soft);border-bottom-color:var(--accent)}
.queue-drawer :deep(.queue-tabs button span){color:var(--accent)}
.queue-drawer :deep(.job-card){background:var(--surface);border-color:var(--border)}
.queue-drawer :deep(.job-type){color:var(--accent);background:var(--accent-soft)}
.queue-drawer :deep(.job-status){color:var(--text-secondary)}
.queue-drawer :deep(.job-status.completed){color:#27845a}
.queue-drawer :deep(.job-status.failed){color:#b3443e}
.queue-drawer :deep(.live-summary){color:var(--accent);background:var(--accent-soft);border-color:#dfe3fa}
</style>
