<script setup>
/**
 * 分镜制作（后端 stage 6）= 「步骤 1 · 分镜镜头」→「步骤 2 · 角色配音」两个有序子步骤。
 *
 * 为什么拆成两个子步骤：过去整集配音工作台（EpisodeVoicePanel）与单镜配音面板
 * （ShotVoicePanel）直接和镜头编辑并排堆在同一屏——没有分镜时作者先被上千行的
 * 配音工作台挡住，看不到「生成 AI 分镜」这个唯一正确动作；有分镜时又要在一屏里
 * 分辨「哪块在改画面、哪块在生成音频」。这里按真实制作顺序拆开，并把两个子步骤
 * 之间的全部状态判定交给 storyboardWorkspace.js 的纯函数（口径由契约测试钉死）：
 *   - 子步骤落点      → resolveStoryboardTab（0 镜强制回步骤 1）
 *   - 镜头配音徽章    → buildShotVoiceLinkMap + normalizeShotVoiceLink
 *   - 顶部进度徽章    → summarizeStoryboardVoiceProgress
 *   - 未保存防呆      → isShotDraftDirty（按镜头分键的基线快照，切镜头不丢脏状态）
 *   - 反跳目标校验    → resolveVoiceJumpTarget
 */
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue';
import { api } from '../../services/api';
import SvgIcon from '../SvgIcon.vue';
import ShotVoicePanel from '../ShotVoicePanel.vue';
import EpisodeVoicePanel from '../EpisodeVoicePanel.vue';
import {
  STORYBOARD_TABS,
  buildShotVoiceLinkMap,
  isShotDraftDirty,
  normalizeShotVoiceLink,
  resolveStoryboardTab,
  resolveVoiceJumpTarget,
  summarizeStoryboardVoiceProgress,
} from './storyboardWorkspace.js';

const props = defineProps({ projectId: String, state: Object, episodeId: String, episodes: Array });
const emit = defineEmits(['refresh', 'error', 'select-episode']);

/**
 * 子步骤持久化键前缀：完整键为 ``manhua:storyboard-tab:<episodeId>``，
 * 按剧集分键，切集后再回来（或刷新页面）仍停在上次停留的子步骤。
 */
const SESSION_PREFIX = 'manhua:storyboard-tab:';

/** 与错误区分开的正向提示（例如「已先保存再进入步骤 2」），避免静默切换。 */
const notice = ref('');
const episode = ref(null);
const shots = ref([]);
const selectedId = ref('');
const busy = ref(false);
const saving = ref(false);
const links = ref([]);
const quality = ref(null);
let episodeRequestSeq = 0;
let voiceRequestSeq = 0;
let voicePollTimer = null;
let voicePollInFlight = false;

/** 当前子步骤：'shots' | 'voices'。默认步骤 1，加载完成后由 resolveStoryboardTab 定最终落点。 */
const activeTab = ref('shots');
/** 整集配音总览（GET /episodes/{id}/voices 原样 payload）；请求失败时为 null，绝不伪造「0 已配音」。 */
const episodeVoiceData = ref(null);
/** 配音总览失败原因（非阻塞降级：只影响徽章与关联卡文案，不影响分镜编辑）。 */
const voiceLoadError = ref('');
/**
 * 每个镜头的「服务器已知状态」快照，按 shot.id 分键。
 *
 * 为什么必须按镜头分键、而不是只记当前镜头一份基线：作者改完镜头 A 的对白
 * 再点开镜头 B 时，单份基线会被 B 覆盖，A 的改动从此判不出「未保存」；等切回
 * A 又会把已编辑内容当成新基线——防呆被一次普通的镜头切换悄悄绕过，步骤 2
 * 就会拿旧台词生成配音。分键快照只在镜头数据从服务器重取时整体重建。
 */
const baselines = ref({});

/** 从步骤 1 跳到步骤 2 时定位的镜头 id（交给 EpisodeVoicePanel 高亮 + 滚动）。 */
const voiceFocusShotId = ref('');
/** 步骤 2 右侧单镜精调抽屉里正在编辑的镜头（null = 抽屉关闭）。 */
const voiceDrawerShot = ref(null);
const voicePanelRef = ref(null);

const selected = computed(() => shots.value.find((s) => s.id === selectedId.value));
/** 当前镜头是否有未保存的手工修改（跳步骤 2 前必须先保存，避免用旧台词生成配音）。 */
const selectedDirty = computed(
  () => !!selected.value && isShotDraftDirty(baselines.value[selected.value.id] || null, selected.value)
);
/** 全部「改过但未保存」的镜头 id：离开步骤 1 / 审批时必须一并落库，不能只救当前选中那条。 */
const dirtyShotIds = computed(() =>
  shots.value
    .filter((s) => s?.id && isShotDraftDirty(baselines.value[s.id] || null, s))
    .map((s) => s.id)
);
const dirtyShotIdSet = computed(() => new Set(dirtyShotIds.value));
/** 除当前选中镜头外，本集还有多少个镜头处于未保存状态（用于多镜提示文案）。 */
const otherDirtyCount = computed(() =>
  dirtyShotIds.value.filter((id) => id !== selectedId.value).length
);

const voiceLinkMap = computed(() => buildShotVoiceLinkMap(episodeVoiceData.value));
const voiceProgress = computed(() => summarizeStoryboardVoiceProgress(shots.value, episodeVoiceData.value));
/** 配音总览是否真的加载成功（false 时关联卡必须如实说「暂不可用」而不是「未配音」）。 */
const voiceDataReady = computed(() => voiceProgress.value.voiceDataLoaded);

/** 单镜关联信息：总览里缺这一镜时按镜头自身字段兜底（只兜字段，不猜配音结论）。 */
function linkFor(shot) {
  if (!shot) return normalizeShotVoiceLink(null);
  return voiceLinkMap.value[shot.id] || normalizeShotVoiceLink(shot);
}

/**
 * 写入一条正向提示；传空串即清除。
 * 之所以单独包一层：切换子步骤时的「已先保存」必须是**可见反馈**（不让保存静默发生），
 * 同时清空提示只走同一个入口，避免散落多处 ``notice.value = ...`` 互相覆盖。
 */
function emitNotice(message) {
  notice.value = typeof message === 'string' ? message : '';
}

/** 与 number 输入框一致的口径展示数值（12.0 → 12，12.34 → 12.34）；未知一律「—」，不写 0 冒充。 */
function fmt(value) {
  if (value === null || value === undefined || value === '' || !Number.isFinite(Number(value))) return '—';
  return String(Math.round(Number(value) * 100) / 100);
}

/** 带单位的时长格式化：未知一律只显示「—」，绝不拼出「— 秒」。 */
function fmtSeconds(value) {
  const text = fmt(value);
  return text === '—' ? '—' : `${text} 秒`;
}

/** sessionStorage 容错读写：无痕模式 / 禁用存储 / 老浏览器一律安全降级。 */
function readPersistedTab(episodeId) {
  if (!episodeId) return '';
  try {
    return sessionStorage.getItem(SESSION_PREFIX + episodeId) || '';
  } catch {
    return '';
  }
}
function persistTab(episodeId, tabKey) {
  if (!episodeId) return;
  try {
    sessionStorage.setItem(SESSION_PREFIX + episodeId, tabKey);
  } catch {
    /* 存储不可用：只丢失「刷新后停在同一子步骤」的体验，功能不受影响 */
  }
}

/** 镜头数据从服务器（重）取回后，整体重建全部基线快照（与 shots 赋值保持同步、不可拆散）。 */
function snapshotBaselines() {
  const map = {};
  for (const shot of shots.value) {
    if (shot?.id) map[shot.id] = JSON.parse(JSON.stringify(shot));
  }
  baselines.value = map;
}

function stopVoicePoll() {
  if (voicePollTimer !== null) {
    clearInterval(voicePollTimer);
    voicePollTimer = null;
  }
}

/**
 * 步骤 1 只读配音轮询：仅当停留在步骤 1 且存在进行中配音任务（activeJobCount > 0）时运行。
 * 只调用 loadVoiceData() 刷新配音总览，绝不触碰 shots / baselines，避免覆盖步骤 1 未保存草稿。
 */
function syncVoicePoll() {
  const shouldPoll =
    activeTab.value === 'shots' &&
    Boolean(props.episodeId) &&
    voiceProgress.value.activeJobCount > 0;
  if (!shouldPoll) {
    stopVoicePoll();
    return;
  }
  if (voicePollTimer !== null) return;
  voicePollTimer = setInterval(async () => {
    if (
      activeTab.value !== 'shots' ||
      !props.episodeId ||
      voiceProgress.value.activeJobCount <= 0
    ) {
      stopVoicePoll();
      return;
    }
    if (voicePollInFlight) return;
    voicePollInFlight = true;
    try {
      await loadVoiceData();
    } finally {
      voicePollInFlight = false;
    }
  }, 2500);
}

/** 切集或 episodeId 清空时彻底复位旧剧集残留状态（含子步骤回落步骤 1 与停止轮询）。 */
function resetEpisodeState() {
  stopVoicePoll();
  episodeRequestSeq += 1;
  voiceRequestSeq += 1;
  episode.value = null;
  shots.value = [];
  selectedId.value = '';
  links.value = [];
  baselines.value = {};
  episodeVoiceData.value = null;
  voiceLoadError.value = '';
  quality.value = null;
  voiceDrawerShot.value = null;
  voiceFocusShotId.value = '';
  notice.value = '';
  activeTab.value = 'shots';
}

async function loadLinks() {
  const shotId = selectedId.value;
  if (!shotId) {
    links.value = [];
    return;
  }
  try {
    const data = await api.getShotLinks(shotId);
    if (shotId !== selectedId.value) return;
    links.value = data;
  } catch (e) {
    if (shotId !== selectedId.value) return;
    links.value = [];
    emit('error', e.message);
  }
}

/**
 * 配音总览加载：**失败不抛出**，只记录原因。
 * 步骤 1 的分镜编辑绝不能被配音接口的偶发失败拖垮（验收标准 5）。
 */
async function loadVoiceData() {
  const episodeId = props.episodeId;
  const seq = ++voiceRequestSeq;
  if (!episodeId) {
    episodeVoiceData.value = null;
    voiceLoadError.value = '';
    return;
  }
  try {
    const payload = await api.episodeVoices(episodeId);
    if (episodeId !== props.episodeId || seq !== voiceRequestSeq) return; // 加载期间切集或已有更新请求：丢弃过期响应
    episodeVoiceData.value = payload || null;
    voiceLoadError.value = '';
  } catch (e) {
    if (episodeId !== props.episodeId || seq !== voiceRequestSeq) return;
    episodeVoiceData.value = null;
    voiceLoadError.value = e?.message || '配音状态读取失败';
  }
}

async function load() {
  if (!props.episodeId) {
    resetEpisodeState();
    return;
  }
  const episodeId = props.episodeId;
  const seq = ++episodeRequestSeq;
  try {
    const data = await api.getEpisode(episodeId);
    if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
    episode.value = data;
    shots.value = Array.isArray(data?.shots) ? data.shots : [];
    snapshotBaselines();
    if (!selectedId.value || !shots.value.some((s) => s.id === selectedId.value)) {
      selectedId.value = shots.value[0]?.id || '';
    }
    // 落点：0 镜必然回到步骤 1；否则恢复持久化的合法子步骤（未知枚举安全回退）
    activeTab.value = resolveStoryboardTab({
      persistedTab: readPersistedTab(episodeId),
      shotCount: shots.value.length,
    });
    persistTab(episodeId, activeTab.value);
    await loadLinks();
  } catch (e) {
    if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
    emit('error', e.message);
  }
  if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
  // 配音总览独立加载：失败只降级文案，不阻塞上面的分镜数据
  await loadVoiceData();
}

/** 配音同步会写回 ``Shot.duration``：重取镜头后让左侧列表、徽章与右侧表单同步回显。 */
async function reloadShots({ notifyParent = true } = {}) {
  if (!props.episodeId) return;
  const episodeId = props.episodeId;
  const seq = ++episodeRequestSeq;
  try {
    const fresh = await api.getEpisode(episodeId);
    if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
    episode.value = fresh;
    shots.value = Array.isArray(fresh?.shots) ? fresh.shots : [];
    // 步骤 2 里的时长同步属于服务端写入：镜头数据即新基线，不能被误判成「未保存修改」
    snapshotBaselines();
    if (!shots.value.some((s) => s.id === selectedId.value)) {
      selectedId.value = shots.value[0]?.id || '';
    }
  } catch (e) {
    if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
    emit('error', e.message);
  }
  if (episodeId !== props.episodeId || seq !== episodeRequestSeq) return;
  await loadVoiceData();
  if (notifyParent) emit('refresh');
}

/**
 * 保存分镜草稿。返回 true 表示可以安全离开步骤 1 / 继续审批。
 *
 * 语义（与 WorkspaceView 底部「审批并进入下一阶段」的契约）：
 *   - 步骤 2 没有分镜草稿可写：直接安全返回，不抛出、不阻断审批；
 *   - 步骤 1 但本集还没有镜头：同样没有可保存内容，安全返回（与旧版行为一致）；
 *   - 正常路径把「当前镜头 + 其它改过未保存的镜头」一并写库：审批通过后
 *     WorkspaceView 会整体刷新，任何只留在内存里的改动都会被静默丢弃，
 *     所以审批入口必须落库全部脏镜头，而不是只保存当前选中的那一条；
 *   - 写库失败必须向上抛出：WorkspaceView 依赖抛出中止审批，绝不静默放行。
 */
async function save() {
  if (activeTab.value !== 'shots') return true;
  if (!selected.value && !dirtyShotIds.value.length) return true;
  saving.value = true;
  try {
    const ids = new Set(dirtyShotIds.value);
    // 有脏镜头时仅写回真正改过的镜头（避免把未改动的当前镜头误标为 production_outdated）；
    // 全都干净时仍允许保存当前镜头（与按钮/审批旧契约一致）。
    if (!ids.size && selected.value?.id) ids.add(selected.value.id);
    for (const id of ids) {
      const shot = shots.value.find((s) => s.id === id);
      if (shot) {
        await api.updateShotProduction(id, shot);
        baselines.value = { ...baselines.value, [id]: JSON.parse(JSON.stringify(shot)) };
      }
    }
    await reloadShots();
    return true;
  } catch (e) {
    emit('error', e.message);
    throw e;
  } finally {
    saving.value = false;
  }
}

/**
 * 切子步骤。离开步骤 1 前只要存在未保存镜头（不止当前选中那条）就先自动保存：
 * 配音用的是 ``dialogue``，带着旧台词切到步骤 2 会生成与界面不符的音频。
 */
async function goTab(tabKey) {
  const target = STORYBOARD_TABS.some((tab) => tab.key === tabKey) ? tabKey : 'shots';
  const prevTab = activeTab.value;
  if (target === prevTab) return true;
  if (saving.value) return false;
  const startEpisodeId = props.episodeId;
  if (prevTab === 'shots' && dirtyShotIds.value.length) {
    const count = dirtyShotIds.value.length;
    try {
      // 自动保存必须可被感知：作者点「下一步」时应知道台词刚被写入，而不是悄悄换页
      emitNotice(`已先保存 ${count} 个镜头的未保存修改，再进入步骤 2 配音。`);
      await save();
    } catch {
      emitNotice('');
      return false; // 保存失败：留在步骤 1，错误已通过 emit('error') 透出
    }
    if (props.episodeId !== startEpisodeId) return false;
  }
  if (target === 'shots') voiceDrawerShot.value = null;
  activeTab.value = target;
  persistTab(props.episodeId, target);
  // 从步骤 2 切回步骤 1 时，异步配音任务可能在后台轮询完成、取消或重试而未再次触发 refresh：
  // 静默重拉镜头与配音总览（不向上 emit('refresh') 避免外层闪烁），立刻同步最新时长、徽章与顶部进度。
  if (prevTab === 'voices' && target === 'shots') {
    await reloadShots({ notifyParent: false });
  }
  // 等 EpisodeVoicePanel 挂载完成：随后可能要用 voicePanelRef 刷新字幕/配音状态
  if (target === 'voices') await nextTick();
  return true;
}

/** 步骤 1 → 步骤 2：带上要处理的镜头（EpisodeVoicePanel 会高亮并滚动到它）。 */
async function jumpToVoice(shotId, { openDetail = false } = {}) {
  const target = resolveVoiceJumpTarget(shots.value, shotId);
  if (!target) {
    emit('error', '目标镜头已不存在，请重新选择镜头后再试。');
    return;
  }
  voiceFocusShotId.value = target;
  const ok = await goTab('voices');
  if (!ok) return; // 自动保存失败：留在步骤 1，不带着旧台词进配音
  // 抽屉必须在切换成功、镜头数据为最新之后再打开（save 可能刚改写过 dialogue）
  if (openDetail) openVoiceDrawer(target);
}

/** 步骤 2 → 步骤 1：先校验目标镜头并预选中再切换，避免切回瞬间闪现旧镜头。 */
async function jumpToShot(shotId) {
  const target = resolveVoiceJumpTarget(shots.value, shotId);
  if (!target) {
    emit('error', '目标镜头已不存在，请重新选择镜头后再试。');
    return;
  }
  voiceDrawerShot.value = null;
  selectedId.value = target;
  const ok = await goTab('shots');
  if (!ok) return;
  const refreshed = resolveVoiceJumpTarget(shots.value, target);
  if (refreshed) selectedId.value = refreshed;
  await nextTick();
}

/** 按钮点击触发保存：错误已通过 emit('error') 透出，不产生未捕获 Promise 拒绝。 */
async function saveFromButton() {
  if (saving.value) return;
  try {
    await save();
  } catch {
    /* 错误已由 save() 经 emit('error') 通知外层 */
  }
}

/**
 * 打开步骤 2 的单镜精调抽屉（台词微调 / 角色默认音色 / 单镜时长同步）。
 *
 * ``EpisodeVoicePanel`` 的 ``open-shot-detail`` 事件下发的是整条镜头对象（见其
 * ``emit('open-shot-detail', shot)``），这里同时兼容镜头 id 字符串与对象两种载荷，
 * 避免把对象直接塞进 URL 式的 id 校验里导致「目标镜头已不存在」的误报。
 */
function openVoiceDrawer(shotPayload) {
  const rawId = shotPayload && typeof shotPayload === 'object' ? shotPayload.shot_id ?? shotPayload.id : shotPayload;
  const target = resolveVoiceJumpTarget(shots.value, rawId ? String(rawId) : '');
  if (!target) {
    emit('error', '目标镜头已不存在，请重新选择镜头后再试。');
    return;
  }
  const shot = shots.value.find((s) => s.id === target);
  voiceDrawerShot.value = {
    shot_id: target,
    shot_index: Number(shot?.shot_index) || 0,
    dialogue: shot?.dialogue || '',
    // T18：把已加载的镜头对象一起带进抽屉。面板虽然有自举兜底（读接口下发
    // project_id / lines / sfx_tags），但父级已有的数据能立刻渲染，避免打开
    // 抽屉的一瞬间闪一个「只读」空态。
    shot: shot || null,
  };
}

/** 抽屉打开时的完整上下文：项目 / 剧集 / 镜头对象 / 整集分镜（全部真实数据）。 */
const drawerShot = computed(() => voiceDrawerShot.value?.shot || null);
const drawerEpisode = computed(() => episode.value || null);

function closeVoiceDrawer() {
  voiceDrawerShot.value = null;
}

/** 步骤 2 里任何改动镜头/配音的操作完成后：刷新镜头与配音总览，切回步骤 1 时徽章与时长同步。 */
async function onVoiceMutated() {
  await reloadShots();
}

async function onDrawerVoiceMutated() {
  await reloadShots();
  if (voiceDrawerShot.value) {
    const refreshed = shots.value.find((s) => s.id === voiceDrawerShot.value.shot_id);
    if (refreshed) {
      voiceDrawerShot.value = {
        shot_id: refreshed.id,
        shot_index: Number(refreshed.shot_index) || 0,
        dialogue: refreshed.dialogue || '',
      };
    } else {
      // 镜头被删/切集：立即关掉抽屉，避免 ShotVoicePanel 拿着失效 shotId 反复请求报错
      voiceDrawerShot.value = null;
      emit('error', '该镜头已不存在，已关闭单镜配音面板。');
    }
  }
  try {
    await voicePanelRef.value?.load?.(true);
    await voicePanelRef.value?.loadMissing?.(true);
  } catch (e) {
    emit('error', e.message);
  }
}

/** 步骤 2 顶部「刷新配音状态」：同步刷新父级镜头/配音总览与当前可见的 EpisodeVoicePanel。 */
async function refreshVoiceStatus() {
  await reloadShots({ notifyParent: false });
  try {
    await voicePanelRef.value?.load?.();
    await voicePanelRef.value?.loadMissing?.(true);
  } catch (e) {
    emit('error', e.message);
  }
}

async function generate() {
  busy.value = true;
  try {
    await api.generateStage(props.projectId, 6, props.episodeId);
    selectedId.value = '';
    await load();
    emit('refresh');
  } catch (e) {
    emit('error', e.message);
  } finally {
    busy.value = false;
  }
}

async function duplicate() {
  if (!selected.value) return;
  if (dirtyShotIds.value.length) {
    try {
      await save();
    } catch {
      return;
    }
  }
  if (!selected.value) return;
  try {
    await api.duplicateShot(selected.value.id);
    await load();
  } catch (e) {
    emit('error', e.message);
  }
}

async function move(direction) {
  const index = shots.value.findIndex((s) => s.id === selectedId.value);
  const target = index + direction;
  if (index < 0 || target < 0 || target >= shots.value.length) return;
  if (dirtyShotIds.value.length) {
    try {
      await save();
    } catch {
      return;
    }
  }
  const freshIndex = shots.value.findIndex((s) => s.id === selectedId.value);
  const freshTarget = freshIndex + direction;
  if (freshIndex < 0 || freshTarget < 0 || freshTarget >= shots.value.length) return;
  const ids = shots.value.map((s) => s.id);
  [ids[freshIndex], ids[freshTarget]] = [ids[freshTarget], ids[freshIndex]];
  try {
    await api.reorderShots(props.episodeId, ids);
    await load();
  } catch (e) {
    emit('error', e.message);
  }
}

async function autoLink() {
  try {
    await api.linkEntities(props.episodeId);
    await loadLinks();
  } catch (e) {
    emit('error', e.message);
  }
}

async function checkQuality() {
  try {
    quality.value = await api.storyboardQuality(props.episodeId);
  } catch (e) {
    emit('error', e.message);
  }
}

function onEpisodeChange(event) {
  emit('select-episode', event.target.value);
}

watch(() => props.episodeId, () => {
  resetEpisodeState();
  load();
}, { immediate: true });
watch(
  [() => props.episodeId, activeTab, () => voiceProgress.value.activeJobCount],
  () => {
    syncVoicePoll();
  },
  { immediate: true }
);
onBeforeUnmount(() => {
  stopVoicePoll();
});
// 注意：这里绝不重建基线快照。基线只在镜头数据从服务器重取时更新；
// 若切镜头就重置，镜头 A 的未保存改动会被悄悄「洗白」成已保存（防呆失效）。
watch(selectedId, () => {
  loadLinks();
});

defineExpose({ save });
</script>
<template>
  <div class="storyboard-stage">
    <!-- 顶部共享工具栏：全阶段唯一的剧集选择器 + 按子步骤切换的动作区 -->
    <div class="storyboard-toolbar">
      <select :value="episodeId" @change="onEpisodeChange">
        <option v-for="e in episodes" :key="e.id" :value="e.id">第 {{ e.episode_number }} 集 · {{ e.title }}</option>
      </select>
      <div class="toolbar-actions">
        <template v-if="activeTab === 'shots'">
          <button class="btn secondary small" :disabled="!shots.length" @click="autoLink">重新关联资产</button>
          <button class="btn secondary small" :disabled="!shots.length" @click="checkQuality">分镜检查</button>
          <button class="btn primary small" :disabled="busy || !episodeId" @click="generate">
            <SvgIcon name="spark" :size="15" />{{ busy ? 'AI 分镜中…' : shots.length ? '重新生成分镜' : '从剧本生成分镜' }}
          </button>
        </template>
        <template v-else>
          <button class="btn secondary small" @click="goTab('shots')">← 返回步骤 1 · 编辑分镜</button>
          <button class="btn secondary small" :disabled="!episodeId" @click="refreshVoiceStatus">刷新配音状态</button>
        </template>
      </div>
    </div>

    <!-- 有序双子步骤切换栏：顺序即真实制作顺序（先分镜镜头，后角色配音） -->
    <nav class="storyboard-substeps" aria-label="分镜子步骤">
      <template v-for="(tab, index) in STORYBOARD_TABS" :key="tab.key">
        <span v-if="index > 0" class="substep-arrow" aria-hidden="true">→</span>
        <button
          type="button"
          class="substep-chip"
          :class="{ active: activeTab === tab.key }"
          :aria-current="activeTab === tab.key ? 'step' : undefined"
          :disabled="saving && activeTab !== tab.key"
          @click="goTab(tab.key)"
        >
          <strong>{{ tab.label }}</strong>
          <small>{{ tab.short }}</small>
          <em>{{ tab.key === 'shots' ? voiceProgress.shotsTabBadge : voiceProgress.voicesTabBadge }}</em>
        </button>
      </template>
    </nav>

    <!-- 正向提示（如切换子步骤前自动保存）：与错误提示区分开，且可手动关闭不遮挡分镜编辑 -->
    <div v-if="notice" class="stage-notice" role="status">
      <span>{{ notice }}</span>
      <button type="button" class="notice-close" title="关闭提示" @click="emitNotice('')">×</button>
    </div>

    <div v-if="quality" class="quality-box">
      <strong>{{ quality.summary }}</strong>
      <span v-for="(issue, i) in quality.issues" :key="i">{{ issue.location }}：{{ issue.issue }}</span>
    </div>

    <!-- ========================= 步骤 1 · 分镜镜头 ========================= -->
    <template v-if="activeTab === 'shots'">
      <section v-if="!shots.length" class="empty-content">
        <SvgIcon name="grid" :size="29" />
        <h3>本集还没有分镜</h3>
        <p>已审批剧本会转换为镜头列表，每个镜头都可以独立编辑、排序和复制。分镜完成后即可进入步骤 2 配音。</p>
        <button class="btn primary" :disabled="busy || !episodeId" @click="generate">生成 AI 分镜</button>
      </section>
      <div v-else class="storyboard-workspace">
        <section class="shot-list">
          <div class="shot-list-head">
            <span>镜头列表</span>
            <strong>{{ voiceProgress.shotsTabBadge }}</strong>
          </div>
          <button
            v-for="shot in shots"
            :key="shot.id"
            :class="{ active: selectedId === shot.id }"
            class="shot-list-item"
            @click="selectedId = shot.id"
          >
            <span class="shot-index">{{ String(shot.shot_index).padStart(2, '0') }}</span>
            <span class="shot-list-main">
              <strong>{{ shot.scene || '未命名场景' }}</strong>
              <small>{{ shot.camera }} · {{ shot.duration }} 秒</small>
              <p>{{ shot.action }}</p>
              <span v-if="voiceDataReady" class="voice-badge" :data-tone="linkFor(shot).tone">{{ linkFor(shot).label }}</span>
              <span v-else class="voice-badge" data-tone="muted" title="配音总览暂不可用，稍后可刷新">配音状态未加载</span>
              <span v-if="dirtyShotIdSet.has(shot.id)" class="dirty-badge" title="有未保存修改，离开步骤 1 或审批时会自动保存">未保存</span>
            </span>
            <i v-if="shot.production_outdated" title="需要复核"></i>
          </button>
        </section>

        <section v-if="selected" class="shot-detail">
          <div class="detail-heading">
            <div><span>SHOT {{ String(selected.shot_index).padStart(2, '0') }}</span><h3>镜头详情</h3></div>
            <div>
              <button class="icon-btn" title="上移" :disabled="saving" @click="move(-1)">↑</button>
              <button class="icon-btn" title="下移" :disabled="saving" @click="move(1)">↓</button>
              <button class="btn secondary small" :disabled="saving" @click="duplicate">复制镜头</button>
            </div>
          </div>
          <div class="detail-form">
            <div class="form-grid">
              <label>场景描述<input v-model="selected.scene" /></label>
              <label>景别 / 角度<select v-model="selected.camera"><option>wide shot</option><option>medium shot</option><option>close-up</option><option>low angle</option><option>high angle</option></select></label>
            </div>
            <div class="form-grid">
              <label>预计时长（秒）<input v-model.number="selected.duration" type="number" /></label>
              <label>出场角色<input :value="(selected.characters || []).join('、')" @change="selected.characters = $event.target.value.split(/[、,，]/).filter(Boolean)" /></label>
            </div>
            <label>人物动作与画面<textarea v-model="selected.action"></textarea></label>
            <label>对白<textarea v-model="selected.dialogue"></textarea></label>
            <label>英文视觉提示词<textarea v-model="selected.visual_prompt" class="prompt-input"></textarea></label>
            <div class="reference-preview">
              <span>关联资产参考</span>
              <div v-if="!links.length" class="muted">暂无关联，请点击「重新关联资产」。</div>
              <div v-for="link in links" :key="link.id" class="reference-item">
                <img v-if="link.reference_asset_id" :src="api.assetFileUrl(link.reference_asset_id)" />
                <div>
                  <strong>{{ link.mention_text }} → {{ link.entity_name || '未关联' }}</strong>
                  <small>{{ link.entity_type === 'character' ? '角色' : '场景' }} · {{ link.status }}</small>
                </div>
              </div>
            </div>
            <div class="detail-actions">
              <span v-if="dirtyShotIds.length > 1 || (dirtyShotIds.length === 1 && !selectedDirty)">
                当前共有 {{ dirtyShotIds.length }} 个镜头有未保存修改，保存会一并写入并保留已有图像历史。
              </span>
              <span v-else>保存只修改当前镜头，并保留已有图像历史。</span>
              <button class="btn primary small" :disabled="saving" @click="saveFromButton">
                {{
                  saving
                    ? '保存中…'
                    : dirtyShotIds.length > 1 || (dirtyShotIds.length === 1 && !selectedDirty)
                      ? `保存全部改动（${dirtyShotIds.length} 镜）`
                      : '保存当前镜头'
                }}
              </button>
            </div>
          </div>

          <!-- 配音关联状态卡：只展示「这一镜的配音」真实事实与两个真实入口 -->
          <div class="voice-link-card">
            <div class="voice-link-head">
              <span>配音关联状态</span>
              <span v-if="voiceDataReady" class="voice-badge" :data-tone="linkFor(selected).tone">{{ linkFor(selected).label }}</span>
              <span v-else class="voice-badge" data-tone="muted">状态未加载</span>
            </div>
            <p v-if="voiceLoadError" class="voice-link-note warn">
              配音状态暂不可用，可稍后刷新（{{ voiceLoadError }}）。分镜编辑不受影响。
              <button type="button" class="link-retry-btn" @click="loadVoiceData">重试读取</button>
            </p>
            <dl class="voice-link-facts">
              <div><dt>角色 / 拟用音色</dt><dd>{{ voiceDataReady ? `${linkFor(selected).characterName || '未关联角色'} · ${linkFor(selected).recommendedVoice || '未配置音色'}` : '—' }}</dd></div>
              <div><dt>定稿配音版本</dt><dd>{{ voiceDataReady ? (linkFor(selected).selectedVersion !== null ? 'v' + linkFor(selected).selectedVersion : '未定稿') : '—' }}</dd></div>
              <div><dt>实测配音时长</dt><dd>{{ voiceDataReady ? fmtSeconds(linkFor(selected).voiceDuration) : '—' }}</dd></div>
              <div><dt>与镜头时长差值</dt><dd>{{ voiceDataReady ? fmtSeconds(linkFor(selected).durationDelta) : '—' }}</dd></div>
            </dl>
            <p v-if="voiceDataReady && linkFor(selected).status === 'running'" class="voice-link-note">
              配音任务进行中：{{ linkFor(selected).activeJobMessage || '正在后台合成，完成后将自动更新状态。' }}
            </p>
            <p v-else-if="voiceDataReady && linkFor(selected).status === 'failed' && linkFor(selected).lastJobError" class="voice-link-note warn">
              上次配音失败：{{ linkFor(selected).lastJobError }}
            </p>
            <p v-if="voiceDataReady && linkFor(selected).needsSync" class="voice-link-note warn">配音时长与镜头时长不一致，建议进入步骤 2 同步镜头时长。</p>
            <p v-else-if="voiceDataReady && linkFor(selected).hasDialogue === false" class="voice-link-note">本镜没有台词，无需配音。</p>
            <p v-if="selectedDirty && otherDirtyCount > 0" class="voice-link-note warn">
              当前镜头及另外 {{ otherDirtyCount }} 个镜头有未保存修改，前往配音将自动一并保存。
            </p>
            <p v-else-if="selectedDirty" class="voice-link-note warn">当前镜头有未保存修改，前往配音将自动先保存。</p>
            <p v-else-if="dirtyShotIds.length" class="voice-link-note warn">
              本集还有 {{ dirtyShotIds.length }} 个镜头有未保存修改，前往配音将自动一并保存。
            </p>
            <div class="voice-link-actions">
              <button class="btn secondary small" :disabled="saving" @click="jumpToVoice(selected.id, { openDetail: true })">步骤 2 单镜精调 / 设角色音色</button>
              <button class="btn primary small" :disabled="saving" @click="jumpToVoice(selected.id)">前往步骤 2 · 处理本镜配音 →</button>
            </div>
          </div>
        </section>
      </div>

      <div v-if="shots.length" class="substep-next-bar">
        <div>
          <strong>下一步：进入步骤 2 · 角色配音</strong>
          <span>{{ voiceProgress.nextStepHint }}</span>
          <span v-if="dirtyShotIds.length" class="substep-dirty-tip">
            当前有 {{ dirtyShotIds.length }} 个镜头未保存，点击前往步骤 2 将自动先保存再切换。
          </span>
        </div>
        <button class="btn primary small" :disabled="saving" @click="goTab('voices')">
          {{ saving ? '正在保存…' : '下一步：前往步骤 2 · 角色配音 →' }}
        </button>
      </div>
    </template>

    <!-- ========================= 步骤 2 · 角色配音 ========================= -->
    <template v-else>
      <section v-if="!shots.length" class="empty-content">
        <SvgIcon name="grid" :size="29" />
        <h3>需要先完成步骤 1 · 分镜镜头</h3>
        <p>角色配音以镜头为单位合成并与镜头时长对齐。本集还没有镜头，请先回到步骤 1 生成分镜。</p>
        <button class="btn primary" @click="goTab('shots')">← 返回步骤 1 · 生成分镜</button>
      </section>
      <EpisodeVoicePanel
        v-else
        ref="voicePanelRef"
        :episode-id="episodeId"
        :episodes="episodes || []"
        :show-episode-selector="false"
        :focused-shot-id="voiceFocusShotId"
        @error="emit('error', $event)"
        @refresh="onVoiceMutated"
        @edit-shot="jumpToShot"
        @open-shot-detail="openVoiceDrawer"
        @go-storyboard="goTab('shots')"
      />
    </template>

    <!-- 单镜精调抽屉（步骤 2）：台词微调、角色默认音色保存、单镜时长同步 -->
    <div v-if="voiceDrawerShot" class="voice-drawer-mask" @click.self="closeVoiceDrawer">
      <aside class="voice-drawer" role="dialog" aria-label="单镜配音精调">
        <header>
          <div>
            <span>步骤 2 · 单镜精调</span>
            <h3>镜头 {{ String(voiceDrawerShot.shot_index).padStart(2, '0') }}</h3>
          </div>
          <button class="icon-btn" title="关闭" @click="closeVoiceDrawer">×</button>
        </header>
        <div class="voice-drawer-body">
          <!--
            T18：此前这里一个上下文都没传（无 projectId / shot / episode），
            面板在真实调用点全盘退化成只读并大面积误报「缺少项目信息」。
            现在父级把真实上下文全部下发；面板另有读接口自举兜底。
          -->
          <ShotVoicePanel
            :shot-id="voiceDrawerShot.shot_id"
            :shot-index="voiceDrawerShot.shot_index"
            :dialogue="voiceDrawerShot.dialogue"
            :project-id="props.projectId || ''"
            :episode-id="episode?.id || props.episodeId || ''"
            :shot="drawerShot"
            :episode="drawerEpisode"
            :episode-shots="shots"
            :show-episode-batch-button="false"
            :show-back-to-shot-button="true"
            @error="emit('error', $event)"
            @refresh="onDrawerVoiceMutated"
            @edit-shot="jumpToShot"
          />
        </div>
      </aside>
    </div>
  </div>
</template>
<style scoped>
.storyboard-stage{display:flex;flex-direction:column;gap:12px}
.storyboard-toolbar{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
.toolbar-actions{display:flex;gap:7px;flex-wrap:wrap}
.storyboard-toolbar select{min-width:240px}
.storyboard-substeps{display:flex;align-items:stretch;gap:8px;flex-wrap:wrap;padding:10px;border:1px solid var(--border);border-radius:12px;background:var(--surface)}
.substep-chip{display:flex;flex-direction:column;align-items:flex-start;gap:3px;flex:1 1 240px;padding:11px 14px;border:1px solid var(--border);border-radius:10px;background:transparent;color:var(--text-secondary);text-align:left;transition:border-color .15s,background .15s}
.substep-chip strong{font-size:13px;color:var(--text)}
.substep-chip small{font-size:11px;color:var(--text-tertiary)}
.substep-chip em{font-style:normal;font-size:11px;font-weight:600;color:var(--text-secondary);background:var(--page);border-radius:999px;padding:2px 9px;margin-top:3px}
.substep-chip.active{border-color:var(--accent);background:var(--accent-soft);box-shadow:inset 0 0 0 1px rgba(98,106,197,.22)}
.substep-chip.active strong,.substep-chip.active em{color:var(--accent)}
.substep-chip.active em{background:#fff}
.substep-chip:not(.active):hover{border-color:var(--border-strong);background:#f8f9fb}
.substep-arrow{align-self:center;color:var(--text-tertiary);font-size:14px}
.stage-notice{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:9px 14px;border:1px solid #cfe8d9;border-radius:9px;background:#f2faf5;color:#2f7d4f;font-size:12px}
.notice-close{padding:0 4px;border:0;background:transparent;color:inherit;font-size:15px;line-height:1;cursor:pointer}
.quality-box{display:flex;flex-direction:column;gap:4px;background:#fff7e8;border:1px solid #eed9ac;padding:12px 14px;border-radius:9px;font-size:12px}
.empty-content{text-align:center;padding:96px 20px;background:var(--surface);border:1px dashed var(--border-strong);border-radius:12px;color:var(--text-secondary)}
.empty-content h3{color:var(--text);margin:10px 0 6px}
.empty-content p{max-width:470px;margin:0 auto 18px;line-height:1.7}
.storyboard-workspace{display:grid;grid-template-columns:330px 1fr;gap:14px;align-items:start}
.shot-list,.shot-detail{background:var(--surface);border:1px solid var(--border);border-radius:11px;overflow:hidden}
.shot-list{max-height:760px;overflow:auto}
.shot-list-head{position:sticky;top:0;background:var(--surface);z-index:1;display:flex;justify-content:space-between;gap:8px;padding:14px 16px;border-bottom:1px solid var(--border);font-size:12px}
.shot-list-head strong{color:var(--text-secondary);font-weight:600}
.shot-list-item{position:relative;display:grid;grid-template-columns:36px 1fr;gap:10px;width:100%;text-align:left;background:transparent;color:var(--text);border-radius:0;border-bottom:1px solid var(--border-light);padding:13px 15px}
.shot-list-item.active{background:var(--accent-soft);box-shadow:inset 2px 0 var(--accent)}
.shot-index{color:var(--text-tertiary);font-weight:650}
.shot-list-main{min-width:0}
.shot-list-item strong,.shot-list-item small{display:block}
.shot-list-item strong{font-size:13px}
.shot-list-item small{font-size:11px;color:var(--text-secondary);margin-top:3px}
.shot-list-item p{font-size:11px;color:var(--text-secondary);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:220px;margin:7px 0 0}
.shot-list-item i{position:absolute;right:10px;top:10px;width:6px;height:6px;background:#d97706;border-radius:50%}
.voice-badge{display:inline-block;margin-top:8px;font-size:11px;font-weight:600;line-height:1.5;border-radius:999px;padding:2px 9px;border:1px solid transparent;white-space:nowrap}
.voice-badge[data-tone="ok"]{background:#eaf6ee;color:#2f7d4f;border-color:#cfe8d9}
.voice-badge[data-tone="warn"]{background:#fff7e8;color:#9a6a12;border-color:#eed9ac}
.voice-badge[data-tone="danger"]{background:#fff0ef;color:#b64843;border-color:#f2cfcc}
.voice-badge[data-tone="running"]{background:#eef0fc;color:#4d55b0;border-color:#d6d9f3}
.voice-badge[data-tone="muted"]{background:#f2f4f7;color:var(--text-tertiary);border-color:var(--border)}
.voice-badge[data-tone="idle"]{background:#f6f7f9;color:var(--text-secondary);border-color:var(--border)}
.dirty-badge{display:inline-block;margin-top:8px;margin-left:6px;font-size:11px;font-weight:600;line-height:1.5;border-radius:999px;padding:2px 9px;background:#fff7e8;color:#9a6a12;border:1px dashed #d9b25f;white-space:nowrap}
.detail-heading{display:flex;justify-content:space-between;align-items:center;padding:15px 18px;border-bottom:1px solid var(--border)}
.detail-heading>div{display:flex;gap:6px;align-items:center}
.detail-heading span{font-size:10px;letter-spacing:1.4px;color:var(--accent);font-weight:700}
.detail-heading h3{font-size:16px;margin:3px 0}
.detail-heading>div:first-child{display:block}
.detail-form{padding:18px}
.detail-form label{display:block;font-size:12px;font-weight:600;margin:11px 0}
.detail-form input,.detail-form textarea,.detail-form select{width:100%;margin-top:6px}
.detail-form textarea{min-height:70px}
.detail-form .prompt-input{min-height:130px;font:12px/1.7 var(--font)}
.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px}
.reference-preview{border-top:1px solid var(--border);padding-top:14px;margin-top:16px}
.reference-preview>span{font-size:12px;font-weight:650}
.reference-item{display:flex;gap:9px;align-items:center;margin-top:10px}
.reference-item img{width:48px;height:48px;object-fit:cover;border-radius:7px}
.reference-item strong,.reference-item small{display:block;font-size:12px}
.reference-item small{color:var(--text-secondary);margin-top:4px}
.detail-actions{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-top:16px}
.detail-actions span{font-size:11px;color:var(--text-secondary)}
.voice-link-card{margin:0 18px 18px;padding:14px 16px;border:1px solid var(--border);border-radius:11px;background:#fbfbfd}
.voice-link-head{display:flex;align-items:center;justify-content:space-between;gap:10px;font-size:12px;font-weight:650;color:var(--text)}
.voice-link-head .voice-badge{margin-top:0}
.voice-link-facts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px 14px;margin:12px 0 0}
.voice-link-facts dt{font-size:11px;color:var(--text-tertiary)}
.voice-link-facts dd{margin:3px 0 0;font-size:12px;color:var(--text);font-weight:600;word-break:break-word}
.voice-link-note{margin:10px 0 0;font-size:11.5px;line-height:1.6;color:var(--text-secondary)}
.voice-link-note.warn{color:#9a6a12}
.link-retry-btn{margin-left:6px;padding:0;border:0;background:transparent;color:var(--accent);font-size:11.5px;font-weight:600;cursor:pointer;text-decoration:underline}
.voice-link-actions{display:flex;justify-content:flex-end;gap:8px;flex-wrap:wrap;margin-top:14px}
.substep-next-bar{display:flex;justify-content:space-between;align-items:center;gap:14px;flex-wrap:wrap;padding:14px 16px;border:1px solid var(--border);border-left:3px solid var(--accent);border-radius:11px;background:var(--surface)}
.substep-next-bar strong{display:block;font-size:13px}
.substep-next-bar span{display:block;font-size:11.5px;color:var(--text-secondary);margin-top:4px}
.substep-next-bar .substep-dirty-tip{color:#9a6a12}
.voice-drawer-mask{position:fixed;inset:0;z-index:60;display:flex;justify-content:flex-end;background:rgba(22,26,34,.32)}
.voice-drawer{display:flex;flex-direction:column;width:min(560px,100%);height:100%;background:var(--surface);border-left:1px solid var(--border);box-shadow:-12px 0 32px rgba(31,40,60,.14)}
.voice-drawer header{display:flex;justify-content:space-between;align-items:center;gap:10px;padding:14px 18px;border-bottom:1px solid var(--border)}
.voice-drawer header span{font-size:10px;letter-spacing:1.4px;color:var(--accent);font-weight:700}
.voice-drawer header h3{font-size:15px;margin:3px 0 0}
.voice-drawer-body{flex:1;overflow:auto;padding:0 4px 16px}
@media(max-width:900px){.storyboard-workspace{grid-template-columns:1fr}.shot-list{max-height:300px}.storyboard-toolbar{flex-direction:column;align-items:stretch}.storyboard-toolbar select{min-width:0;width:100%}.voice-link-facts{grid-template-columns:1fr}}
@media(max-width:550px){.form-grid{grid-template-columns:1fr}.substep-chip{flex:1 1 100%}.substep-arrow{display:none}.voice-link-actions .btn,.substep-next-bar .btn{width:100%}.detail-actions{flex-direction:column;align-items:stretch}.detail-actions .btn{width:100%}}
</style>
