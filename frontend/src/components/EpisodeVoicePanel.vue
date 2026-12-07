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
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../services/api';
import { missingCounts, missingSummary, mixReadiness, seconds } from './stages/voiceMix';

const props = defineProps({
  episodeId: { type: String, default: '' },
  episodes: { type: Array, default: () => [] },
  /**
   * 作为「分镜制作 → 步骤 2 · 角色配音」子视图嵌入时，父级 ``StoryboardStage``
   * 已经有剧集下拉框了，这里必须隐藏重复的那一份，否则同一屏会出现两个
   * 语义相同却互不同步的剧集选择器。
   */
  showEpisodeSelector: { type: Boolean, default: true },
  /**
   * 父级从步骤 1（分镜镜头）跳过来时传入要定位的镜头 id：对应卡片高亮 + 平滑滚动。
   * 默认空字符串 = 不聚焦任何镜头，独立使用（整集配音工作台）时行为完全不变。
   */
  focusedShotId: { type: String, default: '' },
});
const emit = defineEmits([
  'error',
  'select-episode',
  'refresh',
  /**
   * T12 步骤 2 双向联动事件（父级未监听时 emit 是无副作用的 no-op，
   * 因此对既有独立用法零影响）：
   *   - ``edit-shot(shotId)``：跳回步骤 1 编辑该镜的画面 / 对白 / 资产关联；
   *   - ``open-shot-detail(shot)``：按需打开 ShotVoicePanel 做单镜精调；
   *   - ``go-storyboard()``：本集还没有镜头时，引导去步骤 1 生成分镜。
   */
  'edit-shot',
  'open-shot-detail',
  'go-storyboard',
]);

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
/**
 * 逐镜音色覆盖（T6）：``character`` 模式默认按角色档案解析，但同一角色在不同
 * 镜头可能需要不同语气（旁白 / 内心独白 / 电话音）。这里只记录作者**显式点选**
 * 过的镜头；未点选的镜头继续沿用后端解析结果，绝不把整集悄悄套成同一个声音。
 */
const shotVoice = ref({});
const openShotId = ref('');
const syncPreview = ref(null);
const syncBusy = ref(false);
/**
 * 缺配音体检（T6）：导出前必须让作者看清「哪些镜头会没声音」。
 * ``missingSummary`` 是后端原始响应，``null`` 表示还没查过（不是「没有缺音」）。
 */
const missing = ref(null);
const missingBusy = ref(false);
const fillBusy = ref(false);
const fillResult = ref(null);
/**
 * 单镜合音预览（T6）：按 shot_id 缓存「能不能试听 + 为什么不能」。
 * 只存体检结果与播放状态，MP4 由后端临时生成，不产生任何版本。
 */
const mixMap = ref({});
const mixBusyId = ref('');
const mixPlayingId = ref('');
/** 合并音轨需要 ffmpeg 现场混流：首次播放会有一段真实等待，必须显示加载态。 */
const mixLoadingId = ref('');
/**
 * 合音 MP4 的内联播放地址（T6）：
 *   * 合音结果是「画面 + 配音」的 MP4，必须用 ``<video>`` 才能看见画面；
 *     只塞 ``<audio>`` 会让作者以为合音只有声音，等于丢掉了验收要看的画面；
 *   * 地址一律取 api.mixPreviewUrl() 的绝对地址（本仓库 vite 没有 /api 代理），
 *     再追加时间戳 —— 后端每次请求都会重新混流，同一个 URL 会被媒体缓存复用，
 *     补配之后还能听到旧声音。
 */
const mixPlayUrl = ref('');
const mixPlayLoading = ref(false);
/** 播放失败原因 + 它属于哪一镜：失败后播放器会被卸载，提示必须留在卡片上。 */
const mixPlayError = ref('');
const mixPlayErrorShotId = ref('');
/**
 * 情绪/语速预设（T6）：把常见组合一次性填进既有 rate/pitch/volume 输入框，
 * 不引入隐藏参数、不改变后端冻结口径。只有点击预设才写入，自定义值不会被偷换。
 */
const VOICE_PRESETS = [
  { key: 'neutral', label: '平静陈述', rate: '+0%', pitch: '+0Hz', volume: '+0%' },
  { key: 'calm', label: '温柔低语', rate: '-8%', pitch: '-2Hz', volume: '-10%' },
  { key: 'tense', label: '紧张急促', rate: '+12%', pitch: '+3Hz', volume: '+6%' },
  { key: 'angry', label: '愤怒压声', rate: '+6%', pitch: '+5Hz', volume: '+12%' },
  { key: 'sad', label: '悲伤沉缓', rate: '-12%', pitch: '-5Hz', volume: '-6%' },
  { key: 'bright', label: '明亮昂扬', rate: '+4%', pitch: '+6Hz', volume: '+8%' },
];
const activePreset = ref('');
let timer = null;
let pollInFlight = false;
let unmounted = false;
let loadSeq = 0;
let missingSeq = 0;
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
/**
 * 本集是否已经**确认**没有任何分镜镜头（而不是还在加载）。
 * 为 true 时整集参数 / 情绪预设 / 体检 / 时长同步区块全部收起：那些控件在
 * 0 镜头下必然无对象可操作，属于「满屏禁用控件」的误导性 UI。
 * 注意必须区分「还在加载」（``!data``），否则首帧会闪一次空状态。
 */
const noShots = computed(() => Boolean(data.value) && shots.value.length === 0);
/**
 * T12 聚焦定位状态：``focusedScrolled`` 记住已经滚动过的镜头 id（去抖，
 * 避免 2.5 秒轮询刷新 data 时把页面反复抢回同一镜头）；
 * ``rootEl`` 是组件根节点，聚焦查找只限本组件内，避免同页多实例滚错卡片。
 */
const focusedScrolled = ref('');
const rootEl = ref(null);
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

/**
 * 该镜头本次真正会使用的音色（三档优先级，全部来自真实选择）：
 *   1. ``fixed`` 模式 → 整集统一的那个声音；
 *   2. 作者在本镜头下拉里显式点过 → 该镜头自己的声音；
 *   3. 否则 → 后端解析出的角色档案音色 / 全局默认（``recommended_voice``）。
 * 返回 ``null`` 表示「交给后端解析」，绝不在这里猜一个默认音色。
 */
function effectiveVoice(shot) {
  if (voiceMode.value === 'fixed') return draft.value.voice || null;
  const picked = shotVoice.value[shot.shot_id];
  if (picked) return picked;
  return shot.recommended_voice || null;
}

/**
 * 音色出处的中文说明：让作者知道「凭什么用这个声音」，而不是看一个裸 ShortName。
 *
 * 注意：这段文案渲染在逐镜下拉的「按解析结果：X（…）」选项上，描述的是
 * **未被覆盖时**的解析来源，所以绝不能掺入「本镜头手动指定」——那个选项本身
 * 就是用来撤销覆盖的，写成「按解析结果：X（本镜头手动指定）」会自相矛盾。
 * 手动覆盖的状态由旁边的 ev-hint 单独说明。
 */
function voiceSourceText(shot) {
  if (voiceMode.value === 'fixed') return '整集统一指定';
  if (shot.recommended_voice_source === 'character') {
    return shot.character_name ? `角色档案（${shot.character_name}）` : '角色档案音色';
  }
  if (shot.recommended_voice_source === 'global') return '全局默认音色';
  return shot.recommended_voice ? '已保存的解析结果' : '由后端解析';
}

/** 逐镜音色下拉改变：只记这一镜，绝不改动其它镜头与整集策略。 */
function onShotVoiceChange(shot, event) {
  const value = event.target.value || '';
  const next = { ...shotVoice.value };
  if (value) next[shot.shot_id] = value;
  else delete next[shot.shot_id]; // 选「按角色默认」= 撤销覆盖
  shotVoice.value = next;
  // 音色变了，之前缓存的合音结论已失真
  mixMap.value = {};
  const state = next[shot.shot_id];
  notice.value = state
    ? `镜头 ${shot.shot_index} 本次使用指定音色 ${state}（会冻结进新配音任务的快照）。`
    : `镜头 ${shot.shot_index} 已恢复「按角色默认音色」解析。`;
  error.value = '';
}

function previewPayload(shot) {
  return { ...payload(), voice: effectiveVoice(shot) };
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
  const episodeId = props.episodeId;
  const seq = ++loadSeq;
  if (!episodeId) {
    data.value = null;
    return false;
  }
  if (!silent) loading.value = true;
  try {
    const fresh = await api.episodeVoices(episodeId);
    if (unmounted || episodeId !== props.episodeId || seq !== loadSeq) return false;
    data.value = fresh;
    if (!draft.value.voice && data.value.default_voice) {
      draft.value.voice = data.value.default_voice;
    }
    if (!silent) error.value = '';
    return true;
  } catch (e) {
    if (!silent && !unmounted && episodeId === props.episodeId && seq === loadSeq) {
      error.value = e.message;
      emit('error', e.message);
    }
    return false;
  } finally {
    if (episodeId === props.episodeId && seq === loadSeq) loading.value = false;
  }
}

async function preview(shot) {
  // 按钮已按 has_dialogue 隐藏；这里的兜底也必须说出原因，绝不静默返回
  if (!shot.has_dialogue) {
    notice.value = `镜头 ${shot.shot_index} 没有台词，不需要配音试听。`;
    return;
  }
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
  if (!shot.has_dialogue) {
    notice.value = `镜头 ${shot.shot_index} 没有台词，不需要生成配音。`;
    return;
  }
  if (shot.active_job) {
    notice.value = `镜头 ${shot.shot_index} 的配音任务仍在进行中，请等它结束或先「停止配音」。`;
    return;
  }
  busyId.value = shot.shot_id;
  error.value = '';
  notice.value = '';
  try {
    const fn = regenerate ? api.regenerateVoice : api.generateVoice;
    await fn(shot.shot_id, previewPayload(shot));
    const voice = effectiveVoice(shot);
    notice.value = regenerate
      ? `镜头 ${shot.shot_index} 已提交新版本配音（${voice || '默认声音'}），历史版本完整保留。`
      : `镜头 ${shot.shot_index} 已加入配音队列（${voice || '默认声音'}）。`;
    // 新配音版本会让已缓存的合音结论与正在播放的临时 MP4 全部过期
    mixMap.value = {};
    stopMix();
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
    // 定稿音色变了，合音结果必须重新体检，否则会拿旧配音冒充新合音
    mixMap.value = {};
    stopMix();
    await load(true);
    loadMissing(true);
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
    loadMissing(true);
    emit('refresh');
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
    loadMissing(true);
    emit('refresh');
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
        : ` 整集统一使用 ${draft.value.voice}。`)
      + (voiceMode.value === 'character' && Object.keys(shotVoice.value).length
        ? ` 注意：${Object.keys(shotVoice.value).length} 个镜头的手动音色不参与整集批量，`
          + '请对它们单独点「重新生成」才会生效。'
        : '');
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

/**
 * 缺音体检视图模型：所有文案都来自后端 ``status`` / ``notice``，
 * 前端只负责翻译，不自行推断「谁缺配音」。
 */
const missingView = computed(() => missingSummary(missing.value));

/** 补配结果（成功/跳过/失败三组清单）按镜头号排序后展示，避免顺序乱跳。 */
const fillView = computed(() => {
  if (!fillResult.value) return null;
  const byIndex = (a, b) => (a.shot_index || 0) - (b.shot_index || 0);
  return {
    notice: fillResult.value.notice || '',
    filled: [...(fillResult.value.filled || [])].sort(byIndex),
    skipped: [...(fillResult.value.skipped || [])].sort(byIndex),
    failed: [...(fillResult.value.failed || [])].sort(byIndex),
    filledCount: fillResult.value.filled_count ?? 0,
    skippedCount: fillResult.value.skipped_count ?? 0,
    failedCount: fillResult.value.failed_count ?? 0,
  };
});

/** 一键补配按钮是否可点：没有缺音镜头或正在补配时禁用，禁用理由写进 title。 */
const fillDisabledReason = computed(() => {
  if (fillBusy.value) return '正在补配，请等待本次结果返回';
  if (missing.value === null) return '请先执行导出前检查，确认哪些镜头缺配音';
  if (missingView.value.count === 0) {
    // 必须走 missingCounts() 归一化：主接口的键是 unmeasured_count，
    // 只读视图模型的 unmeasured 会让这条禁用理由永远不生效。
    return missingCounts(missing.value).unmeasured > 0
      ? '这些镜头只是读不出时长，补配不会重复生成，请人工核对或重新生成'
      : '本集没有会缺人声的镜头';
  }
  if (!missingView.value.fillAvailable) return '后端标记当前不可补配，请查看逐镜原因';
  return '';
});

/** 情绪预设：写入 rate/pitch/volume，并记住当前选中的那个。 */
function applyEmotionPreset(preset) {
  if (!preset || allBusy.value) return;
  draft.value.rate = preset.rate;
  draft.value.pitch = preset.pitch;
  draft.value.volume = preset.volume;
  activePreset.value = preset.key;
  notice.value = `已套用「${preset.label}」：语速 ${preset.rate} / 音调 ${preset.pitch} / 音量 ${preset.volume}。参数会在提交配音时冻结进任务快照。`;
  error.value = '';
}

/** 作者手动改任一参数后，预设高亮必须撤销——否则界面会显示假的「当前是 X 情绪」。 */
function onParamEdited() {
  activePreset.value = '';
}

/** 第一步（T6）：导出前缺配音体检。只读接口，不改任何记录。 */
async function loadMissing(silent = false) {
  const episodeId = props.episodeId;
  const seq = ++missingSeq;
  if (!episodeId) {
    missing.value = null;
    return;
  }
  if (!silent) missingBusy.value = true;
  try {
    const fresh = await api.missingVoices(episodeId);
    if (unmounted || episodeId !== props.episodeId || seq !== missingSeq) return;
    missing.value = fresh;
    if (!silent) error.value = '';
  } catch (e) {
    if (unmounted || episodeId !== props.episodeId || seq !== missingSeq) return;
    missing.value = null;
    if (!silent) error.value = `缺配音检查失败：${e.message}`;
  } finally {
    if (episodeId === props.episodeId && seq === missingSeq) missingBusy.value = false;
  }
}

/** 第二步（T6）：一键补配。按后端分派的动作执行，结果逐镜回显。 */
async function fillMissing() {
  if (!props.episodeId || fillDisabledReason.value) return;
  fillBusy.value = true;
  error.value = '';
  notice.value = '';
  fillResult.value = null;
  try {
    fillResult.value = await api.fillMissingVoices(props.episodeId);
    notice.value = fillResult.value.notice || '补配请求已提交，请刷新查看配音状态。';
    mixMap.value = {}; // 补配后旧的合音结论已过期，必须重新体检
    await Promise.all([load(true), loadMissing(true)]);
    emit('refresh');
  } catch (e) {
    // 409 = 一镜都没补上：把后端原因原样展示，绝不假称已修好
    error.value = `一键补配未成功：${e.message}`;
    await loadMissing(true);
  } finally {
    fillBusy.value = false;
  }
}

function dismissFillResult() {
  fillResult.value = null;
}

/**
 * 逐镜补配（T6）：清单里每一行都是真实可点的，不再是只读文本。
 *
 * 动作完全按后端下发的 ``action`` 分派，语义与「一键补配」一致：
 *   * ``select``   —— 已有候选版本：定稿它（不重复消耗 TTS，也不新增版本）；
 *   * ``generate`` / ``regenerate`` —— 用该镜头的解析音色新建配音任务；
 *   * ``review``   —— 只是读不出时长：不重复生成，如实告知需人工核对。
 * 任何一条都不会被静默忽略：成功 / 跳过都会写进 ``notice``。
 */
async function fillOne(item) {
  if (!item || busyId.value) return;
  if (item.action === 'review') {
    notice.value = `镜头 ${item.shot_index} 已有定稿配音，只是读不出时长：补配不会重复生成，请人工核对或重新生成。`;
    return;
  }
  const sid = item.shot_id;
  busyId.value = sid;
  error.value = '';
  notice.value = '';
  try {
    if (item.action === 'select') {
      if (!item.candidate_voice_id) {
        throw new Error('后端没有给出可定稿的候选版本，请刷新清单后重试');
      }
      await api.selectVoice(item.candidate_voice_id);
      notice.value = `镜头 ${item.shot_index} 已把最新版本设为最终配音（历史版本保留）。`;
    } else {
      const shot = shots.value.find((row) => row.shot_id === sid);
      const body = {
        voice: (shot && effectiveVoice(shot)) || item.recommended_voice || null,
        rate: draft.value.rate || null,
        pitch: draft.value.pitch || null,
        volume: draft.value.volume || null,
      };
      // 后端按原因分派动作，前端不得一律当成「生成」：
      //   * ``regenerate`` = 原来的定稿音频丢失/读不出 → 走 regenerate 端点（版本只增不改）；
      //   * ``generate``   = 一次都没配过音 → 走 generate 端点。
      // 两个端点在服务层其实是同一个 create_job，但分开调用才能让语义、
      // 日志与后续收口保持真实，不会把「重建已丢失的定稿」写成「首次生成」。
      const regenerate = item.action === 'regenerate';
      if (regenerate) await api.regenerateVoice(sid, body);
      else await api.generateVoice(sid, body);
      notice.value = `镜头 ${item.shot_index} 已提交配音任务（${
        (shot && effectiveVoice(shot)) || item.recommended_voice || '按角色默认音色'
      }）${regenerate ? '，历史版本完整保留' : ''}。`;
    }
    mixMap.value = {};
    stopMix();
    await Promise.all([load(true), loadMissing(true)]);
    emit('refresh');
  } catch (e) {
    error.value = `镜头 ${item.shot_index} 补配未完成：${e.message}`;
    await loadMissing(true);
  } finally {
    busyId.value = '';
  }
}

/** 合音体检缓存：同一镜头只查一次，补配/重生成后由调用处清空。 */
function mixState(shot) {
  return mixReadiness(mixMap.value[shot.shot_id], shot.shot_index);
}

/**
 * 单镜合音预览（T6）：
 *   1. 先查 mix-info——ready=false 时展示后端 reasons，按钮不假装可用；
 *   2. ready=true 时播放 /mix-preview 临时 MP4（纯 CPU 混流，不产生版本）；
 *   3. 再点一次即停止播放，状态永远与实际播放一致。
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
    if (!state.ready) {
      notice.value = '';
      return; // 原因由 mixState() 渲染在卡片里，这里不弹假成功
    }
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
 * 打开该镜头的合音播放器。
 *   * 用内联 ``<video controls>`` 播放真实的「画面+配音」MP4，作者能同时看到
 *     口型是否对得上——这是合音预览的核心价值，只放音频等于没做；
 *   * URL 追加 ``?t=``：后端每次请求都会重新混流，同一地址会被浏览器媒体缓存
 *     复用，补配之后还能听到旧声音；
 *   * 加载态由 ``canplay`` 收起，失败由 ``error`` 如实告知，绝不留白屏。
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

/** 内联播放器元数据就绪（能播了）时收掉加载态。 */
function onMixCanPlay() {
  mixPlayLoading.value = false;
  mixLoadingId.value = '';
}

/**
 * 播放失败：如实告知可能原因，并作废该镜头的合音结论，
 * 让作者重新体检——绝不留一个「看着能播但没声音」的播放器。
 */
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

/** 关闭播放器：清地址即卸载 <video>，同时复位所有播放态。 */
function stopMix() {
  mixPlayUrl.value = '';
  mixPlayLoading.value = false;
  mixPlayError.value = '';
  mixPlayErrorShotId.value = '';
  mixPlayingId.value = '';
  mixLoadingId.value = '';
}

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
    stopMix();
    data.value = null;
    syncPreview.value = null;
    // 切集必须清空缺音/补配/合音结论，否则会拿上一集的结论骗人
    missing.value = null;
    fillResult.value = null;
    mixMap.value = {};
    shotVoice.value = {};
    notice.value = '';
    error.value = '';
    // 切集后上次的聚焦去抖必须复位，否则新一集同 id 镜头不会滚动
    focusedScrolled.value = '';
    load();
    loadMissing(true);
  }
);

/**
 * T12：步骤 2 聚焦联动。
 *
 * ``focusedShotId`` 由父级（步骤 1）传入，用来把作者从「镜头列表」直接带到
 * 本集配音里对应的那一镜。要求：
 *   1. 卡片高亮（模板里 :class="{ focused: ... }"）；
 *   2. 平滑滚动到视野中央（scrollIntoView + block: 'center'）。
 *
 * 去抖：``focusedScrolled`` 记住已经滚过的镜头 id，避免每 2.5 秒一次的轮询
 * 刷新 data 时反复把页面抢回该镜头（那会让作者无法往下看别的镜头）。
 * 容错：jsdom / 未挂载 / 镜头不在本集时一律静默跳过，绝不抛错。
 */
async function scrollToFocusedShot() {
  const sid = props.focusedShotId;
  if (!sid) {
    focusedScrolled.value = '';
    return;
  }
  if (focusedScrolled.value === sid) return;
  await nextTick();
  const root = rootEl.value;
  // 未挂载 / jsdom / 无 DOM：静默跳过，绝不抛错
  if (!root || typeof root.querySelector !== 'function') return;
  let el = null;
  try {
    el = root.querySelector(`.ev-shot[data-shot-id="${sid}"]`);
  } catch {
    el = null; // 非法选择器（极端 id）时退化为「不滚动」，不影响任何其它逻辑
  }
  // 数据还没回来（或该镜头不属于本集）：不标记已滚，等 data 变化后重试
  if (!el) return;
  focusedScrolled.value = sid;
  if (typeof el.scrollIntoView === 'function') {
    try {
      el.scrollIntoView({ behavior: 'smooth', block: 'center' });
    } catch {
      el.scrollIntoView(); // 老浏览器不支持 options 时的安全回退（仍是原生滚动）
    }
  }
}

watch(
  () => props.focusedShotId,
  () => {
    focusedScrolled.value = '';
    scrollToFocusedShot();
  },
  { immediate: true }
);
watch(
  () => data.value,
  () => {
    scrollToFocusedShot();
  }
);

onMounted(async () => {
  await Promise.all([loadConfig(), loadVoices()]);
  if (unmounted) return;
  await load();
  if (unmounted) return;
  // 缺音体检与配音状态并行：进阶段就告诉作者「导出会缺哪些镜头的声音」
  loadMissing(true);
  // 只在存在进行中任务时轮询：配音阶段没有数字进度，只需刷新真实阶段文本
  timer = setInterval(async () => {
    if (unmounted || pollInFlight || !activeShots.value.length) return;
    const episodeId = props.episodeId;
    const beforeIds = activeShots.value.map((s) => s.active_job?.id).filter(Boolean);
    if (!episodeId || !beforeIds.length) return;
    pollInFlight = true;
    try {
      const ok = await load(true);
      if (unmounted || !ok || episodeId !== props.episodeId) return;
      const afterIdSet = new Set(activeShots.value.map((s) => s.active_job?.id).filter(Boolean));
      const finishedAny = beforeIds.some((id) => !afterIdSet.has(id));
      // 只要有任一进行中任务结束（完成/失败/取消），同步刷新缺音清单并通知父级更新步骤 1 徽章与进度
      if (finishedAny) {
        mixMap.value = {};
        loadMissing(true);
        emit('refresh');
      }
    } finally {
      pollInFlight = false;
    }
  }, 2500);
});

onBeforeUnmount(() => {
  unmounted = true;
  if (timer !== null) {
    clearInterval(timer);
    timer = null;
  }
  releasePreview();
  stopMix();
});

defineExpose({ load, loadMissing });
</script>

<template>
  <section ref="rootEl" class="episode-voice">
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
        <!--
          T12：嵌入「步骤 2 · 角色配音」子视图时父级已有剧集下拉框，
          这里隐藏重复的一份（showEpisodeSelector=false），避免两个互不同步的选择器。
        -->
        <select
          v-if="showEpisodeSelector"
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
          :title="!voiceShots.length ? '本集还没有可配音的台词镜头，请先在步骤 1 生成分镜并确认台词' : ''"
          @click="generateAll"
        >
          {{ batchBusy ? '正在排队…' : '整集配音' }}
        </button>
      </div>
    </header>

    <p v-if="voiceList?.degraded" class="ev-warn">
      {{ voiceList.notice }}（当前展示内置中文声音清单，非实时结果）
    </p>
    <!--
      整集批量的已知边界，必须在点击**之前**说清（T6「模型选项展示真实能力与限制」）。
      后端 create_jobs_for_episode 是把同一份 voice/rate/pitch/volume 套给每个镜头，
      所以在「按角色分配」模式下，逐镜手动指定的音色不会进入这次批量任务。
      以前只在点了按钮之后的 notice 里才提到，作者会先排队、再发现有几个镜头白跑。
    -->
    <p
      v-if="voiceMode === 'character' && Object.keys(shotVoice).length"
      class="ev-warn"
    >
      有 {{ Object.keys(shotVoice).length }} 个镜头手动指定了音色，它们
      <strong>不会被「整集配音」覆盖</strong>（整集批量只用上面的统一参数）。
      这些镜头请单独点「重新生成」。
    </p>
    <p v-if="error" class="error">{{ error }}</p>
    <p v-if="notice" class="ev-notice">{{ notice }}</p>

    <!--
      T12：0 镜头时整集参数 / 情绪预设 / 概览 / 缺音体检 / 时长同步全部收起。
      这些控件在「还没有任何镜头」时没有任何操作对象，铺满禁用控件只会误导作者；
      只有确认是 0 镜头（noShots）才收起，仍在加载时保持原样避免首帧闪烁。
    -->
    <template v-if="!noShots">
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
      <label>
        语速
        <input v-model="draft.rate" placeholder="+0%" :disabled="allBusy" @input="onParamEdited" />
        <small class="ev-source">-50% ~ +100%，负值更慢</small>
      </label>
      <label>
        音调
        <input v-model="draft.pitch" placeholder="+0Hz" :disabled="allBusy" @input="onParamEdited" />
        <small class="ev-source">-50Hz ~ +50Hz，正调更尖</small>
      </label>
      <label>
        音量
        <input v-model="draft.volume" placeholder="+0%" :disabled="allBusy" @input="onParamEdited" />
        <small class="ev-source">-50% ~ +100%，按镜头独立记录</small>
      </label>
    </div>

    <!-- 情绪预设（T6）：一键填入语速/音调/音量组合，参数仍冻结进配音任务快照 -->
    <div class="ev-presets">
      <span class="ev-presets-label">情绪预设</span>
      <button
        v-for="preset in VOICE_PRESETS"
        :key="preset.key"
        class="ev-chip"
        :class="{ active: activePreset === preset.key }"
        :disabled="allBusy"
        :title="`语速 ${preset.rate} / 音调 ${preset.pitch} / 音量 ${preset.volume}`"
        @click="applyEmotionPreset(preset)"
      >
        {{ preset.label }}
      </button>
      <span class="ev-hint">
        {{
          activePreset
            ? `当前：${VOICE_PRESETS.find((p) => p.key === activePreset)?.label}（手动改任一参数即取消高亮）`
            : '点选后可直接试听确认语气，再生成正式版本；不点则沿用上方填写的语速/音调/音量'
        }}
      </span>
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

    <!-- 导出前缺配音体检（T6）：真实清单 + 一键补配，绝不静默让导出得到无声片 -->
    <div class="ev-missing">
      <div class="ev-missing-head">
        <div>
          <strong>导出前缺配音检查</strong>
          <p class="ev-hint">
            只统计「会让人声缺失」的镜头；无台词镜头不算缺音。检查只读，不改任何记录。
          </p>
        </div>
        <div class="ev-missing-actions">
          <button class="btn secondary small" :disabled="missingBusy" @click="loadMissing()">
            {{ missingBusy ? '检查中…' : '重新检查' }}
          </button>
          <button
            class="btn primary small"
            :disabled="!!fillDisabledReason"
            :title="fillDisabledReason || '为缺配音镜头新建配音任务或定稿已有版本'"
            @click="fillMissing"
          >
            {{ fillBusy ? '补配中…' : `一键补配${missingView.count ? `（${missingView.count} 镜）` : ''}` }}
          </button>
        </div>
      </div>

      <p v-if="missingBusy && !missing" class="ev-hint">正在检查整集配音完整性…</p>
      <p v-else-if="missing === null" class="ev-hint ev-missing-failed">
        还没取到检查结果。点「重新检查」可重试；在此之前不会假称「本集配音完整」。
      </p>
      <template v-else>
        <p class="ev-missing-summary" :class="missingView.needsAttention ? 'warn' : 'ok'">
          <template v-if="missingView.count">
            <strong>{{ missingView.count }}</strong> 个镜头会没有声音（共
            {{ missingView.total }} 镜，已可用 {{ missingView.voiced }} 镜，无台词
            {{ missingView.silent }} 镜）。
          </template>
          <template v-else-if="missingView.unmeasured">
            没有人声缺失，但有 <strong>{{ missingView.unmeasured }}</strong> 个镜头读不出配音时长，建议人工核对音画长度。
          </template>
          <template v-else>本集配音完整：所有台词镜头都有可播放的定稿配音。</template>
        </p>
        <p v-if="missingView.notice" class="ev-hint">{{ missingView.notice }}</p>

        <ul v-if="missingView.shots.length" class="ev-missing-list">
          <li v-for="item in missingView.shots" :key="item.shot_id" :class="item.tone">
            <span class="ev-missing-index">镜头 {{ item.shot_index }}</span>
            <span class="ev-missing-status">{{ item.statusLabel }}</span>
            <span class="ev-missing-reason">{{ item.reason }}</span>
            <span class="ev-missing-hint">
              下一步：{{ item.actionLabel }} · 拟用音色 {{ item.recommended_voice || '全局默认' }}
              <template v-if="item.character_name">（{{ item.character_name }} 的档案音色）</template>
            </span>
            <span v-if="item.active_job" class="ev-missing-job">
              补配任务进行中：{{ item.active_job.progress_message || '排队中' }}
            </span>
            <!-- 逐镜补配：按后端下发的 action 执行真实动作，不是只读文案 -->
            <span class="ev-missing-actions-inline">
              <button
                v-if="!item.active_job"
                class="btn secondary small"
                :disabled="!!busyId"
                :title="item.hint || '按后端建议的动作补齐这一镜的配音'"
                @click="fillOne(item)"
              >
                {{ busyId === item.shot_id ? '提交中…' : item.actionLabel }}
              </button>
              <span v-else class="ev-hint">等待该镜头配音任务结束</span>
            </span>
          </li>
        </ul>

        <div v-if="fillView" class="ev-fill-result">
          <div class="ev-fill-head">
            <strong>上一次补配结果</strong>
            <span class="ev-hint">
              提交 {{ fillView.filledCount }} · 跳过 {{ fillView.skippedCount }} · 失败
              {{ fillView.failedCount }}
            </span>
            <button class="btn ghost small" @click="dismissFillResult">关闭</button>
          </div>
          <p class="ev-hint">{{ fillView.notice }}</p>
          <ul class="ev-fill-list">
            <li v-for="item in fillView.filled" :key="`f-${item.shot_id}`" class="ok">
              镜头 {{ item.shot_index }}：
              {{ item.action === 'select' ? `已定稿 v${item.voice_version}` : '已提交配音任务' }}
            </li>
            <li v-for="item in fillView.skipped" :key="`s-${item.shot_id}`" class="warn">
              镜头 {{ item.shot_index }} 未处理：{{ item.reason }}
            </li>
            <li v-for="item in fillView.failed" :key="`x-${item.shot_id}`" class="danger">
              镜头 {{ item.shot_index }} 补配失败：{{ item.reason }}
            </li>
          </ul>
        </div>
      </template>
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
    </template>

    <div v-if="loading && !data" class="ev-empty">正在读取整集配音状态…</div>
    <!--
      T12 前置引导空状态：本集 0 镜头时给出可执行的下一步，而不是一句「请先生成」。
      按钮触发 go-storyboard，由父级真正切到「步骤 1 · 分镜镜头」。
    -->
    <div v-else-if="noShots" class="ev-empty ev-empty-guide">
      <strong>当前剧集还没有分镜镜头</strong>
      <p>
        角色配音是按「每个镜头的台词」逐镜生成的。请先在「步骤 1 · 分镜镜头」生成并确认
        镜头与台词，再回到这里为角色配音——否则这里的音色、情绪预设与时长同步都没有作用对象。
      </p>
      <div class="ev-empty-actions">
        <button class="btn primary" @click="emit('go-storyboard')">
          前往步骤 1 · 制作分镜镜头
        </button>
        <button class="btn ghost" :disabled="loading" @click="load()">重新检查本集镜头</button>
      </div>
      <p class="ev-hint">
        提示：从步骤 1 的镜头卡片点「单镜精调 / 音色」，可以直接带着该镜头回到这里。
      </p>
    </div>

    <div v-else-if="data" class="ev-list">
      <article
        v-for="shot in shots"
        :key="shot.shot_id"
        class="ev-shot"
        :data-shot-id="shot.shot_id"
        :class="{ selected: !!shot.selected_voice_id, focused: focusedShotId === shot.shot_id }"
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

        <!-- 逐镜音色（T6）：角色默认音色仍是默认值，但每个镜头都能单独改 -->
        <div v-if="shot.has_dialogue" class="ev-shot-voice">
          <label>
            本镜音色
            <select
              :value="shotVoice[shot.shot_id] || ''"
              :disabled="allBusy || voiceMode === 'fixed' || !!shot.active_job"
              @change="onShotVoiceChange(shot, $event)"
            >
              <option value="">
                按解析结果：{{ shot.recommended_voice || '全局默认' }}（{{ voiceSourceText(shot) }}）
              </option>
              <option v-for="v in voiceList?.voices || []" :key="v.name" :value="v.name">
                {{ v.display_name }}（{{ v.name }}）
              </option>
            </select>
          </label>
          <span class="ev-hint">
            <template v-if="voiceMode === 'fixed'">当前为「整集统一声音」，逐镜选择已停用</template>
            <template v-else-if="shotVoice[shot.shot_id]">本镜已手动指定，仅影响该镜头</template>
            <template v-else>
              本次生成/试听会使用 <strong>{{ effectiveVoice(shot) || '后端解析音色' }}</strong>
            </template>
          </span>
          <span v-if="shotVoice[shot.shot_id]" class="ev-hint">
            · 整集批量配音不会覆盖本镜的手动音色，请单独「重新生成」生效
          </span>
        </div>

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
            <!-- 尝试次数是任务真实字段：多次重试失败必须让作者看见，而不是每次都像第一次 -->
            <template v-if="shot.last_job.attempts > 1">（已尝试 {{ shot.last_job.attempts }} 次）</template>
          </span>
          <div class="ev-job-actions">
            <button class="btn secondary small" :disabled="busyId === shot.shot_id" @click="retry(shot)">
              重新排队
            </button>
          </div>
        </div>

        <div class="ev-actions">
          <!--
            主操作栏与合音块共用同一套前置条件（T6）：
            无台词镜头不再给「灰着但不解释」的试听/生成按钮，而是直接换成一句说明。
            有进行中任务时禁用生成并在 title 里说清在等什么，避免点了没反应。
          -->
          <template v-if="shot.has_dialogue">
            <button
              class="btn secondary small"
              :disabled="busyId === `preview:${shot.shot_id}` || allBusy"
              :title="allBusy ? '有配音任务正在排队/合成，等它结束再试听' : '生成一段试听音频：不落库、不产生版本'"
              @click="preview(shot)"
            >
              {{ busyId === `preview:${shot.shot_id}` ? '试听合成中…' : '试听' }}
            </button>
            <button
              class="btn primary small"
              :disabled="!!shot.active_job || busyId === shot.shot_id"
              :title="shot.active_job ? '该镜头配音任务进行中，等它结束或先「停止配音」' : ''"
              @click="generate(shot, { regenerate: shot.voices.length > 0 })"
            >
              {{ shot.voices.length ? '重新生成（新增版本）' : '生成配音' }}
            </button>
          </template>
          <span v-else class="ev-hint">
            本镜没有台词，暂时没有可配音的内容；成片这一镜会是静音画面。
            需要人声的话，点下方「编辑分镜」回到步骤 1 补写对白，再回来生成配音。
          </span>
          <button class="btn ghost small" @click="toggleShot(shot)">
            {{ openShotId === shot.shot_id ? '收起版本' : `查看 ${shot.voices.length} 个版本` }}
          </button>
          <!--
            单镜合音预览（T6）：先查 mix-info，不可用时展示真实原因而不是死按钮。
            无台词镜头后端没有可混音的音频（永远 ready=false），所以不提供按钮，
            只留一句说明——否则就是一个必然落空的死按钮。
          -->
          <button
            v-if="shot.has_dialogue"
            class="btn ghost small"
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
          <span v-else class="ev-hint">无台词镜头没有可混音的音轨，因此没有合音预览。</span>
        </div>

        <!--
          T12 步骤 2 双向联动：每个镜头都能「就地精调」或「跳回步骤 1 改分镜」。
          两个按钮都无前置条件（无台词镜头同样可用），因此不存在死按钮：
            · 单镜精调 → 父级打开 ShotVoicePanel（台词微调 / 角色默认音色 / 单镜时长同步）；
            · 编辑分镜 → 父级切回步骤 1 并选中该镜头补写对白、改画面与资产关联。
        -->
        <div class="ev-shot-link">
          <button
            class="btn secondary small"
            title="可单独微调本镜配音台词、保存角色默认音色与同步本镜时长"
            @click="emit('open-shot-detail', shot)"
          >
            单镜精调 / 音色
          </button>
          <button
            class="btn ghost small"
            title="跳回步骤 1 编辑该镜头的画面、对白与资产关联"
            @click="emit('edit-shot', shot.shot_id)"
          >
            {{ shot.has_dialogue ? '编辑分镜' : '编辑分镜（补写对白）' }}
          </button>
          <span class="ev-hint">
            {{
              shot.has_dialogue
                ? '单镜精调不影响其它镜头：台词、角色默认音色与单镜时长同步都在那里改。'
                : '本镜缺台词，点「编辑分镜」回到步骤 1 填写对白后即可配音。'
            }}
          </span>
        </div>

        <!-- 合音不可用的客观原因：原样展示后端 reasons，避免点了没反应 -->
        <div
          v-if="mixMap[shot.shot_id] !== undefined && !mixState(shot).ready"
          class="ev-mix-block"
        >
          <strong>暂时不能播放合音预览</strong>
          <ul>
            <li v-for="(reason, i) in mixState(shot).reasons" :key="i">{{ reason }}</li>
          </ul>
          <p class="ev-hint">
            合音预览只做本地音视频混流，不调用生成模型、不占用显存；不会产生任何新版本。
          </p>
          <!-- 原因之外必须给出真实可点的下一步，否则就是「说了但做不了」的死 UI -->
          <div class="ev-mix-actions">
            <!--
              试听/生成与主操作栏共享同一套前置条件（T6 死按钮修复）：
              无台词 → 根本不提供（对没有台词的镜头合成配音毫无意义）；
              有进行中任务 → 与主操作栏一样禁用，并说明在等什么。
              以前这里只判 ``!!busyId``，点击后被 preview()/generate() 静默 return，
              属于典型的「点了毫无反应」的死按钮。
            -->
            <template v-if="shot.has_dialogue">
              <button
                class="btn secondary small"
                :disabled="allBusy || busyId === `preview:${shot.shot_id}`"
                :title="
                  allBusy
                    ? '有配音任务正在排队/合成，等它结束（或先停止）再试听'
                    : '生成一段试听音频：不落库、不产生版本'
                "
                @click="preview(shot)"
              >
                {{ busyId === `preview:${shot.shot_id}` ? '试听合成中…' : '试听配音（不落库）' }}
              </button>
              <button
                class="btn ghost small"
                :disabled="!!shot.active_job || busyId === shot.shot_id"
                :title="
                  shot.active_job
                    ? '该镜头的配音任务仍在进行中，等它结束或先「停止配音」再生成新版本'
                    : ''
                "
                @click="generate(shot, { regenerate: shot.voices.length > 0 })"
              >
                {{ shot.voices.length ? '重新生成配音（新增版本）' : '生成配音' }}
              </button>
            </template>
            <button class="btn ghost small" :disabled="mixBusyId === shot.shot_id" @click="toggleMix(shot)">
              {{ mixBusyId === shot.shot_id ? '检查中…' : '重新检查合音条件' }}
            </button>
            <span v-if="!shot.has_dialogue" class="ev-hint">
              该镜头没有台词，没有可混音的音轨：成片这一镜会是静音画面，不需要补配音。
            </span>
            <span v-else-if="shot.active_job" class="ev-hint">
              该镜头配音任务进行中（{{ shot.active_job.progress_message || '排队中' }}），
              可先「停止配音」再改参数重新生成。
            </span>
          </div>
        </div>
        <div v-else-if="mixState(shot).ready" class="ev-mix-ready">
          <span>
            合音条件已就绪：画面 {{ seconds(mixState(shot).videoDuration) }} 秒 · 配音
            {{ seconds(mixState(shot).voiceDuration) }} 秒
            <template v-if="mixState(shot).fellBack">（配音未定稿，用最新版本兜底）</template>
          </span>
          <span v-if="mixState(shot).gpuNotice" class="ev-hint">{{ mixState(shot).gpuNotice }}</span>
        </div>

        <!--
          单镜合音播放器（T6）：合音结果是「画面 + 配音」的 MP4，
          必须用内联 <video> 才能核对口型与音画同步；只用音频会丢掉画面证据。
        -->
        <div v-if="mixPlayUrl && mixPlayingId === shot.shot_id" class="ev-mix-player">
          <div class="ev-mix-player-head">
            <strong>镜头 {{ shot.shot_index }} 合音预览</strong>
            <span v-if="mixPlayLoading" class="ev-hint">正在混流并加载…（纯 CPU，不占用显存）</span>
            <button class="btn ghost small" @click="stopMix">关闭预览</button>
          </div>
          <video
            :key="mixPlayUrl"
            :src="mixPlayUrl"
            controls
            playsinline
            preload="metadata"
            class="ev-mix-video"
            @canplay="onMixCanPlay"
            @loadedmetadata="onMixCanPlay"
            @error="onMixPlayError"
          ></video>
          <p class="ev-hint">
            临时文件：每次播放都会重新混流，不落库、不产生版本，也不会替换定稿视频。
          </p>
        </div>

        <!-- 播放失败提示挂在常驻区域：播放器已被卸载，原因仍必须让作者看见 -->
        <p v-if="mixPlayError && mixPlayErrorShotId === shot.shot_id" class="ev-error-text">
          {{ mixPlayError }}
        </p>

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
.ev-presets{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:10px}
.ev-mix-player{margin-top:10px;border:1px solid var(--border);border-radius:10px;padding:10px;background:var(--surface)}
.ev-mix-player-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-bottom:8px}
.ev-mix-video{width:100%;max-width:520px;border-radius:8px;background:#000;display:block}
.ev-error-text{margin:6px 0 0;font-size:11px;color:#c0392b;font-weight:600}
.ev-presets-label{font-size:11px;color:var(--text-secondary);font-weight:600}
.ev-chip{border:1px solid var(--border);background:var(--surface);color:var(--text-secondary);border-radius:999px;padding:5px 12px;font-size:11px;cursor:pointer;transition:all .15s}
.ev-chip:hover:not(:disabled){border-color:var(--accent);color:var(--accent)}
.ev-chip.active{background:var(--accent);border-color:var(--accent);color:#fff;font-weight:600}
.ev-chip:disabled{opacity:.5;cursor:not-allowed}
.ev-missing{margin-top:16px;border:1px solid var(--border);border-radius:10px;padding:14px;background:var(--page)}
.ev-missing-head{display:flex;justify-content:space-between;gap:12px;align-items:flex-start;flex-wrap:wrap}
.ev-missing-head strong{font-size:13px}
.ev-missing-head p{margin:4px 0 0}
.ev-missing-actions{display:flex;gap:8px;flex-wrap:wrap}
.ev-missing-summary{font-size:12px;margin:10px 0 0;padding:8px 11px;border-radius:8px;line-height:1.65}
.ev-missing-summary.ok{background:#edf8f2;color:#236a47}
.ev-missing-summary.warn{background:#fff6e7;color:#a15d16}
.ev-missing-failed{color:#a3271f}
.ev-missing-list{list-style:none;padding:0;margin:10px 0 0;display:flex;flex-direction:column;gap:6px}
.ev-missing-list li{display:flex;gap:9px;flex-wrap:wrap;align-items:baseline;font-size:11px;padding:7px 10px;border-radius:7px;background:var(--surface);border-left:3px solid var(--border)}
.ev-missing-list li.danger{border-left-color:#c0392b}
.ev-missing-list li.warn{border-left-color:#d9a441}
.ev-missing-index{font-weight:700}
.ev-missing-status{color:#a3271f;font-weight:600}
.ev-missing-list li.warn .ev-missing-status{color:#a15d16}
.ev-missing-reason{color:var(--text-secondary);flex:1 1 220px}
.ev-missing-hint{color:var(--text-tertiary);flex:1 1 100%;line-height:1.55}
.ev-missing-job{color:var(--accent);flex:1 1 100%}
.ev-missing-actions-inline{flex:0 0 auto;margin-left:auto}
.ev-missing-actions-inline .btn{white-space:nowrap}
.ev-shot-voice{display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin:8px 0 2px;padding:8px 10px;background:var(--page);border-radius:8px}
.ev-shot-voice label{display:flex;align-items:center;gap:7px;font-size:11px;color:var(--text-secondary);flex:1 1 260px;margin:0}
.ev-shot-voice select{flex:1 1 200px;min-height:30px;font-size:11px;margin:0}
.ev-shot-voice .ev-hint{margin:0;flex:1 1 100%}
.ev-shot-voice strong{color:var(--accent)}
.ev-mix-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:8px}
.ev-fill-result{margin-top:12px;border-top:1px dashed var(--border);padding-top:10px}
.ev-fill-head{display:flex;gap:10px;align-items:center;flex-wrap:wrap}
.ev-fill-list{list-style:none;padding:0;margin:6px 0 0;display:flex;flex-direction:column;gap:4px;font-size:11px}
.ev-fill-list li{padding:4px 8px;border-radius:6px;line-height:1.6}
.ev-fill-list li.ok{background:#edf8f2;color:#236a47}
.ev-fill-list li.warn{background:#fff6e7;color:#a15d16}
.ev-fill-list li.danger{background:#fdecea;color:#a3271f}
.ev-mix-block{margin-top:8px;font-size:11px;background:#fff6e7;border:1px solid #eed9ac;border-radius:8px;padding:9px 11px;color:#a15d16}
.ev-mix-block ul{margin:5px 0;padding-left:16px;line-height:1.7}
.ev-mix-ready{margin-top:8px;font-size:11px;color:#236a47;display:flex;gap:8px;flex-wrap:wrap;align-items:baseline}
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
/* T12：从步骤 1 跳过来时高亮定位到的那一镜，让作者一眼确认「就是这个镜头」 */
.ev-shot.focused{border-color:var(--accent);box-shadow:0 0 0 2px var(--accent-soft)}
.ev-shot.focused .ev-index{color:var(--accent)}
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
/* T12：0 镜头前置引导卡（不再是「一句无可操作的空话」） */
.ev-empty-guide{
  display:flex;flex-direction:column;align-items:center;gap:10px;
  padding:38px 24px;margin-top:14px;text-align:center;
  border:1px dashed var(--border-strong);border-radius:12px;background:var(--surface);
}
.ev-empty-guide strong{font-size:14px;color:var(--text)}
.ev-empty-guide p{margin:0;max-width:620px;line-height:1.75;font-size:12px}
.ev-empty-guide .ev-hint{font-size:11px}
.ev-empty-actions{display:flex;gap:8px;flex-wrap:wrap;justify-content:center;margin-top:2px}
/* 逐镜双向联动操作区：编辑分镜 / 单镜精调与上面主操作栏同排但视觉弱化 */
.ev-shot-link{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:10px;padding-top:10px;border-top:1px dashed var(--border-light)}
.ev-shot-link .ev-hint{flex:1 1 220px;min-width:0}
.btn.small{font-size:11px;padding:7px 11px}
@media(max-width:1000px){.ev-form{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style>
