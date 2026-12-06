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
