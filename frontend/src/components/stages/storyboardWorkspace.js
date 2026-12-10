/**
 * T11 · 分镜制作工作台的纯函数工具箱（无 DOM / 无网络 / 无存储，方便 node --test 单测）。
 *
 * 为什么需要它：
 *   「分镜与配音」（后端 stage 6）在 UI 上其实是**两个先后有序的子步骤**：
 *     步骤 1 · 分镜镜头  → 步骤 2 · 角色配音（并把配音真实时长同步回镜头）
 *   过去这块状态判定散落在 ``StoryboardStage.vue`` / ``EpisodeVoicePanel.vue``
 *   的模板里，读错字段名**不会抛错**，只会静默渲染成「0 已配音」「配音完整」
 *   之类的假进度。这里把「后端字段 → 人话」这层翻译一次性收敛成纯函数，
 *   组件只负责渲染，契约测试负责钉死口径。
 *
 * 纪律（与 voiceMix.js 保持一致）：
 *   1. 不猜字段。所有文案由后端返回的 ``has_dialogue`` / ``selected_voice_id`` /
 *      ``needs_sync`` / ``active_job`` / ``last_job`` 直接决定；
 *   2. 不知道就说不知道。时长未知保留 ``null``，绝不伪造 0；
 *   3. 配音总览没拿到（``null`` / 请求失败）时 ``voiceDataLoaded === false``，
 *      计数一律置 0，徽章显示可操作提示，绝不渲染「0 / N 已配音」误导作者；
 *   4. 无台词的镜头是 ``silent``（无台词·无需配音），**不是**「未配音」——
 *      否则作者会被引导去给一个本来就没台词的镜头配音；
 *   5. 「时长待同步」只属于**有台词且已定稿**的镜头。后端 ``_timing_row`` 在
 *      没有定稿版本时会回退用「最新版本」算 timing，于是未定稿镜头也会拿到
 *      ``needs_sync === true``；原样透出就会出现「已配音 0/1 镜 · 1 镜待同步」
 *      这种自相矛盾的进度，还会诱导下游给未定稿/无台词镜头挂「同步时长」按钮。
 */

/**
 * 步骤 3 内部的两个子步骤（顺序即真实制作顺序）。
 *
 * ``step`` 是展示序号，``key`` 是状态机键，``label`` 给标签页，``short`` 给副标题。
 * 之所以显式声明顺序：分镜镜头必须先存在，角色配音才有对象可对齐。
 */
export const STORYBOARD_TABS = [
  { key: 'shots', step: 1, label: '步骤 1 · 分镜镜头', short: '生成与编辑镜头' },
  { key: 'voices', step: 2, label: '步骤 2 · 角色配音', short: '配音与时长关联' },
];

/** 子步骤 key 白名单（未知枚举一律安全回退，不抛错）。 */
const TAB_KEYS = STORYBOARD_TABS.map((tab) => tab.key);

/**
 * 镜头配音关联状态的稳定枚举。
 *
 * ``tone`` 只表达视觉语气（ok / warn / danger / running / muted / idle），
 * 组件按它上色，不解析中文串；``label`` 是给人看的文案。
 */
export const SHOT_VOICE_STATUS = {
  running: { label: '配音中', tone: 'running' },
  silent: { label: '无台词', tone: 'muted' },
  needs_sync: { label: '已配音·待同步时长', tone: 'warn' },
  ready: { label: '已定稿配音', tone: 'ok' },
  unselected: { label: '有版本未定稿', tone: 'warn' },
  failed: { label: '配音失败', tone: 'danger' },
  unvoiced: { label: '未配音', tone: 'idle' },
};

/** 进行中的任务状态（与后端 GenerationJob.status 枚举一致）。 */
const ACTIVE_JOB_STATUSES = ['pending', 'running'];

/** 有限数字才可信；其余（undefined / null / '' / NaN / Infinity）一律返回 null。 */
function finiteNumber(value) {
  if (value === null || value === undefined || value === '') return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

/** 非负有限数字，用于时长累加（非法值既不累加也不报错）。 */
function nonNegativeNumber(value) {
  const n = finiteNumber(value);
  return n !== null && n >= 0 ? n : null;
}

/** 字符串字段归一化：非字符串 → ''，避免 ``undefined.trim()`` 抛错。 */
function safeString(value) {
  return typeof value === 'string' ? value : '';
}

/**
 * 取「是否有台词」。
 *
 * 后端 ``episode_voices`` 一定下发布尔 ``has_dialogue``（``bool(line)``）。
 * 只有在字段缺失（老快照 / 手写夹具）时才用 ``dialogue`` 文本兜底推导；
 * 两者都缺失时**默认按「有台词」处理**——宁可提示作者去配音，也不能把
 * 一个真有台词的镜头静默标成「无台词·无需配音」而藏掉缺失。
 */
function resolveHasDialogue(raw) {
  if (typeof raw?.has_dialogue === 'boolean') return raw.has_dialogue;
  if (typeof raw?.dialogue === 'string') return raw.dialogue.trim().length > 0;
  return true;
}

/**
 * 单个镜头配音状态的优先级判定（顺序即契约，改动必须同步改测试）。
 *
 *   1. 进行中任务（pending / running）→ running：「配音中」
 *   2. 明确无台词 → silent：优先于其它一切，避免让作者给空镜配音
 *   3. 已定稿 + 时长待同步 → needs_sync
 *   4. 已定稿 → ready
 *   5. 有版本但都没定稿 → unselected（可操作：去定稿）
 *   6. 最近一次任务失败 → failed
 *   7. 其余 → unvoiced
 *
 * 为什么「进行中」排第一：任务跑着的时候下面任何结论都是过期快照，
 * 显示「未配音」会让作者重复点击生成，凭空产生重复任务。
 * 为什么「无台词」排在「已配音」之前：无台词镜头即使手里有历史音频，
 * 也不该被算进「已配音 X/Y 镜」的分子，否则进度会莫名其妙超过 100%。
 */
function resolveVoiceStatus(raw, hasDialogue, selectedVoiceId, needsSync, voiceCount) {
  const jobStatus = safeString(raw?.active_job?.status);
  if (ACTIVE_JOB_STATUSES.includes(jobStatus)) return 'running';
  if (hasDialogue === false) return 'silent';
  if (selectedVoiceId && needsSync === true) return 'needs_sync';
  if (selectedVoiceId) return 'ready';
  if (voiceCount > 0) return 'unselected';
  if (safeString(raw?.last_job?.status) === 'failed') return 'failed';
  return 'unvoiced';
}

/**
 * 「这条镜头真的有一处可执行的时长同步动作吗？」
 *
 * 单一真值来源，``status`` 与 ``needsSync`` 都从它派生，保证两者永不自相矛盾。
 *
 * 为什么不能直接用后端下发的 ``needs_sync``：``_timing_row`` 在镜头没有定稿
 * 版本时会 ``_selected_voice`` 回退到「最新候选版本」再算 timing，于是
 * 「未定稿」甚至「无台词但存有历史音频」的镜头也会拿到 ``needs_sync === true``。
 * 那不是一处可执行动作——真正要先做的是「去定稿」或「本来就无需配音」。
 * 原样透出会让整集徽章出现「已配音 0/1 镜 · 1 镜待同步」的矛盾文案，
 * 并诱导后续给未定稿镜头挂同步按钮（点了也只会同步一个没人选的音轨）。
 *
 * 副作用边界：只收敛这个**布尔结论**，后端实测的 ``voice_duration`` /
 * ``suggested_shot_duration`` / ``duration_delta`` 仍原样保留给组件展示，
 * 不伪造、不归零。
 */
function resolveNeedsSync(hasDialogue, selectedVoiceId, rawNeedsSync) {
  if (hasDialogue === false) return false;
  if (!selectedVoiceId) return false;
  return rawNeedsSync === true;
}

/**
 * 把 ``GET /episodes/{id}/voices`` 的单个 ``shots[]`` 元素归一化为视图模型。
 *
 * 真实字段（见 backend/app/services/voice_generation_service.py:episode_voices）：
 *   { shot_id, shot_index, duration, dialogue, has_dialogue, character_name,
 *     recommended_voice, voices[], selected_voice_id, active_job, last_job,
 *     timing, voice_duration, suggested_shot_duration, duration_delta, needs_sync }
 *
 * 返回值对空输入也安全（``normalizeShotVoiceLink()`` 不抛错），未知时长保留 null。
 */
export function normalizeShotVoiceLink(voiceShot) {
  const raw = voiceShot && typeof voiceShot === 'object' ? voiceShot : {};
  const timing = raw.timing && typeof raw.timing === 'object' ? raw.timing : {};
  const voices = Array.isArray(raw.voices) ? raw.voices : [];
  const hasDialogue = resolveHasDialogue(raw);
  const selectedVoiceId = raw.selected_voice_id ? String(raw.selected_voice_id) : '';
  // 后端原值：可能来自「未定稿回退最新版本」的 timing，仅作候选，不当结论用
  const rawNeedsSync = raw.needs_sync === true || timing.needs_sync === true;
  // 收敛后的可执行结论（见 resolveNeedsSync 注释）：无台词/未定稿一律 false
  const needsSync = resolveNeedsSync(hasDialogue, selectedVoiceId, rawNeedsSync);
  const selectedVersionRecord = selectedVoiceId
    ? voices.find((item) => item && String(item.id) === selectedVoiceId)
    : null;
  const status = resolveVoiceStatus(
    raw,
    hasDialogue,
    selectedVoiceId,
    needsSync,
    voices.length
  );
  const meta = SHOT_VOICE_STATUS[status];

  return {
    // 主键：兼容只下发 shot_id 的老结构，缺失时给空串而不是 undefined
    shotId: raw.shot_id ? String(raw.shot_id) : '',
    shotIndex: finiteNumber(raw.shot_index),
    status,
    label: meta.label,
    tone: meta.tone,
    hasDialogue,
    selectedVoiceId,
    // 选定稿版本号：只在 voices 里真找到才算，找不到就是 null（不猜「最新版本」）
    selectedVersion: selectedVersionRecord ? finiteNumber(selectedVersionRecord.version) : null,
    voiceCount: voices.length,
    // 时长一律「未知即 null」，绝不写 0 冒充「0 秒配音」
    voiceDuration: nonNegativeNumber(raw.voice_duration ?? timing.voice_duration),
    suggestedShotDuration: nonNegativeNumber(
      raw.suggested_shot_duration ?? timing.suggested_shot_duration
    ),
    shotDuration: nonNegativeNumber(raw.duration ?? timing.shot_duration),
    durationDelta: finiteNumber(raw.duration_delta ?? timing.duration_delta),
    // 语义 = 「存在一处可执行的时长同步动作」，即 有台词 + 已定稿 + 后端判定不一致。
    // 未定稿/无台词镜头即使后端 needs_sync=true（回退最新版本算的）也是 false。
    needsSync,
    activeJobStatus: raw.active_job ? safeString(raw.active_job.status) || null : null,
    activeJobMessage: raw.active_job ? safeString(raw.active_job.progress_message) || null : null,
    characterName: safeString(raw.character_name) || null,
    recommendedVoice: safeString(raw.recommended_voice) || null,
    lastJobError: safeString(raw.last_job?.error_message || raw.last_job_error) || null,
  };
}

/**
 * 整集配音总览 → 以 ``shot_id`` 为键的归一化字典。
 *
 * payload 为空、``shots`` 不是数组、元素缺 ``shot_id`` 时都安全跳过
 * （返回 ``{}`` 而不是抛错），组件据此判断「有没有真实的配音数据」。
 */
export function buildShotVoiceLinkMap(episodeVoicesPayload) {
  const shots =
    episodeVoicesPayload && typeof episodeVoicesPayload === 'object'
      ? episodeVoicesPayload.shots
      : null;
  if (!Array.isArray(shots)) return {};

  const map = {};
  for (const item of shots) {
    const link = normalizeShotVoiceLink(item);
    if (!link.shotId) continue; // 没有主键的脏数据不能进字典，否则整集进度会漂
    map[link.shotId] = link;
  }
  return map;
}

/** 取镜头的稳定 id（``/episodes/{id}`` 用 ``id``；部分总览用 ``shot_id``）。 */
function shotKey(shot) {
  if (!shot || typeof shot !== 'object') return '';
  const key = shot.id ?? shot.shot_id;
  return key ? String(key) : '';
}

/**
 * 整集分镜配音进度汇总（模板只需要读这几个字段，不再自己拼口径）。
 *
 * 关键点：
 *   * ``voiceDataLoaded`` 只在**真的拿到**配音总览时为 true。``null`` /
 *     ``undefined`` / 请求失败（组件传 null）/ 非对象一律 false，此时所有
 *     计数为 0，徽章显示「需先制作分镜」或「点击进入配音」，绝不渲染
 *     「已配音 0 / N 镜」这种看起来像「配音完整」的假进度；
 *   * 无台词镜头计入 ``silentShotCount``，**不**进分母 ``dialogueShotCount``，
 *     也不进 ``unvoicedShotCount``；
 *   * 分母是「有台词的镜头数」而不是总镜头数：否则一集 10 镜里 6 镜无台词时，
 *     进度永远停在 4/10，作者会以为还差 6 条配音。
 */
export function summarizeStoryboardVoiceProgress(shots, episodeVoicesPayload) {
  const shotList = Array.isArray(shots) ? shots : [];
  const shotCount = shotList.length;

  let totalDuration = 0;
  for (const shot of shotList) {
    const value = nonNegativeNumber(shot?.duration);
    if (value !== null) totalDuration += value;
  }
  totalDuration = Math.round(totalDuration * 1000) / 1000;

  const readyForVoices = shotCount > 0;
  const voiceDataLoaded =
    !!episodeVoicesPayload &&
    typeof episodeVoicesPayload === 'object' &&
    Array.isArray(episodeVoicesPayload.shots);

  let dialogueShotCount = 0;
  let silentShotCount = 0;
  let voicedShotCount = 0;
  let unvoicedShotCount = 0;
  let needsSyncCount = 0;
  let activeJobCount = 0;

  if (voiceDataLoaded) {
    const linkMap = buildShotVoiceLinkMap(episodeVoicesPayload);
    for (const shot of shotList) {
      const key = shotKey(shot);
      const link = key ? linkMap[key] : null;
      // 总览里缺这一镜时不伪造「已配音」，按镜头自身的台词字段判定
      const hasDialogue = link ? link.hasDialogue : resolveHasDialogue(shot);
      if (hasDialogue === false) {
        silentShotCount += 1;
        continue;
      }
      dialogueShotCount += 1;
      if (!link) {
        unvoicedShotCount += 1;
        continue;
      }
      if (link.selectedVoiceId) voicedShotCount += 1;
      else unvoicedShotCount += 1;
      // 与单镜状态严格一致：只有已定稿（有台词 + 有 selected_voice_id）才可能待同步，
      // 保证 needsSyncCount <= voicedShotCount，永不出现「0/N 已配音 · K 镜待同步」。
      if (link.needsSync && link.hasDialogue && link.selectedVoiceId) needsSyncCount += 1;
      if (link.activeJobStatus && ACTIVE_JOB_STATUSES.includes(link.activeJobStatus)) {
        activeJobCount += 1;
      }
    }
  }

  let voicesTabBadge;
  // 顺序即口径：先看有没有镜头，再看配音总览加载了没有。
  // 反过来写的话，当配音总览返回合法的空 ``shots: []``、而本集一个镜头都
  // 没有时会掉进「全无台词」分支显示「本集无台词」——那是「分镜做完了但
  // 没台词」的意思，与「还没做分镜」完全相反，必须避免。
  if (shotCount === 0) {
    voicesTabBadge = '需先制作分镜';
  } else if (!voiceDataLoaded) {
    // 未加载 ≠ 0 已配音：这里只给可操作提示
    voicesTabBadge = '点击进入配音';
  } else if (dialogueShotCount === 0) {
    voicesTabBadge = '本集无台词';
  } else {
    voicesTabBadge = `已配音 ${voicedShotCount}/${dialogueShotCount} 镜`;
    if (needsSyncCount > 0) voicesTabBadge += ` · ${needsSyncCount} 镜待同步`;
  }

  const shotsTabBadge = shotCount > 0 ? `${shotCount} 镜 · ${totalDuration} 秒` : '待生成分镜';

  let nextStepHint;
  if (shotCount === 0) {
    nextStepHint = '先生成分镜镜头，再进入角色配音';
  } else if (!voiceDataLoaded) {
    nextStepHint = '配音总览尚未加载，进入步骤 2 后会自动读取';
  } else if (dialogueShotCount === 0) {
    nextStepHint = '本集没有台词镜头，可跳过角色配音直接进入画面定稿';
  } else if (activeJobCount > 0) {
    nextStepHint = `${activeJobCount} 个镜头的配音正在生成，完成后可定稿并同步时长`;
  } else if (unvoicedShotCount > 0) {
    nextStepHint = `还有 ${unvoicedShotCount} 个有台词镜头没有定稿配音`;
  } else if (needsSyncCount > 0) {
    nextStepHint = `${needsSyncCount} 个镜头的配音时长与镜头不一致，建议同步`;
  } else {
    nextStepHint = '配音已就绪，可进入画面定稿';
  }

  return {
    shotCount,
    totalDuration,
    readyForVoices,
    voiceDataLoaded,
    dialogueShotCount,
    silentShotCount,
    voicedShotCount,
    unvoicedShotCount,
    needsSyncCount,
    activeJobCount,
    shotsTabBadge,
    voicesTabBadge,
    nextStepHint,
  };
}

/**
 * 子步骤初始落点判定。
 *
 * 优先级（顺序即契约）：
 *   1. ``requestedTab`` 合法 → 用它（用户主动点「步骤 2」必须能进去，
 *      哪怕本集还没有镜头，此时页面负责显示前置引导而不是空白）；
 *   2. 本集没有镜头（``shotCount <= 0``）→ 强制 ``shots``，
 *      避免上次持久化停在 ``voices`` 时刷新/切集陷入空配音页；
 *   3. ``persistedTab`` 合法 → 恢复上次停留的合法子步骤；
 *   4. 其余（未知枚举 / 缺失 / 脏字符串）→ ``shots`` 安全回退。
 */
export function resolveStoryboardTab({ requestedTab = '', persistedTab = '', shotCount = 0 } = {}) {
  if (TAB_KEYS.includes(requestedTab)) return requestedTab;
  const count = Number(shotCount);
  if (!Number.isFinite(count) || count <= 0) return 'shots';
  if (TAB_KEYS.includes(persistedTab)) return persistedTab;
  return 'shots';
}

/** characters 字段归一化：数组 / JSON 串 / 逗号串都能吃，去空、去重、排序后比对。 */
function normalizeCharacters(value) {
  let list = [];
  if (Array.isArray(value)) {
    list = value;
  } else if (typeof value === 'string') {
    const text = value.trim();
    if (!text) return [];
    if (text.startsWith('[')) {
      try {
        const parsed = JSON.parse(text);
        list = Array.isArray(parsed) ? parsed : text.split(/[、,，]/);
      } catch {
        list = text.split(/[、,，]/);
      }
    } else {
      list = text.split(/[、,，]/);
    }
  }
  const cleaned = list
    .map((item) => (typeof item === 'string' ? item.trim() : String(item ?? '').trim()))
    .filter(Boolean);
  // 去重 + 排序：角色名列表里重复项没有任何语义，`['林墨','林墨']` 与
  // `['林墨']` 必须判定为「未改动」，否则作者每次点保存后都会看到假的
  // 「有未保存改动」提示，最终学会无视它——提示一旦不可信就等于没有。
  return [...new Set(cleaned)].sort();
}

/** 文本归一化：非字符串 → ''；去首尾空白并统一换行，纯空白差异不算改动。 */
function normalizeText(value) {
  if (typeof value !== 'string') return '';
  return value.replace(/\r\n?/g, '\n').trim();
}

/** 数值归一化：'' / null / undefined → null，避免「空输入」被当成 0 改动。 */
function normalizeNumberValue(value) {
  return finiteNumber(value);
}

/** 参与脏检测的可编辑字段（与 StoryboardStage.vue 的「保存当前镜头」表单一一对应）。 */
export const SHOT_DRAFT_FIELDS = [
  'scene',
  'camera',
  'duration',
  'characters',
  'action',
  'dialogue',
  'visual_prompt',
];

/**
 * 步骤 1 → 步骤 2 之前：当前镜头是否有**未保存**的改动。
 *
 * 为什么必须拦：配音是拿 ``dialogue`` 去合成的。作者改了台词却没保存就切到
 * 步骤 2 配音，生成出来的会是**旧台词**的音频，而界面上显示的却是新台词——
 * 这种「错配」在生产环境里极难被发现，只能靠切步骤前拦一道。
 *
 * 归一化规则（顺序与空白都不算改动）：
 *   * 字符串：去首尾空白、统一 ``\r\n`` → ``\n``；
 *   * 数值：``''``/``null``/``undefined`` → ``null``，其余取 Number；
 *   * ``characters``：数组 / JSON 串 / 顿号逗号串统一成「去空 + 去重 + 排序」的数组；
 *   * 任一侧缺失一律按空值处理，不会因为字段不存在就误报「有改动」。
 */
export function isShotDraftDirty(baselineShot, currentShot) {
  const baseline = baselineShot && typeof baselineShot === 'object' ? baselineShot : {};
  const current = currentShot && typeof currentShot === 'object' ? currentShot : {};

  for (const field of SHOT_DRAFT_FIELDS) {
    if (field === 'characters') {
      const a = normalizeCharacters(baseline.characters ?? baseline.characters_json);
      const b = normalizeCharacters(current.characters ?? current.characters_json);
      if (a.length !== b.length || a.some((item, i) => item !== b[i])) return true;
      continue;
    }
    if (field === 'duration') {
      const a = normalizeNumberValue(baseline.duration);
      const b = normalizeNumberValue(current.duration);
      // null 与 null 相等；null 与 0 是不同的输入（后者是显式写入 0 秒）
      if (a !== b) return true;
      continue;
    }
    if (normalizeText(baseline[field]) !== normalizeText(current[field])) return true;
  }
  return false;
}

/**
 * 跨子步骤「跳到某个镜头配音」的目标校验。
 *
 * 场景：作者在步骤 2 的总览里点「镜头 07」想回到步骤 1 修台词，或在深链
 * ``?shot=shot_xxx`` 里带了个已删除/别的剧集的镜头。目标不在当前 ``shots``
 * 里时必须返回 ``''``，让调用方回退到第一个镜头，**绝不**把无效 id 塞进
 * ``selectedId``（那会渲染出空白详情页且没有任何错误提示）。
 *
 * 兼容 ``id`` 与 ``shot_id`` 两种主键拼法（不同接口下发不同字段）。
 */
export function resolveVoiceJumpTarget(shots, targetShotId) {
  if (!Array.isArray(shots)) return '';
  if (targetShotId === null || targetShotId === undefined) return '';
  const wanted = String(targetShotId).trim();
  if (!wanted) return '';
  const found = shots.find((shot) => {
    const key = shotKey(shot);
    return key !== '' && key === wanted;
  });
  if (!found) return '';
  return shotKey(found) || wanted;
}

// =====================================================================
// T18 · 分镜配音面板：逐行台词/旁白视图模型 + 音效解析归一化
// ---------------------------------------------------------------------
// 为什么这些是「纯函数」而不是写在组件里：
//   * 面板按行渲染并按下标回写，字段读错不会抛错，只会把旁白渲染成对白、
//     把「缺失音效」渲染成绿灯——静默错，最难查；
//   * 后端字段（lines / sfx_tags / resolved_count …）与面板视图模型之间
//     只允许有一条映射口径，由 UI 契约测试锁死。
// =====================================================================

/** 行类型枚举：与后端 episode_service.normalize_audio_lines 保持一致。 */
export const AUDIO_LINE_TYPES = ['dialogue', 'narration'];

/** 音效标签解析状态：与后端 sfx_service 的四种状态逐字对齐。 */
export const SFX_STATUS = {
  RESOLVED: 'resolved',
  MISSING: 'missing',
  FILE_MISSING: 'file_missing',
  NOT_AUDIO: 'not_audio',
};

/** 失败状态 → 面板中文标签（未知状态另走「未解析」分支，绝不伪装命中）。 */
const SFX_STATUS_LABEL = {
  [SFX_STATUS.MISSING]: '音效库缺失',
  [SFX_STATUS.FILE_MISSING]: '文件丢失',
  [SFX_STATUS.NOT_AUDIO]: '非音频素材',
};

/**
 * 统一行类型（后端会 strip().lower()，历史脏数据可能带大写/空白）。
 * 未知类型返回空串，由调用方决定兜底口径，绝不默认当成对白。
 */
export function normalizeLineType(value) {
  const text = safeString(value).trim().toLowerCase();
  return AUDIO_LINE_TYPES.includes(text) ? text : '';
}

/**
 * 从结构化音频行派生展示用 `dialogue`（与后端 `episode_service.derive_dialogue` 同口径）。
 *
 * **只收对白行**：旁白 / 内心独白（narration）绝不进入 `dialogue`——下游配音、
 * 字幕与导出都按「有没有台词」判断，把旁白混进来会凭空多出一句台词。
 * 多条对白用 `；` 拼接，无对白返回 `null`（保存时随请求体显式下发 null，
 * 后端据此把只剩旁白的镜头展示字段一并清空，不残留过期旧对白）。
 *
 * 注意与 `deriveLineFromDialogue` 方向相反：那个是「dialogue → 行」（旧数据
 * 兼容），这个是「行 → dialogue」（保存时回写）。
 */
export function derivedDialogue(lines) {
  const rows = Array.isArray(lines) ? lines : [];
  const parts = rows
    .filter((row) => row && typeof row === 'object')
    .filter((row) => normalizeLineType(row.type) === 'dialogue')
    .map((row) => {
      const character = safeString(row.character).trim();
      const text = safeString(row.text).trim();
      if (!text) return '';
      return character ? `${character}：${text}` : text;
    })
    .filter(Boolean);
  return parts.length ? parts.join('；') : null;
}

/**
 * 从旧 dialogue 字符串派生一行（与后端 normalize_audio_lines 同口径）。
 *
 * 拆成纯函数是为了让「面板展示」与「生成前置条件」共用一份判断：
 * 旧剧集只有 dialogue 时，前端若把它当「无台词」，生成按钮会变成死按钮。
 */
export function deriveLineFromDialogue(dialogue) {
  const text = safeString(dialogue).trim();
  if (!text) return null;
  // 兼容 "林墨：台词" / "林墨: 台词"，冒号前视为说话人。
  const match = text.match(/^([^：:\n]{1,24})[：:]\s*(.+)$/s);
  if (match) {
    const character = match[1].trim();
    const lineText = match[2].trim();
    if (lineText) {
      const isNarration = character === '旁白' || character.toLowerCase() === 'narrator';
      return {
        type: isNarration ? 'narration' : 'dialogue',
        character: isNarration ? null : character,
        text: lineText,
      };
    }
  }
  return { type: 'dialogue', character: null, text };
}

/**
 * 面板音色值 → 可读标签。
 *
 * 音色列表来自 /voice-voices，但历史行里的 voice 可能只是名称字符串，也可能
 * 整行没写；两种情况都必须给出显式文案（缺失即「未指定音色」），不允许渲染
 * 成空单元格让人以为已配好。
 */
export function voiceLabel(voice) {
  if (voice && typeof voice === 'object') {
    return safeString(voice.name || voice.voice_name || voice.id || voice.voice_id) || '未指定音色';
  }
  return safeString(voice) || '未指定音色';
}

function normalizeVoiceValue(voice) {
  if (voice === null || voice === undefined || voice === '') return '';
  if (typeof voice === 'object') {
    return safeString(voice.id || voice.voice_id || voice.name || voice.voice_name);
  }
  return safeString(voice);
}

/**
 * 镜头 lines → 面板逐行视图模型。
 *
 * 每项固定包含 type/character/text/voice/fallback_reason（契约字段）以及：
 *   * index：后端行下标（保存时按下标回写，不能用过滤后的数组下标）；
 *   * id：稳定 key，避免编辑时输入框串行；
 *   * badge：lineTypeBadge 的中文徽章；
 *   * synthesizable：文本非空白且行类型合法，只有这些行会被真正配音；
 *   * characterMissing：说话人无角色档案时的降级标记（由调用方档案表填充）。
 *
 * 空/脏输入一律返回 []：面板据空数组渲染「该镜为纯画面镜头」，不报错。
 */
export function normalizeAudioLines(shot, options = {}) {
  const source = shot && typeof shot === 'object' ? shot : {};
  const characterSet =
    options && Array.isArray(options.characters)
      ? new Set(options.characters.map((name) => safeString(name)))
      : null;
  const rawLines = Array.isArray(source.lines) ? source.lines : [];

  const lines = [];
  rawLines.forEach((raw, index) => {
    if (!raw || typeof raw !== 'object') return; // 行级脏数据直接跳过，不打断整份视图
    const type = normalizeLineType(raw.type);
    const text = safeString(raw.text).trim();
    const character = safeString(raw.character).trim() === '' ? null : safeString(raw.character).trim();
    if (!type && !text) return; // 既无类型也无文本的行是纯噪声
    const line = {
      index,
      type: type || 'narration',
      character,
      text,
      voice: normalizeVoiceValue(raw.voice ?? raw.voice_id ?? raw.voice_name),
      fallback_reason: safeString(raw.fallback_reason || raw.fallbackReason || raw.notice),
    };
    lines.push({ ...line, id: `line-${index}-${lines.length}`, derived: false });
  });

  // 与后端 normalize_audio_lines 一致：lines 为空（None / [] / 脏类型）时回落到 dialogue。
  if (lines.length === 0) {
    const derived = deriveLineFromDialogue(source.dialogue);
    if (derived) {
      lines.push({
        index: 0,
        id: 'line-0-derived',
        type: derived.type,
        character: derived.character,
        text: derived.text,
        voice: normalizeVoiceValue(source.recommended_voice || source.voice),
        fallback_reason: '',
        derived: true,
      });
    }
  }

  return lines.map((line) => ({
    ...line,
    badge: lineTypeBadge(line),
    synthesizable: Boolean(line.text && line.text.trim()) && Boolean(normalizeLineType(line.type)),
    characterMissing: Boolean(
      characterSet && line.type === 'dialogue' && (!line.character || !characterSet.has(line.character))
    ),
  }));
}

/**
 * 行类型徽章：dialogue → 对白；narration 有角色 → 内心独白；
 * narration 无角色 → 旁白；未知/脏输入 → 未识别行（绝不冒充对白）。
 */
export function lineTypeBadge(line) {
  const row = line && typeof line === 'object' ? line : {};
  const type = normalizeLineType(row.type);
  const character = safeString(row.character).trim();
  if (type === 'dialogue') return '对白';
  if (type === 'narration') return character ? '内心独白' : '旁白';
  return '未识别行';
}

/**
 * 后端 resolve_shot_sfx 响应 → 面板视图模型。
 *
 * 契约：resolved / missing / fileMissing / notAudio / unresolved 必须全部暴露
 * 为**数值**的 camelCase 字段（UI 契约测试据此锁定）。关键防线：未知状态既
 * 不能计入 resolved（假绿灯），也不能被丢弃——一律落进 unresolved 并让面板
 * 给出「去上传音效」引导。计数优先采信后端下发的数值，缺失时才按行统计。
 */
export function normalizeSfxResolution(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const rawItems = Array.isArray(raw.items) ? raw.items : [];

  const items = rawItems
    .filter((item) => item && typeof item === 'object')
    .map((item) => {
      const status = safeString(item.status).trim().toLowerCase();
      const known = Object.values(SFX_STATUS).includes(status);
      const tag = safeString(item.tag);
      const resolved = status === SFX_STATUS.RESOLVED;
      return {
        tag,
        status: known ? status : 'unresolved',
        assetId: safeString(item.asset_id || item.assetId),
        mimeType: safeString(item.mime_type || item.mimeType),
        fileSize: typeof item.file_size === 'number' ? item.file_size : null,
        message: safeString(item.message),
        resolved,
        label: resolved ? '命中' : SFX_STATUS_LABEL[status] || '未解析',
      };
    });

  const pick = (backendKey, filter) => {
    const value = raw[backendKey];
    return typeof value === 'number' && Number.isFinite(value) && value >= 0
      ? value
      : items.filter(filter).length;
  };

  const counts = {
    resolved: pick('resolved_count', (item) => item.status === SFX_STATUS.RESOLVED),
    missing: pick('missing_count', (item) => item.status === SFX_STATUS.MISSING),
    fileMissing: pick('file_missing_count', (item) => item.status === SFX_STATUS.FILE_MISSING),
    notAudio: pick('not_audio_count', (item) => item.status === SFX_STATUS.NOT_AUDIO),
    unresolved: pick('unresolved_count', (item) => item.status === 'unresolved'),
  };

  const tags =
    Array.isArray(raw.tags) && raw.tags.length
      ? raw.tags.map((tag) => safeString(tag)).filter(Boolean)
      : items.map((item) => item.tag).filter(Boolean);

  const resolvedTags = new Set(items.filter((item) => item.resolved).map((item) => item.tag));
  // 未知状态必须让 ok=false，否则「部分标签解析不出声音」会被渲染成绿灯。
  const ok =
    tags.length === 0 ? true : tags.every((tag) => resolvedTags.has(tag)) && counts.unresolved === 0;

  return {
    shotId: safeString(raw.shot_id || raw.shotId),
    tags,
    items,
    resolvedCount: counts.resolved,
    missingCount: counts.missing,
    fileMissingCount: counts.fileMissing,
    notAudioCount: counts.notAudio,
    unresolvedCount: counts.unresolved,
    // 无标签镜头的空状态由 empty 表达（「该镜为纯画面镜头」），绝不报错。
    empty: tags.length === 0,
    ok,
    notes: Array.isArray(raw.notes) ? raw.notes.map((note) => safeString(note)).filter(Boolean) : [],
    degradedItems: items.filter((item) => !item.resolved),
  };
}

/**
 * 生成逐行配音的前置条件：至少一行**可合成**文本。
 *
 * 严格只读文本：空白行、或根本没有行（lines=[] 且 dialogue 为空）时返回
 * false，否则按钮会变成死按钮，或静默产出空音频。
 */
export function canGenerateLinesVoice(shot) {
  if (!shot || typeof shot !== 'object') return false;
  return normalizeAudioLines(shot).some((line) => line.synthesizable);
}

// =====================================================================
// T18 · 单镜原地更新（PUT /shots/{id}/production）配套纯函数
// ---------------------------------------------------------------------
// 为什么单独列一节：T18 前四轮失败的根因是「后端契约没闭环，前端绕路」。
// 现在后端补上了单镜更新接口 + 读接口逐行字段 + 行内音色落库，前端只允许
// 用**后端下发的口径**渲染，禁止再写死数字或自行推断音色归属。
// =====================================================================

/**
 * 上限口径的兜底值：仅当后端响应**没有**下发 max_* 时使用。
 *
 * 为什么还要有兜底值而不是留 undefined：面板要做「已满则禁用添加」的前置
 * 判断，若上限未知，按钮会变成永远可点的死按钮。兜底值必须与后端当前实现
 * **逐字相等**，并由 `test_voice_ui_contract.py` 直接读本文件做契约比对——
 * 曾经出现前端写 6、后端只收 3 的漂移，用户在第 4 个标签上永远保存失败。
 */
export const FALLBACK_MAX_AUDIO_LINES = 12;
export const FALLBACK_MAX_SFX_TAGS = 3;

/**
 * 从 `/shots/{id}/voices` 响应里解析面板所需的上下文与上限。
 *
 * 返回 `{projectId, maxAudioLines, maxSfxTags}`：
 *   * projectId 供父级漏传时自举（读角色档案 / 音效库 / 提交行编辑都要它）；
 *   * 上限优先采信后端下发，缺失才走兜底常量，不静默改成 Infinity。
 */
export function resolveLineContext(payload, fallback = {}) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const fromRawProject = safeString(raw.project_id || raw.projectId);
  const fromPropProject = safeString(fallback.projectId);
  const positiveInt = (value, base) => {
    const num = Number(value);
    return Number.isFinite(num) && num > 0 ? Math.floor(num) : base;
  };
  return {
    projectId: fromPropProject || fromRawProject,
    maxAudioLines: positiveInt(raw.max_audio_lines ?? raw.maxAudioLines, FALLBACK_MAX_AUDIO_LINES),
    maxSfxTags: positiveInt(raw.max_sfx_tags ?? raw.maxSfxTags, FALLBACK_MAX_SFX_TAGS),
  };
}

/**
 * 后端 `line_plan`（实时逐行音色计划）→ 面板逐行音色视图模型。
 *
 * 每项固定字段（UI 契约测试锁定）：`{sourceIndex, index, type, character, text,
 * voice, voiceSource, fallbackReason, duration, measured}`。空/脏输入返回 `[]`，
 * 面板据此显示「该镜暂无结构化音频行」，绝不伪造每行音色。
 *
 * 下标口径（T18 缺陷修复，契约测试锁定）：后端 `build_line_plan` 的 `source_index`
 * 是 **1 基**（第 1 行 = 1），而 `normalizeAudioLines` 产出的 `line.index` 是
 * **0 基**（第 1 行 = 0）。面板用 `linePlanBySource.get(line.index)` 取该行的实际
 * 音色，因此 `index` 必须与 `line.index` 同口径 = `sourceIndex - 1`；`sourceIndex`
 * 原样保留，供需要展示「第 N 行」或与后端字段对齐的场景使用。
 *
 * 两个已修的边界（契约测试锁定，避免「键撞车 / 键错位」这类静默错行）：
 *   * `source_index < 1` 不是合法的 1 基值（`Number.isInteger(0)` 为真，早先会被
 *     clamp 成 0 并与真正的第 1 行撞同一个 Map 键，导致音色/时长被静默覆盖）
 *     → 视同缺失，与 `normalizeAudioLines` 一致，只接受正整数；
 *   * 缺省 `source_index` 时用**原始数组位置**（过滤前）推导，而不是 `.filter()`
 *     之后的序号——`normalizeAudioLines` 的 `line.index` 取自未过滤的原始位置，
 *     用过滤后序号会在脏行之后整体错位一行。
 */
export function normalizeLinePlan(payload) {
  const raw = payload && typeof payload === 'object' ? payload : {};
  const rows = Array.isArray(raw.line_plan) ? raw.line_plan : [];
  // 第一遍：只认合法的 1 基正整数（0 / 负数 / 小数一律视同缺失）。
  const declared = rows.map((row) =>
    row && typeof row === 'object' && Number.isInteger(row.source_index) && row.source_index >= 1
      ? row.source_index
      : null
  );
  const taken = new Set(declared.filter((value) => value !== null));
  // 第二遍：缺省/非法 source_index 用「原始数组位置」推导（与 normalizeAudioLines 的
  // line.index 同源，脏行不会被吞掉序号），但若该值已被别的行显式占用，就顺延到
  // 下一个空位——否则两行会落在同一个 Map 键上，音色/时长被静默覆盖。
  let cursor = 1;
  const resolved = declared.map((value) => {
    if (value !== null) return value;
    while (taken.has(cursor)) cursor += 1;
    taken.add(cursor);
    return cursor;
  });
  return rows
    .map((row, position) => ({ row, position, sourceIndex: resolved[position] }))
    .filter(({ row }) => row && typeof row === 'object')
    .map(({ row, sourceIndex }) => {
      const duration = Number(row.duration);
      return {
        sourceIndex,
        // 0 基：与 normalizeAudioLines 的 line.index 对齐，供 linePlanBySource 直接命中。
        index: sourceIndex - 1,
        type: normalizeLineType(row.type) || 'narration',
        character: safeString(row.character).trim() || null,
        text: safeString(row.text),
        voice: normalizeVoiceValue(row.voice),
        voiceSource: safeString(row.voice_source || row.voiceSource) || 'unknown',
        fallbackReason: safeString(row.fallback_reason || row.fallbackReason),
        duration: Number.isFinite(duration) && duration >= 0 ? duration : null,
        measured: Boolean(row.measured) && Number.isFinite(duration),
      };
    });
}

/**
 * 任务里的逐行状态 → 面板进度视图模型（真实状态，不插值）。
 *
 * `perLineProgress` 恒为 false：逐行 TTS 没有可靠的行内进度回传，任何百分比
 * 都是伪造。面板因此只显示「已完成 N/M 行」或「第 N 行待生成」。
 */
export function normalizeLineState(job) {
  const raw = job && typeof job === 'object' ? job : {};
  const state = raw.line_state && typeof raw.line_state === 'object' ? raw.line_state : {};
  const plan = Array.isArray(raw.line_plan) ? raw.line_plan : [];
  const total = Number.isFinite(Number(state.total)) ? Number(state.total) : plan.length;
  const done = Number.isFinite(Number(state.done)) ? Number(state.done) : 0;
  const status = safeString(state.status || raw.status);
  const safeDone = Math.min(Math.max(done, 0), total);
  // 失败 / 已取消是显式终态：绝不能渲染成「N 行待生成」（那会把异常分支
  // 伪装成「还没开始」）。后端 line_state.failed / failed_lines 是权威来源，
  // 老后端没有该字段时按 status 兜底判定。
  const failed = typeof state.failed === 'boolean'
    ? state.failed
    : status === 'failed' || status === 'cancelled';
  return {
    total,
    done: safeDone,
    pending: failed ? 0 : Math.max(total - safeDone, 0),
    status,
    failed,
    failedLines: failed
      ? (Number.isFinite(Number(state.failed_lines)) ? Number(state.failed_lines) : Math.max(total - safeDone, 0))
      : 0,
    // 只有任务真正完成才认为「全部行已完成」，进行中一律如实标 false
    allDone: total > 0 && status === 'completed',
    perLineProgress: false,
  };
}

/**
 * 行编辑 → PUT /shots/{id}/production 的请求体（最小字段集）。
 *
 * 只发本次真正改动过的部分：`lines` 为 `null` 时**不写该键**（后端据此
 * 保留原有音频行），`[]` 才表示显式清空。这样「只改音效标签」绝不会把
 * 台词清空——这是 T18 前几轮最容易犯的数据污染。
 */
export function buildShotLinesPayload(lines, sfx, dialogue = null) {
  const payload = {};
  if (lines !== null && lines !== undefined) {
    payload.lines = (Array.isArray(lines) ? lines : [])
      .map((line) => {
        const row = line && typeof line === 'object' ? line : {};
        const type = normalizeLineType(row.type) || 'narration';
        const character = safeString(row.character).trim();
        const text = safeString(row.text).trim();
        const voice = normalizeVoiceValue(row.voice);
        if (!text) return null;
        if (type === 'dialogue' && !character) return null; // 缺说话人的对白不提交
        const out = { type, character: type === 'dialogue' ? character : character || null, text };
        if (voice) out.voice = voice;
        return out;
      })
      .filter(Boolean);
  }
  if (sfx !== null && sfx !== undefined) {
    payload.sfx = (Array.isArray(sfx) ? sfx : []).map((tag) => safeString(tag)).filter(Boolean);
  }
  if (dialogue !== null && dialogue !== undefined) payload.dialogue = safeString(dialogue);
  return payload;
}

/**
 * 引导按钮（「去补角色档案」/「去上传音效」）的**唯一**可点性判定口径。
 *
 * 背景（上一轮返工根因）：面板里 `guideActionAttrs()` 与模板 `:disabled`
 * 各自调用一次 `resolveGuideAction()`，两处逻辑可以悄悄漂移——按钮显示可点、
 * 点下去却走另一条分支，就是典型的静默死按钮。现在把判定压成这一个纯函数，
 * 面板只做「调用 + 渲染」，契约测试直接 import 它测三个分支。
 *
 * `mode` 的三种真实行为：
 *   * `upload` —— 音效引导 + 父级已接线：交给父级上传入口；
 *   * `upload` —— 音效引导 + 父级**未**接线：面板内的真实上传入口
 *     （隐藏 file input → POST /projects/{id}/sfx-assets），绝不是本机 curl 手册；
 *   * `hint`   —— 角色引导 + 父级未接线：本仓没有「角色资产」独立页面，
 *     只能发事件 + 就地中文说明，并把该降级冻结进生成快照 notes，绝不伪称跳转。
 *
 * 缺 projectId 一律 `enabled: false`（无项目就无从定位角色档案 / 音效库），
 * 并给出与按钮 title 完全一致的中文原因。
 *
 * @param {{kind?: string, hasProject?: boolean, listenerAttached?: boolean}} input
 * @returns {{kind: string, enabled: boolean, mode: 'emit'|'upload'|'hint', reason: string}}
 */
export function resolveGuideActionState(input = {}) {
  const raw = input && typeof input === 'object' ? input : {};
  const kind = raw.kind;
  const hasProject = Boolean(raw.hasProject);
  const listenerAttached = Boolean(raw.listenerAttached);
  const normalizedKind = safeString(kind);
  const isSfx = normalizedKind === 'go-sfx-upload';
  const isCharacters = normalizedKind === 'go-characters';
  if (!isSfx && !isCharacters) {
    return { kind: normalizedKind, enabled: false, mode: 'hint', reason: '未知的引导目标，按钮不可用' };
  }
  if (!hasProject) {
    return {
      kind: normalizedKind,
      enabled: false,
      mode: isSfx ? 'upload' : 'hint',
      reason: isSfx ? '请先选择项目，才能定位到音效库' : '请先选择项目，才能定位到角色档案',
    };
  }
  if (listenerAttached) {
    return {
      kind: normalizedKind,
      enabled: true,
      mode: 'emit',
      reason: isSfx ? '前往音效资产上传缺失的音效' : '前往角色资产补建该说话人的角色档案',
    };
  }
  if (isSfx) {
    // 音效：即使父级没接线，面板自己就能真实上传（不是手册、不是死按钮）。
    return {
      kind: normalizedKind,
      enabled: true,
      mode: 'upload',
      reason: '在本面板内选择音频文件上传到项目音效库（按当前标签打标）',
    };
  }
  return {
    kind: normalizedKind,
    enabled: true,
    mode: 'hint',
    reason: '当前页未接角色入口，点击查看补建角色档案的具体路径',
  };
}

/**
 * 引导事件是否已被父级接线：显式声明优先，vnode 嗅探只作兜底。
 *
 * 为什么显式声明必须优先：`resolveGuideActionState` 的 `'emit'` 分支过去完全
 * 依赖组件嗅探 `instance.vnode.props` 的 `onGoSfxUpload` 键——父级用
 * `@go-sfx-upload` 直写时能命中，但一旦经过 `v-bind` 对象、scoped 插槽传参或
 * 中间 wrapper 转发，键可能不存在，判定会静默回落到 hint/upload 分支（按钮
 * 文案与真实行为不符）。因此面板新增显式 props（`goCharactersAttached` /
 * `goSfxUploadAttached`），父级一旦显式声明就以其为准；未声明（null）时才
 * 退回 vnode 嗅探，保持既有调用方零变化。
 *
 * @param {{explicit?: boolean|null, vnodeProps?: object|null, kind?: string}} input
 * @returns {boolean} 父级是否监听了该引导事件
 */
export function resolveGuideListenerAttached(input = {}) {
  const raw = input && typeof input === 'object' ? input : {};
  if (typeof raw.explicit === 'boolean') return raw.explicit;
  const props = raw.vnodeProps && typeof raw.vnodeProps === 'object' ? raw.vnodeProps : {};
  const kind = safeString(raw.kind);
  if (!kind) return false;
  const key = 'on' + kind.replace(/(^|-)([a-z])/g, (_, __, ch) => ch.toUpperCase());
  return Object.prototype.hasOwnProperty.call(props, key);
}

/**
 * 音效上传成功后的回执文案（唯一组装口径，面板只负责渲染）。
 *
 * 为什么必须纯函数化（T18 阻断 Bug 的根因）：旧实现先写「已上传…正在重新解析」，
 * 等 `loadSfxResolution()` 结束后再**无条件**追加「仍有 N 个标签未命中」——
 * 而 `loadSfxResolution()` 内部吞异常，失败时计数来自旧数据（或被清空），
 * 于是「网络失败」也会被拼成确定性的「仍有 N 个未命中」，既覆盖成功回执又
 * 基于过期状态撒谎。现在的纪律：
 *
 *   1. 成功回执只陈述上传接口的确定事实（文件名 + 接口返回的标签）；
 *   2. 「仍有 N 个未命中」只在**重新解析真的成功**（refreshFailed=false）且
 *      计数 > 0 时才追加，并明确这是重新解析后的结论；
 *   3. 重新解析失败时绝不引用计数，改为如实说明「命中情况刷新失败」。
 *
 * @param {{fileName?: string, tags?: string[], problemCount?: number|null, refreshFailed?: boolean}} input
 * @returns {string} 面板 notice 文案
 */
export function buildSfxUploadNotice(input = {}) {
  const raw = input && typeof input === 'object' ? input : {};
  const name = safeString(raw.fileName).trim() || '音频文件';
  const tags = (Array.isArray(raw.tags) ? raw.tags : [])
    .map((tag) => safeString(tag).trim())
    .filter(Boolean);
  const tagText = tags.length ? `，标签：${tags.join('、')}` : '';
  const receipt = `已上传音效「${name}」${tagText}`;

  if (raw.refreshFailed === true) {
    return `${receipt}。但本镜命中情况刷新失败，上方可能仍显示旧结果，请点「刷新状态」重试。`;
  }
  // 没有镜头可解析是**中立**状态：既不能说「已全部命中」（假的绿），
  // 也不能说「刷新失败」（把「无需解析」谎报成故障）。
  if (raw.unresolved === true) {
    return `${receipt}。当前没有可解析的镜头，无法确认本镜命中情况。`;
  }
  const count = Number(raw.problemCount);
  if (Number.isFinite(count) && count > 0) {
    return `${receipt}。重新解析后本镜仍有 ${Math.floor(count)} 个音效标签未命中，请确认上传时打的标签与本镜标签一致。`;
  }
  return `${receipt}。本镜音效标签已全部命中。`;
}

// =====================================================================
// T18 · 音效上传打标与试听前置条件（与后端契约对齐）
// ---------------------------------------------------------------------
// 上传一个音频文件只能绑定它真实代表的几个标签：把整镜 sfx_tags 顺手塞给
// 单个文件会让「雨声.mp3」同时顶掉「雷声 / 关门声」并显示假命中。
// =====================================================================

/** 与后端 asset_service._SFX_TAG_TOKEN_RE 逐字一致：小写字母开头，后接小写字母/数字/下划线。 */
export const SFX_TAG_TOKEN_RE = /^[a-z][a-z0-9_]{0,31}$/;

export function isValidSfxTag(value) {
  return SFX_TAG_TOKEN_RE.test(safeString(value).trim().toLowerCase());
}

/**
 * 上传音效前的标签勾选候选。
 *
 * 纪律：
 *   * 默认只勾选**未命中**（missing / file_missing / not_audio / unresolved）的标签；
 *     已命中标签即使列出来也绝不默认勾选，避免一次上传覆盖同镜其它音效；
 *   * 用户点的是某个具体缺失标签的「上传音效」时，只预选那一个标签（focusTag）。
 */
export function buildSfxUploadTagChoices(input = {}) {
  const raw = input && typeof input === 'object' ? input : {};
  const items = Array.isArray(raw.items) ? raw.items : [];
  const tags = [];
  for (const source of [raw.tags, items.map((item) => item?.tag)]) {
    if (!Array.isArray(source)) continue;
    for (const value of source) {
      const tag = safeString(value).trim();
      if (tag && !tags.includes(tag)) tags.push(tag);
    }
  }
  const focusTag = safeString(raw.focusTag).trim().toLowerCase();
  if (focusTag && !tags.includes(focusTag)) tags.unshift(focusTag);

  const byTag = new Map(items.map((item) => [safeString(item?.tag).trim(), item]));
  const choices = tags.map((tag) => {
    const item = byTag.get(tag);
    const resolved = Boolean(item?.resolved);
    const preselected = focusTag ? tag === focusTag : !resolved;
    return {
      tag,
      resolved,
      status: safeString(item?.status) || (resolved ? SFX_STATUS.RESOLVED : SFX_STATUS.MISSING),
      label: safeString(item?.label) || (resolved ? '命中' : '未命中'),
      preselected,
    };
  });
  return {
    choices,
    defaultSelected: choices.filter((choice) => choice.preselected).map((choice) => choice.tag),
  };
}

/** 校验并归一化本次上传要绑定的标签；非法标签显式报错，不静默丢弃。 */
export function validateSfxUploadTags(rawTags = []) {
  const source = Array.isArray(rawTags) ? rawTags : [rawTags];
  const tags = [];
  for (const value of source) {
    const tag = safeString(value).trim().toLowerCase();
    if (!tag) continue;
    if (!isValidSfxTag(tag)) {
      return {
        ok: false,
        tags: [],
        error: `音效标签「${tag}」格式不正确：只能以小写字母开头，由小写字母、数字或下划线组成（如 rain、door）。`,
      };
    }
    if (!tags.includes(tag)) tags.push(tag);
  }
  return { ok: true, tags, error: '' };
}

/** 行内试听实际使用的音色：手动指定优先，留空时回落到后端实时解析出的本行音色。 */
export function resolveLinePreviewVoice(line, planRow = null) {
  const explicit = normalizeVoiceValue(line && typeof line === 'object' ? line.voice : '');
  return explicit || normalizeVoiceValue(planRow && typeof planRow === 'object' ? planRow.voice : '');
}

/**
 * 整段试听文本：用户手写 > 逐行可合成文本拼接。
 *
 * 后端 preview_text 只读 ``shot.dialogue``，而纯旁白镜头的 ``dialogue`` 为空；
 * 前端若不回退拼接逐行文本，放开试听按钮也只会换来 400「没有可配音的台词」。
 */
export function resolveShotPreviewText(shot, draftText = '') {
  const manual = safeString(draftText).trim();
  if (manual) return manual;
  return normalizeAudioLines(shot)
    .filter((line) => line.synthesizable)
    .map((line) => line.text)
    .join('；');
}

export function canPreviewShotVoice(shot, draftText = '') {
  return Boolean(resolveShotPreviewText(shot, draftText));
}
