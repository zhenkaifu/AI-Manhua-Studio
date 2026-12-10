/**
 * T11 分镜子步骤 · 纯函数契约测试（无 DOM / 无网络 / 无 I/O）。
 *
 * 运行方式：
 *     node --test frontend/src/components/stages/storyboardWorkspace.test.mjs
 *
 * 为什么需要它：
 *     「步骤 1 · 分镜镜头 → 步骤 2 · 角色配音」这块 UI 是模板驱动渲染的，
 *     读错字段名**不会抛错**，只会静默渲染成「0 / N 已配音」「配音完整」或
 *     让步骤 2 变成永远空白的死页面。后端契约测试只能证明「后端下发了什么」，
 *     证明不了「前端读对了什么」。本文件把下面这些口径钉死：
 *       1. 无分镜时必须落回步骤 1（上次持久化在 voices 也不行）；
 *       2. 配音接口返回 null / 请求失败时 voiceDataLoaded=false，绝不伪造 0 已配音；
 *       3. 无台词镜头归为 silent，绝不标成「未配音」；
 *       4. 状态优先级（running > silent > needs_sync > ready > unselected > failed > unvoiced）；
 *       5. 脏表单检测对空白、换行与 characters 顺序不敏感；
 *       6. 未知枚举与非法 shotId 一律安全回退。
 *
 *     夹具字段名逐字照抄 backend/app/services/voice_generation_service.py:episode_voices
 *     的真实响应结构（shot_id / has_dialogue / voices[] / selected_voice_id /
 *     active_job / last_job / timing / suggested_shot_duration / needs_sync）。
 */

import assert from 'node:assert/strict';
import test from 'node:test';

import {
  SHOT_DRAFT_FIELDS,
  SHOT_VOICE_STATUS,
  STORYBOARD_TABS,
  buildShotLinesPayload,
  buildShotVoiceLinkMap,
  derivedDialogue,
  isShotDraftDirty,
  normalizeLineState,
  normalizeShotVoiceLink,
  resolveGuideActionState,
  resolveStoryboardTab,
  resolveVoiceJumpTarget,
  summarizeStoryboardVoiceProgress,
} from './storyboardWorkspace.js';
// 工作流注册表（纯数据模块）。这里只读、不改，用来锁死「第 3 步文案必须
// 描述『先做分镜镜头、后做角色配音』，且 key/name/primary/stage id 零漂移」。
import {
  API_STAGES,
  REQUIRED_GATE_POLICY_VERSION,
  TOTAL_API_STAGES,
  WORKFLOW_STEPS,
  stageMeta,
  stagePositionInStep,
  stepOfStage,
} from '../../workflow/stages.js';

// --------------------------------------------------------------------- 夹具

/** 后端 episode_voices 单条 shots 元素的真实结构（全字段版）。 */
function voiceShot(overrides = {}) {
  return {
    shot_id: 'shot_a',
    shot_index: 1,
    duration: 5,
    dialogue: '旁白：风起了。',
    speaker: '旁白',
    default_text: '风起了。',
    has_dialogue: true,
    recommended_voice: 'zh-CN-XiaoxiaoNeural',
    character_name: '林墨',
    voices: [{ id: 'voice_1', version: 1, is_selected: true, duration: 4.2 }],
    selected_voice_id: 'voice_1',
    active_job: null,
    last_job: null,
    timing: {
      voice_duration: 4.2,
      suggested_shot_duration: 5,
      shot_duration: 5,
      duration_delta: 0,
      needs_sync: false,
    },
    voice_duration: 4.2,
    suggested_shot_duration: 5,
    duration_delta: 0,
    needs_sync: false,
    ...overrides,
  };
}

function voicesPayload(items, needsSyncCount = 0) {
  return {
    episode_id: 'ep_1',
    title: '第一集',
    shots: items,
    voiced_count: 0,
    // 后端会把「未定稿但回退算出 needs_sync」的镜头也计入此值，
    // 前端必须自己按「有台词 + 已定稿」重新收敛（见下方回归用例）。
    needs_sync_count: needsSyncCount,
  };
}

/** 前端镜头列表（GET /episodes/{id} 的 shots 元素，主键是 id）。 */
function shot(id, duration, overrides = {}) {
  return {
    id,
    shot_index: 1,
    duration,
    scene: '雨夜长街',
    camera: 'medium shot',
    characters: ['林墨'],
    action: '林墨撑伞前行',
    dialogue: '旁白：风起了。',
    visual_prompt: 'rainy street, cinematic',
    ...overrides,
  };
}

// ---------------------------------------------------------------- 常量契约

test('STORYBOARD_TABS：顺序与字段必须稳定（步骤 1 镜头 → 步骤 2 配音）', () => {
  assert.equal(STORYBOARD_TABS.length, 2);
  assert.deepEqual(
    STORYBOARD_TABS.map((tab) => tab.key),
    ['shots', 'voices']
  );
  assert.deepEqual(
    STORYBOARD_TABS.map((tab) => tab.step),
    [1, 2]
  );
  assert.deepEqual(STORYBOARD_TABS[0], {
    key: 'shots',
    step: 1,
    label: '步骤 1 · 分镜镜头',
    short: '生成与编辑镜头',
  });
  assert.deepEqual(STORYBOARD_TABS[1], {
    key: 'voices',
    step: 2,
    label: '步骤 2 · 角色配音',
    short: '配音与时长关联',
  });
});

test('SHOT_VOICE_STATUS：七种状态都有中文文案与非空语气', () => {
  const keys = Object.keys(SHOT_VOICE_STATUS).sort();
  assert.deepEqual(keys, [
    'failed',
    'needs_sync',
    'ready',
    'running',
    'silent',
    'unselected',
    'unvoiced',
  ]);
  for (const [key, meta] of Object.entries(SHOT_VOICE_STATUS)) {
    assert.ok(meta.label && meta.label.length > 0, `${key} 缺中文文案`);
    assert.ok(meta.tone && meta.tone.length > 0, `${key} 缺 tone`);
  }
  assert.equal(SHOT_VOICE_STATUS.silent.label, '无台词');
  assert.equal(SHOT_VOICE_STATUS.needs_sync.label, '已配音·待同步时长');
  assert.equal(SHOT_VOICE_STATUS.ready.label, '已定稿配音');
});

// ------------------------------------------------------ resolveStoryboardTab

test('resolveStoryboardTab：正常路径按持久化恢复合法子步骤', () => {
  assert.equal(resolveStoryboardTab({ persistedTab: 'voices', shotCount: 12 }), 'voices');
  assert.equal(resolveStoryboardTab({ persistedTab: 'shots', shotCount: 12 }), 'shots');
});

test('resolveStoryboardTab：0 镜头时即使上次停在 voices 也强制回到 shots', () => {
  assert.equal(resolveStoryboardTab({ persistedTab: 'voices', shotCount: 0 }), 'shots');
  // 无参调用（模板首次渲染）也不能落到空配音页
  assert.equal(resolveStoryboardTab(), 'shots');
  assert.equal(resolveStoryboardTab({}), 'shots');
});

test('resolveStoryboardTab：用户主动点击 steps 2 必须能进去（看前置引导）', () => {
  assert.equal(
    resolveStoryboardTab({ requestedTab: 'voices', persistedTab: 'shots', shotCount: 0 }),
    'voices'
  );
  assert.equal(resolveStoryboardTab({ requestedTab: 'shots', persistedTab: 'voices', shotCount: 9 }), 'shots');
});

test('resolveStoryboardTab：未知枚举 / 脏输入安全回退 shots', () => {
  assert.equal(resolveStoryboardTab({ requestedTab: 'image', persistedTab: 'video', shotCount: 3 }), 'shots');
  assert.equal(resolveStoryboardTab({ requestedTab: null, persistedTab: undefined, shotCount: 3 }), 'shots');
  assert.equal(resolveStoryboardTab({ persistedTab: 'voices', shotCount: 'abc' }), 'shots');
  assert.equal(resolveStoryboardTab({ persistedTab: 'voices', shotCount: -2 }), 'shots');
  // 数字串是后端 JSON 常见形态，应被接受
  assert.equal(resolveStoryboardTab({ persistedTab: 'voices', shotCount: '4' }), 'voices');
});

// --------------------------------------------------- normalizeShotVoiceLink

test('normalizeShotVoiceLink：已定稿且时长一致 → ready', () => {
  const link = normalizeShotVoiceLink(voiceShot());
  assert.equal(link.status, 'ready');
  assert.equal(link.label, '已定稿配音');
  assert.equal(link.tone, 'ok');
  assert.equal(link.shotId, 'shot_a');
  assert.equal(link.shotIndex, 1);
  assert.equal(link.hasDialogue, true);
  assert.equal(link.selectedVoiceId, 'voice_1');
  assert.equal(link.selectedVersion, 1);
  assert.equal(link.voiceCount, 1);
  assert.equal(link.voiceDuration, 4.2);
  assert.equal(link.suggestedShotDuration, 5);
  assert.equal(link.shotDuration, 5);
  assert.equal(link.durationDelta, 0);
  assert.equal(link.needsSync, false);
  assert.equal(link.characterName, '林墨');
  assert.equal(link.recommendedVoice, 'zh-CN-XiaoxiaoNeural');
  assert.equal(link.activeJobStatus, null);
  assert.equal(link.lastJobError, null);
});

test('normalizeShotVoiceLink：已定稿但 needs_sync → 待同步时长', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({ needs_sync: true, suggested_shot_duration: 7, duration_delta: 2 })
  );
  assert.equal(link.status, 'needs_sync');
  assert.equal(link.label, '已配音·待同步时长');
  assert.equal(link.tone, 'warn');
  assert.equal(link.needsSync, true);
  assert.equal(link.suggestedShotDuration, 7);
});

test('normalizeShotVoiceLink：needs_sync 只出现在 timing 里也要认（老结构）', () => {
  const raw = voiceShot();
  delete raw.needs_sync;
  raw.timing = { ...raw.timing, needs_sync: true };
  const link = normalizeShotVoiceLink(raw);
  assert.equal(link.needsSync, true);
  assert.equal(link.status, 'needs_sync');
});

test('normalizeShotVoiceLink：无台词镜头必须是 silent，不是 unvoiced', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({
      dialogue: '',
      has_dialogue: false,
      voices: [],
      selected_voice_id: null,
      voice_duration: null,
      suggested_shot_duration: null,
      duration_delta: null,
      needs_sync: false,
      timing: {},
    })
  );
  assert.equal(link.status, 'silent');
  assert.equal(link.label, '无台词');
  assert.equal(link.tone, 'muted');
  assert.equal(link.hasDialogue, false);
  // 未知时长保留 null，绝不伪造 0
  assert.equal(link.voiceDuration, null);
  assert.equal(link.suggestedShotDuration, null);
  assert.equal(link.durationDelta, null);
});

test('normalizeShotVoiceLink：无台词优先于「有版本未定稿」', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({ has_dialogue: false, dialogue: '', selected_voice_id: null })
  );
  assert.equal(link.status, 'silent');
});

test('normalizeShotVoiceLink：running / pending 任务优先级最高', () => {
  const running = normalizeShotVoiceLink(
    voiceShot({
      active_job: { id: 'job_9', status: 'running', progress_message: '合成语音 45%' },
    })
  );
  assert.equal(running.status, 'running');
  assert.equal(running.label, '配音中');
  assert.equal(running.tone, 'running');
  assert.equal(running.activeJobStatus, 'running');
  assert.equal(running.activeJobMessage, '合成语音 45%');

  const pending = normalizeShotVoiceLink(voiceShot({ active_job: { id: 'job_8', status: 'pending' } }));
  assert.equal(pending.status, 'running');
});

test('normalizeShotVoiceLink：进行中任务压过「无台词」以外的更高结论', () => {
  // 未配音镜头刚排队：必须显示配音中，否则作者会重复点生成
  const link = normalizeShotVoiceLink(
    voiceShot({
      selected_voice_id: null,
      voices: [],
      needs_sync: false,
      active_job: { id: 'job_1', status: 'running' },
    })
  );
  assert.equal(link.status, 'running');
});

test('normalizeShotVoiceLink：有版本但没定稿 → unselected', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({ selected_voice_id: null, needs_sync: false, voices: [{ id: 'voice_2', version: 2 }] })
  );
  assert.equal(link.status, 'unselected');
  assert.equal(link.label, '有版本未定稿');
  assert.equal(link.tone, 'warn');
  assert.equal(link.selectedVoiceId, '');
  assert.equal(link.selectedVersion, null);
  assert.equal(link.voiceCount, 1);
});

test('normalizeShotVoiceLink：未定稿但后端回退返回 needs_sync=true → 仍是 unselected', () => {
  // 后端 _timing_row 在没有 selected_voice_id 时会回退用「最新候选版本」算 timing，
  // 于是未定稿镜头也会拿到 needs_sync=true。那不是可执行的同步动作（先要去定稿），
  // 因此 needsSync 必须收敛为 false，避免与 status='unselected' 自相矛盾。
  const link = normalizeShotVoiceLink(
    voiceShot({
      selected_voice_id: null,
      voices: [{ id: 'voice_2', version: 2 }],
      needs_sync: true,
      suggested_shot_duration: 7,
      duration_delta: 2,
    })
  );
  assert.equal(link.status, 'unselected');
  assert.equal(link.label, '有版本未定稿');
  assert.equal(link.needsSync, false, '未定稿镜头不能宣称「待同步」');
  // 实测时长字段仍然原样保留，绝不因为收敛布尔值而归零
  assert.equal(link.suggestedShotDuration, 7);
  assert.equal(link.durationDelta, 2);
  assert.equal(link.voiceDuration, 4.2);
});

test('normalizeShotVoiceLink：未定稿 + needs_sync 只出现在 timing 里也收敛为 false', () => {
  const raw = voiceShot({ selected_voice_id: null, voices: [{ id: 'voice_2', version: 2 }] });
  delete raw.needs_sync;
  raw.timing = { ...raw.timing, needs_sync: true };
  const link = normalizeShotVoiceLink(raw);
  assert.equal(link.status, 'unselected');
  assert.equal(link.needsSync, false);
});

test('normalizeShotVoiceLink：无台词且带历史 needs_sync=true → 仍是 silent 且不宣称待同步', () => {
  // 无台词镜头可能残留历史音频（老版本 / 台词被删），后端回退算出的 needs_sync
  // 与作者无关：既不该显示「待同步」，也不该被算进整集待同步数。
  const link = normalizeShotVoiceLink(
    voiceShot({
      has_dialogue: false,
      dialogue: '',
      default_text: '',
      selected_voice_id: null,
      voices: [{ id: 'voice_9', version: 9 }],
      needs_sync: true,
      suggested_shot_duration: 8,
      duration_delta: 3,
    })
  );
  assert.equal(link.status, 'silent');
  assert.equal(link.label, '无台词');
  assert.equal(link.needsSync, false);

  // 即便历史版本被标成 is_selected（脏数据），无台词依然不宣称待同步
  const selectedButSilent = normalizeShotVoiceLink(
    voiceShot({
      has_dialogue: false,
      dialogue: '',
      selected_voice_id: 'voice_9',
      voices: [{ id: 'voice_9', version: 9, is_selected: true }],
      needs_sync: true,
    })
  );
  assert.equal(selectedButSilent.status, 'silent');
  assert.equal(selectedButSilent.needsSync, false, '无台词镜头永不宣称待同步');
});

test('normalizeShotVoiceLink：最近任务失败 → failed，并回传错误原文', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({
      selected_voice_id: null,
      voices: [],
      last_job: { id: 'job_7', status: 'failed', error_message: 'TTS 服务 502 Bad Gateway' },
    })
  );
  assert.equal(link.status, 'failed');
  assert.equal(link.label, '配音失败');
  assert.equal(link.tone, 'danger');
  assert.equal(link.lastJobError, 'TTS 服务 502 Bad Gateway');
});

test('normalizeShotVoiceLink：从未配音 → unvoiced', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({ selected_voice_id: null, voices: [], needs_sync: false, timing: {} })
  );
  assert.equal(link.status, 'unvoiced');
  assert.equal(link.label, '未配音');
  assert.equal(link.tone, 'idle');
});

test('normalizeShotVoiceLink：空值/非对象输入不抛错且不伪造时长', () => {
  for (const input of [null, undefined, {}, 'oops', 0, []]) {
    const link = normalizeShotVoiceLink(input);
    assert.equal(link.shotId, '', `输入 ${JSON.stringify(input)} 应回退空 shotId`);
    assert.equal(link.voiceDuration, null);
    assert.equal(link.suggestedShotDuration, null);
    assert.equal(link.shotDuration, null);
    assert.equal(link.durationDelta, null);
    assert.equal(link.voiceCount, 0);
    assert.equal(link.activeJobStatus, null);
  }
  // 完全空对象：既没 has_dialogue 也没 dialogue → 按「有台词」保守处理
  assert.equal(normalizeShotVoiceLink({}).status, 'unvoiced');
});

test('normalizeShotVoiceLink：非法时长（NaN / 负数 / 空串）保留 null 或忽略', () => {
  const link = normalizeShotVoiceLink(
    voiceShot({ voice_duration: 'NaN 秒', suggested_shot_duration: -3, duration_delta: '' })
  );
  assert.equal(link.voiceDuration, null);
  assert.equal(link.suggestedShotDuration, null);
  assert.equal(link.durationDelta, null);
});

// ---------------------------------------------------- buildShotVoiceLinkMap

test('buildShotVoiceLinkMap：按 shot_id 建索引', () => {
  const map = buildShotVoiceLinkMap(
    voicesPayload([
      voiceShot({ shot_id: 'shot_a' }),
      voiceShot({ shot_id: 'shot_b', selected_voice_id: null, voices: [] }),
    ])
  );
  assert.deepEqual(Object.keys(map).sort(), ['shot_a', 'shot_b']);
  assert.equal(map.shot_a.status, 'ready');
  assert.equal(map.shot_b.status, 'unvoiced');
});

test('buildShotVoiceLinkMap：payload 为空 / shots 非数组 → 空字典', () => {
  assert.deepEqual(buildShotVoiceLinkMap(null), {});
  assert.deepEqual(buildShotVoiceLinkMap(undefined), {});
  assert.deepEqual(buildShotVoiceLinkMap({}), {});
  assert.deepEqual(buildShotVoiceLinkMap({ shots: null }), {});
  assert.deepEqual(buildShotVoiceLinkMap({ shots: 'oops' }), {});
  assert.deepEqual(buildShotVoiceLinkMap([voiceShot()]), {});
});

test('buildShotVoiceLinkMap：缺 shot_id 的脏数据被丢弃，不污染整集进度', () => {
  const map = buildShotVoiceLinkMap(voicesPayload([voiceShot({ shot_id: '' }), voiceShot({ shot_id: 'shot_b' })]));
  assert.deepEqual(Object.keys(map), ['shot_b']);
});

// ------------------------------------------ summarizeStoryboardVoiceProgress

test('summarizeStoryboardVoiceProgress：正常路径统计与徽章', () => {
  const shots = [shot('shot_a', 5), shot('shot_b', 4), shot('shot_c', 3)];
  const payload = voicesPayload([
    voiceShot({ shot_id: 'shot_a', selected_voice_id: 'voice_1' }),
    voiceShot({ shot_id: 'shot_b', selected_voice_id: null, voices: [], needs_sync: false, timing: {} }),
    voiceShot({ shot_id: 'shot_c', has_dialogue: false, dialogue: '', voices: [], selected_voice_id: null }),
  ]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.shotCount, 3);
  assert.equal(summary.totalDuration, 12);
  assert.equal(summary.readyForVoices, true);
  assert.equal(summary.voiceDataLoaded, true);
  assert.equal(summary.dialogueShotCount, 2);
  assert.equal(summary.silentShotCount, 1);
  assert.equal(summary.voicedShotCount, 1);
  assert.equal(summary.unvoicedShotCount, 1);
  assert.equal(summary.needsSyncCount, 0);
  assert.equal(summary.activeJobCount, 0);
  assert.equal(summary.shotsTabBadge, '3 镜 · 12 秒');
  // 分母是有台词镜头数（2），不是总镜头数（3）
  assert.equal(summary.voicesTabBadge, '已配音 1/2 镜');
  assert.match(summary.nextStepHint, /还有 1 个有台词镜头没有定稿配音/);
});

test('summarizeStoryboardVoiceProgress：待同步镜头进徽章并可作下一步提示', () => {
  const shots = [shot('shot_a', 5), shot('shot_b', 5)];
  const payload = voicesPayload([
    voiceShot({ shot_id: 'shot_a', needs_sync: true, suggested_shot_duration: 7, duration_delta: 2 }),
    voiceShot({ shot_id: 'shot_b' }),
  ]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.needsSyncCount, 1);
  assert.equal(summary.voicedShotCount, 2);
  assert.equal(summary.unvoicedShotCount, 0);
  assert.equal(summary.voicesTabBadge, '已配音 2/2 镜 · 1 镜待同步');
  assert.match(summary.nextStepHint, /1 个镜头的配音时长与镜头不一致/);
});

test('summarizeStoryboardVoiceProgress：未定稿镜头不计入待同步（不出现「0/N 已配音 · K 镜待同步」）', () => {
  // 回归用例：后端 episode_voices 的 needs_sync 在未定稿镜头上会回退用最新版本
  // 计算为 true，同时 needs_sync_count 也把它算进去。前端若原样透出，整集徽章
  // 会渲染出「已配音 0/1 镜 · 1 镜待同步」这种自相矛盾的进度。
  const shots = [shot('shot_a', 5)];
  const payload = voicesPayload(
    [
      voiceShot({
        shot_id: 'shot_a',
        selected_voice_id: null,
        voices: [{ id: 'voice_2', version: 2 }],
        needs_sync: true,
        suggested_shot_duration: 7,
        duration_delta: 2,
      }),
    ],
    1 // 后端 needs_sync_count 也把这个未定稿镜头算进去了
  );
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.voicedShotCount, 0);
  assert.equal(summary.unvoicedShotCount, 1);
  assert.equal(summary.needsSyncCount, 0, '未定稿镜头不能计入待同步');
  assert.equal(summary.voicesTabBadge, '已配音 0/1 镜');
  assert.doesNotMatch(summary.voicesTabBadge, /待同步/);
  assert.match(summary.nextStepHint, /还有 1 个有台词镜头没有定稿配音/);
});

test('summarizeStoryboardVoiceProgress：无台词镜头带历史 needs_sync=true 不计入待同步', () => {
  const shots = [shot('shot_a', 5, { dialogue: '' })];
  const payload = voicesPayload([
    voiceShot({
      shot_id: 'shot_a',
      has_dialogue: false,
      dialogue: '',
      default_text: '',
      voices: [{ id: 'voice_9', version: 9 }],
      selected_voice_id: null,
      needs_sync: true,
    }),
  ]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.silentShotCount, 1);
  assert.equal(summary.dialogueShotCount, 0);
  assert.equal(summary.voicedShotCount, 0);
  assert.equal(summary.unvoicedShotCount, 0, '无台词镜头绝不进未配音计数');
  assert.equal(summary.needsSyncCount, 0);
  assert.equal(summary.voicesTabBadge, '本集无台词');
});

test('summarizeStoryboardVoiceProgress：needsSyncCount 恒 <= voicedShotCount（混合集）', () => {
  // 混合场景：1 镜已定稿待同步、1 镜未定稿（后端回退 needs_sync=true）、1 镜无台词。
  // 只有已定稿那镜该被计为待同步。
  const shots = [shot('shot_a', 5), shot('shot_b', 5), shot('shot_c', 4, { dialogue: '' })];
  const payload = voicesPayload(
    [
      voiceShot({ shot_id: 'shot_a', needs_sync: true, suggested_shot_duration: 7 }),
      voiceShot({
        shot_id: 'shot_b',
        selected_voice_id: null,
        voices: [{ id: 'voice_2', version: 2 }],
        needs_sync: true,
      }),
      voiceShot({
        shot_id: 'shot_c',
        has_dialogue: false,
        dialogue: '',
        voices: [{ id: 'voice_9', version: 9 }],
        selected_voice_id: null,
        needs_sync: true,
      }),
    ],
    // 后端把三镜都算进了 needs_sync_count；前端必须只认已定稿那一镜
    3
  );
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.voicedShotCount, 1);
  assert.equal(summary.needsSyncCount, 1);
  assert.ok(
    summary.needsSyncCount <= summary.voicedShotCount,
    'needsSyncCount 绝不能超过 voicedShotCount'
  );
  assert.equal(summary.voicesTabBadge, '已配音 1/2 镜 · 1 镜待同步');
  assert.equal(summary.silentShotCount, 1);
});

test('summarizeStoryboardVoiceProgress：进行中任务计数并优先提示', () => {
  const shots = [shot('shot_a', 5), shot('shot_b', 5)];
  const payload = voicesPayload([
    voiceShot({ shot_id: 'shot_a', active_job: { id: 'job_1', status: 'running' } }),
    voiceShot({ shot_id: 'shot_b', selected_voice_id: null, voices: [], timing: {} }),
  ]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.activeJobCount, 1);
  assert.match(summary.nextStepHint, /1 个镜头的配音正在生成/);
});

test('summarizeStoryboardVoiceProgress：配音接口为 null → voiceDataLoaded=false 且绝不伪造 0 已配音', () => {
  const shots = [shot('shot_a', 5)];
  for (const payload of [null, undefined, 'error', {}, { shots: null }]) {
    const summary = summarizeStoryboardVoiceProgress(shots, payload);
    assert.equal(summary.voiceDataLoaded, false, `payload=${JSON.stringify(payload)}`);
    assert.equal(summary.voicedShotCount, 0);
    assert.equal(summary.unvoicedShotCount, 0);
    assert.equal(summary.dialogueShotCount, 0);
    assert.equal(summary.silentShotCount, 0);
    assert.equal(summary.needsSyncCount, 0);
    assert.equal(summary.activeJobCount, 0);
    // 关键：不能出现「已配音 0/1 镜」这种像已加载完的假进度
    assert.equal(summary.voicesTabBadge, '点击进入配音');
    assert.doesNotMatch(summary.voicesTabBadge, /已配音/);
  }
});

test('summarizeStoryboardVoiceProgress：0 镜头时徽章为「需先制作分镜」且不可进配音', () => {
  const summary = summarizeStoryboardVoiceProgress([], null);
  assert.equal(summary.shotCount, 0);
  assert.equal(summary.totalDuration, 0);
  assert.equal(summary.readyForVoices, false);
  assert.equal(summary.voiceDataLoaded, false);
  assert.equal(summary.shotsTabBadge, '待生成分镜');
  assert.equal(summary.voicesTabBadge, '需先制作分镜');
  assert.match(summary.nextStepHint, /先生成分镜镜头/);

  // shots 非数组也按 0 处理
  const bad = summarizeStoryboardVoiceProgress('oops', voicesPayload([]));
  assert.equal(bad.shotCount, 0);
  assert.equal(bad.voicesTabBadge, '需先制作分镜');
});

test('summarizeStoryboardVoiceProgress：全无台词时显示「本集无台词」而不是 0/0', () => {
  const shots = [shot('shot_a', 3, { dialogue: '' }), shot('shot_b', 4, { dialogue: '  ' })];
  const payload = voicesPayload([
    voiceShot({ shot_id: 'shot_a', has_dialogue: false, dialogue: '', voices: [], selected_voice_id: null }),
    voiceShot({ shot_id: 'shot_b', has_dialogue: false, dialogue: '', voices: [], selected_voice_id: null }),
  ]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.dialogueShotCount, 0);
  assert.equal(summary.silentShotCount, 2);
  assert.equal(summary.unvoicedShotCount, 0, '无台词镜头绝不能算未配音');
  assert.equal(summary.voicesTabBadge, '本集无台词');
  assert.match(summary.nextStepHint, /没有台词镜头/);
});

test('summarizeStoryboardVoiceProgress：总览缺某镜时按镜头台词字段兜底，不伪造已配音', () => {
  const shots = [
    shot('shot_a', 5),
    shot('shot_b', 4, { dialogue: '' }),
    shot('shot_c', 2), // 总览里完全没有它
  ];
  const payload = voicesPayload([voiceShot({ shot_id: 'shot_a' }), voiceShot({ shot_id: 'shot_b', has_dialogue: false, dialogue: '' })]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.shotCount, 3);
  assert.equal(summary.totalDuration, 11);
  assert.equal(summary.silentShotCount, 1);
  assert.equal(summary.dialogueShotCount, 2);
  assert.equal(summary.voicedShotCount, 1);
  assert.equal(summary.unvoicedShotCount, 1, '总览缺失的镜头必须算未配音');
});

test('summarizeStoryboardVoiceProgress：非法时长既不累加也不抛错', () => {
  const shots = [
    shot('shot_a', 5),
    shot('shot_b', null),
    shot('shot_c', 'oops'),
    shot('shot_d', -3),
    shot('shot_e', undefined),
    { id: 'shot_f' }, // 完全没有 duration 字段
  ];
  const summary = summarizeStoryboardVoiceProgress(shots, null);
  assert.equal(summary.shotCount, 6);
  assert.equal(summary.totalDuration, 5);
});

test('summarizeStoryboardVoiceProgress：兼容 shot_id 主键的镜头数组', () => {
  const shots = [{ shot_id: 'shot_a', duration: 2 }];
  const payload = voicesPayload([voiceShot({ shot_id: 'shot_a' })]);
  const summary = summarizeStoryboardVoiceProgress(shots, payload);
  assert.equal(summary.voicedShotCount, 1);
  assert.equal(summary.voicesTabBadge, '已配音 1/1 镜');
});

// ---------------------------------------------------------- isShotDraftDirty

test('isShotDraftDirty：完全一致 → false', () => {
  const base = shot('shot_a', 5);
  assert.equal(isShotDraftDirty(base, { ...base }), false);
});

test('isShotDraftDirty：空白与换行差异不算改动', () => {
  const base = shot('shot_a', 5, { action: '林墨撑伞前行', dialogue: '旁白：风起了。' });
  const current = {
    ...base,
    action: '  林墨撑伞前行  ',
    dialogue: '旁白：风起了。\n',
    scene: ' 雨夜长街 ',
  };
  assert.equal(isShotDraftDirty(base, current), false);
});

test('isShotDraftDirty：characters 顺序与分隔符差异不算改动', () => {
  const base = shot('shot_a', 5, { characters: ['林墨', '苏晚'] });
  assert.equal(isShotDraftDirty(base, { ...base, characters: ['苏晚', '林墨'] }), false);
  assert.equal(isShotDraftDirty(base, { ...base, characters: '苏晚、林墨' }), false);
  assert.equal(isShotDraftDirty(base, { ...base, characters: ' 林墨 , 苏晚 ' }), false);
});

test('isShotDraftDirty：characters 重复项与空白不算改动（去重后比对）', () => {
  const base = shot('shot_a', 5, { characters: ['林墨'] });
  assert.equal(isShotDraftDirty(base, { ...base, characters: ['林墨', '林墨'] }), false);
  assert.equal(isShotDraftDirty(base, { ...base, characters: '林墨、 林墨 、' }), false);
  // 基线完全没有 characters 字段时按空数组处理，与「当前为 null」等价
  const bare = shot('shot_a', 5);
  delete bare.characters;
  assert.equal(isShotDraftDirty(bare, { ...bare, characters: null }), false, '两侧都缺失不算改动');
  assert.equal(isShotDraftDirty(bare, { ...bare, characters: [] }), false);
  assert.equal(isShotDraftDirty(bare, { ...bare, characters: ['林墨'] }), true, '补齐角色算改动');
});

test('isShotDraftDirty：characters 以 JSON 串下发时也能比对（后端 characters_json）', () => {
  const base = shot('shot_a', 5);
  delete base.characters;
  base.characters_json = '["林墨","苏晚"]';
  assert.equal(isShotDraftDirty(base, { ...base, characters: ['苏晚', '林墨'] }), false);
  assert.equal(isShotDraftDirty(base, { ...base, characters: ['林墨'] }), true);
  // 非法 JSON 串走分隔符兜底，不抛错
  assert.equal(isShotDraftDirty({ characters_json: '[林墨' }, { characters: ['[林墨'] }), false);
});

test('isShotDraftDirty：characters 增减 → true', () => {
  const base = shot('shot_a', 5, { characters: ['林墨'] });
  assert.equal(isShotDraftDirty(base, { ...base, characters: ['林墨', '苏晚'] }), true);
  assert.equal(isShotDraftDirty(base, { ...base, characters: [] }), true);
});

test('isShotDraftDirty：台词改动必须被拦下（否则会用旧台词配音）', () => {
  const base = shot('shot_a', 5, { dialogue: '旁白：风起了。' });
  assert.equal(isShotDraftDirty(base, { ...base, dialogue: '旁白：雨停了。' }), true);
});

test('isShotDraftDirty：时长改动（含显式 0）能被识别', () => {
  const base = shot('shot_a', 5);
  assert.equal(isShotDraftDirty(base, { ...base, duration: 7 }), true);
  assert.equal(isShotDraftDirty(base, { ...base, duration: '5' }), false, '数字串与数字同义');
  assert.equal(isShotDraftDirty(base, { ...base, duration: 0 }), true);
  assert.equal(isShotDraftDirty({ id: 'x', duration: 0 }, { id: 'x', duration: 0 }), false);
});

test('isShotDraftDirty：字段缺失不误报，字段新增才报', () => {
  assert.equal(isShotDraftDirty({}, {}), false);
  assert.equal(isShotDraftDirty(null, undefined), false);
  assert.equal(isShotDraftDirty({ id: 'a' }, { id: 'a', camera: 'close-up' }), true);
});

test('isShotDraftDirty：覆盖全部可编辑字段', () => {
  const base = shot('shot_a', 5);
  const edits = {
    scene: '清晨码头',
    camera: 'close-up',
    duration: 9,
    characters: ['苏晚'],
    action: '苏晚回头',
    dialogue: '苏晚：等我。',
    visual_prompt: 'sunrise pier, cinematic',
  };
  assert.deepEqual(Object.keys(edits).sort(), [...SHOT_DRAFT_FIELDS].sort());
  for (const [field, value] of Object.entries(edits)) {
    assert.equal(isShotDraftDirty(base, { ...base, [field]: value }), true, `字段 ${field} 的改动未被识别`);
  }
});

// ------------------------------------------------------ resolveVoiceJumpTarget

test('resolveVoiceJumpTarget：命中 id 返回原 id', () => {
  const shots = [shot('shot_a', 5), shot('shot_b', 4)];
  assert.equal(resolveVoiceJumpTarget(shots, 'shot_b'), 'shot_b');
});

test('resolveVoiceJumpTarget：兼容 shot_id 主键', () => {
  const shots = [{ shot_id: 'shot_a', duration: 3 }];
  assert.equal(resolveVoiceJumpTarget(shots, 'shot_a'), 'shot_a');
});

test('resolveVoiceJumpTarget：非法/不存在的目标返回空串', () => {
  const shots = [shot('shot_a', 5)];
  assert.equal(resolveVoiceJumpTarget(shots, 'shot_zzz'), '');
  assert.equal(resolveVoiceJumpTarget(shots, ''), '');
  assert.equal(resolveVoiceJumpTarget(shots, '   '), '');
  assert.equal(resolveVoiceJumpTarget(shots, null), '');
  assert.equal(resolveVoiceJumpTarget(shots, undefined), '');
  assert.equal(resolveVoiceJumpTarget(shots, {}), '');
  assert.equal(resolveVoiceJumpTarget(null, 'shot_a'), '');
  assert.equal(resolveVoiceJumpTarget([], 'shot_a'), '');
  assert.equal(resolveVoiceJumpTarget([{ duration: 3 }], ''), '');
});


// ------------------------------------------------- workflow/stages.js 接线契约

test('第 3 步（storyboard）的标识与后端 stage 6 映射零漂移', () => {
  const step = WORKFLOW_STEPS.find((item) => item.key === 'storyboard');
  assert.ok(step, '找不到 key=storyboard 的步骤');
  assert.equal(step.step, 3);
  assert.equal(step.name, '分镜与配音', '后端门槛文案依赖该步骤名，禁止改名');
  assert.equal(step.primary, 6);
  assert.equal(step.icon, 'grid');
  assert.deepEqual(step.stages.map((item) => item.id), [6]);
  assert.equal(step.stages[0].optional, false);
  // 反向映射（路由 + 侧边导航都依赖它）
  assert.equal(stepOfStage(6).key, 'storyboard');
  assert.equal(stageMeta(6).name, '分镜制作');
  assert.deepEqual(stagePositionInStep(6), { index: 1, total: 1 });
  assert.equal(TOTAL_API_STAGES, 8);
  assert.equal(REQUIRED_GATE_POLICY_VERSION, 'v2_content_prerequisites');
});

test('第 3 步文案必须描述「先分镜镜头、后角色配音」，且由子步骤定义派生', () => {
  const step = WORKFLOW_STEPS.find((item) => item.key === 'storyboard');
  const [shotsTab, voicesTab] = STORYBOARD_TABS;

  // 顺序不能倒：先出现「分镜镜头」，再出现「角色配音」
  for (const text of [step.description, step.stages[0].hint, step.short]) {
    const shotsAt = text.indexOf('分镜镜头');
    assert.ok(shotsAt >= 0, `文案缺少「分镜镜头」：${text}`);
  }
  assert.ok(
    step.description.indexOf('先制作分镜镜头') < step.description.indexOf('再进行角色配音'),
    '文案顺序被倒置，会再次误导作者「配音先行」'
  );

  // 文案由 STORYBOARD_TABS 派生：改子步骤定义时注册表自动跟随，不会文案漂移
  assert.ok(step.description.includes(shotsTab.label), '描述未包含步骤 1 标签');
  assert.ok(step.description.includes(voicesTab.label), '描述未包含步骤 2 标签');
  assert.ok(step.stages[0].hint.includes(shotsTab.label), 'hint 未包含步骤 1 标签');
  assert.ok(step.stages[0].hint.includes(voicesTab.label), 'hint 未包含步骤 2 标签');
  assert.ok(step.stages[0].hint.includes(shotsTab.short), 'hint 未包含步骤 1 副标题');
  assert.ok(step.stages[0].hint.includes(voicesTab.short), 'hint 未包含步骤 2 副标题');

  // 旧的误导表述必须彻底消失
  const allCopy = [step.short, step.description, step.deliverable, step.stages[0].hint].join('|');
  assert.doesNotMatch(allCopy, /配音先行/);
  assert.doesNotMatch(allCopy, /优先生成角色配音/);
  assert.match(step.deliverable, /分镜镜头与台词/);
  assert.match(step.deliverable, /配音/);
});

test('其余 4 步与 API_STAGES 全量未受影响（零回归）', () => {
  assert.deepEqual(
    WORKFLOW_STEPS.map((item) => [item.step, item.key, item.primary]),
    [
      [1, 'story', 1],
      [2, 'assets', 5],
      [3, 'storyboard', 6],
      [4, 'visuals', 7],
      [5, 'delivery', 8],
    ]
  );
  assert.deepEqual(
    API_STAGES.map((item) => [item.id, item.name]),
    [
      [1, '故事设定'],
      [2, '剧集规划'],
      [3, '小说章节'],
      [4, '剧本制作'],
      [5, '资产管理'],
      [6, '分镜制作'],
      [7, '图像生成与审核'],
      [8, '视频制作就绪'],
    ]
  );
  assert.equal(stageMeta(99).id, 1, '未知 stage 必须安全回退首个阶段');
  assert.equal(stepOfStage(99).step, 1, '未知 stage 必须安全回退第一步');
});
/**
 * T13 · 分镜制作双子步骤的「组件接线」契约测试（静态结构断言，无 DOM / 无网络）。
 *
 * 运行方式：
 *     node --test frontend/src/components/stages/storyboardWorkspace.test.mjs
 *
 * 为什么需要它：
 *     纯函数测试只能证明「口径正确」，证明不了「组件真的按口径渲染」。
 *     T13 的目标是把「整集配音工作台 + 单镜配音面板」从分镜编辑页里拆成
 *     「步骤 1 · 分镜镜头 → 步骤 2 · 角色配音」两个有序子步骤；一旦后续改动
 *     把两个模块重新混回同一屏、把剧集选择器复制成两份、或偷偷丢掉未保存
 *     防呆，用户就会重新掉进「1500 行配音工作台挡住生成分镜按钮」的坑里。
 *     这里对 StoryboardStage.vue 做最小静态检查，锁死下面这些结构性事实：
 *       1. 消费 storyboardWorkspace.js 的纯函数（不自己拼配音口径）；
 *       2. 有序双子步骤切换栏 + sessionStorage 持久化；
 *       3. 步骤 1 中 EpisodeVoicePanel / ShotVoicePanel 都不直接渲染；
 *       4. 步骤 2 复用 EpisodeVoicePanel 并隐藏重复剧集选择器，
 *          单镜精调 ShotVoicePanel 只放在右侧抽屉里；
 *       5. 切换步骤前的未保存防呆 + defineExpose({ save }) 仍在；
 *       6. 配音总览失败不阻塞分镜编辑（降级文案可见）。
 */

import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
// Vue 单文件组件解析器（vite 的 npm 依赖，非新增包）：直接跑 ShotVoicePanel 的
// <script setup>，让上传回执这类「时序 / 生命周期」缺陷能被组件级断言捕获，
// 而不是只靠源码字符串匹配。
import { parse } from 'vue/compiler-sfc';

const STAGE_FILE = fileURLToPath(new URL('./StoryboardStage.vue', import.meta.url));
const stageSource = readFileSync(STAGE_FILE, 'utf8');

/** 取 <template> 区段源码（不含 <script> / <style>，避免注释与样式误命中）。 */
function templateBlock(source) {
  const start = source.indexOf('<template>');
  const end = source.lastIndexOf('</template>');
  assert.ok(start >= 0 && end > start, 'StoryboardStage.vue 缺少 <template> 区段');
  return source.slice(start, end);
}
const template = templateBlock(stageSource);

// ------------------------------------------------------------ script 接线

test('StoryboardStage：从 storyboardWorkspace.js 引入全部纯函数口径', () => {
  for (const fn of [
    'STORYBOARD_TABS',
    'resolveStoryboardTab',
    'summarizeStoryboardVoiceProgress',
    'buildShotVoiceLinkMap',
    'isShotDraftDirty',
    'resolveVoiceJumpTarget',
    'normalizeShotVoiceLink',
  ]) {
    assert.match(
      stageSource,
      new RegExp(`\\b${fn}\\b`),
      `StoryboardStage.vue 未使用 ${fn}，会把配音口径重新散落到模板里`
    );
  }
  assert.match(stageSource, /from '\.\/storyboardWorkspace\.js'/);
});

test('StoryboardStage：子步骤状态与 sessionStorage 持久化', () => {
  assert.match(stageSource, /const activeTab = ref\('shots'\)/, '默认子步骤必须是步骤 1');
  assert.match(stageSource, /storyboard-tab:/, '缺少子步骤持久化键前缀');
  assert.match(stageSource, /sessionStorage\.setItem/, '缺少 sessionStorage 写入');
  assert.match(stageSource, /sessionStorage\.getItem/, '缺少 sessionStorage 读取');
  // try/catch 容错：无痕模式下 sessionStorage 会抛错，不能连累分镜编辑
  assert.match(stageSource, /catch\s*\{[\s\S]{0,120}\}/, 'sessionStorage 读写必须容错');
  assert.match(stageSource, /resolveStoryboardTab\(\{/, '落点必须经 resolveStoryboardTab 计算');
});

test('StoryboardStage：未保存防呆 + defineExpose({ save })', () => {
  assert.match(stageSource, /isShotDraftDirty\(/, '缺少未保存改动检测');
  assert.match(stageSource, /await save\(\)/, '切步骤前必须能自动保存未保存镜头');
  assert.match(stageSource, /defineExpose\(\{\s*save\s*\}\)/, 'WorkspaceView 依赖 stageRef.save()');
  // save() 契约（与 WorkspaceView「审批并进入下一阶段」对齐）：
  //   - 步骤 2 没有分镜草稿可写 → 安全返回 true，不得抛出阻断审批；
  //   - 步骤 1 且本集 0 镜头 → 同样安全返回（与旧版行为一致）；
  //   - 正常路径必须真的写库，且写库失败必须向上抛出（静默吞错 = 假通过审批）。
  const saveBody = stageSource.slice(stageSource.indexOf('async function save()'), stageSource.indexOf('async function goTab'));
  assert.ok(saveBody.length > 0, '找不到 save() 实现');
  assert.match(saveBody, /activeTab\.value !== 'shots'\) return true/, 'save() 在步骤 2 必须安全返回 true，不得阻断审批');
  assert.match(saveBody, /api\.updateShotProduction/, 'save() 必须真的写回镜头');
  assert.match(saveBody, /throw e/, '保存失败必须向上抛出，让 WorkspaceView 中止审批');
  // 审批会触发整页刷新：所有改过未保存的镜头必须一并落库，不能只救当前选中的那条
  assert.match(saveBody, /dirtyShotIds/, 'save() 必须覆盖全部脏镜头，否则审批刷新会静默丢失其它镜头的改动');
});

test('StoryboardStage：基线按镜头分键，切换镜头不得洗白未保存改动', () => {
  // 单份基线的致命缺陷：改完镜头 A 点镜头 B，基线被 B 覆盖；切回 A 时又把
  // 已编辑内容当成新基线 → isShotDraftDirty 永远 false → 步骤 2 拿旧台词配音。
  assert.match(stageSource, /const baselines = ref\(\{\}\)/, '基线必须是按 shot.id 分键的快照字典');
  assert.match(stageSource, /snapshotBaselines/, '缺少基线整体重建函数');
  assert.match(stageSource, /baselines\.value\[selected\.value\.id\]/, '脏检测必须读当前镜头自己的基线');
  // watch(selectedId) 只允许刷新资产关联，绝不允许重建基线
  const watchBlock = stageSource.slice(stageSource.indexOf('watch(selectedId'), stageSource.indexOf('defineExpose'));
  assert.ok(watchBlock.length > 0, '找不到 watch(selectedId) 区段');
  assert.doesNotMatch(watchBlock, /snapshotBaselines|baselines\.value\s*=/, '切换镜头时重建基线会把未保存改动误判为已保存');
  // 基线只能随「镜头数据从服务器重取」重建：load / reloadShots 各一次
  const rebuilds = stageSource.match(/snapshotBaselines\(\)/g) || [];
  assert.ok(rebuilds.length >= 3, 'load/reloadShots/函数定义处都应出现 snapshotBaselines');
});

test('StoryboardStage：离开步骤 1 前自动保存全部脏镜头（不止当前选中）', () => {
  const goTabBody = stageSource.slice(stageSource.indexOf('async function goTab'), stageSource.indexOf('async function jumpToVoice'));
  assert.ok(goTabBody.length > 0, '找不到 goTab() 实现');
  assert.match(goTabBody, /dirtyShotIds\.value\.length/, '切步骤必须检查全部脏镜头，而不是只看当前选中');
  assert.match(goTabBody, /await save\(\)/, '存在脏镜头时必须自动保存后再切换');
  assert.match(goTabBody, /return false/, '保存失败必须留在步骤 1（不带旧台词进配音）');
  // 镜头列表必须给脏镜头可见标记，否则作者不知道哪些改动还没落库
  assert.match(template, /dirtyShotIdSet\.has\(shot\.id\)/, '镜头列表缺少「未保存」标记');
});

test('StoryboardStage：单镜精调抽屉只在切换步骤 2 成功后打开', () => {
  const jumpBody = stageSource.slice(stageSource.indexOf('async function jumpToVoice'), stageSource.indexOf('async function jumpToShot'));
  assert.ok(jumpBody.length > 0, '找不到 jumpToVoice() 实现');
  assert.match(jumpBody, /resolveVoiceJumpTarget\(/, '跳转前必须校验目标镜头仍存在');
  const switchAt = jumpBody.indexOf("await goTab('voices')");
  const drawerAt = jumpBody.indexOf('openVoiceDrawer(target)');
  assert.ok(switchAt >= 0 && drawerAt > switchAt, '抽屉必须在 goTab 成功（含自动保存）之后打开，否则拿到的是保存前的旧台词');
  assert.match(jumpBody, /if \(!ok\) return/, '保存失败时不得继续切步骤/开抽屉');
});

test('StoryboardStage：配音总览失败降级，不阻塞分镜编辑', () => {
  assert.match(stageSource, /episodeVoiceData = ref\(null\)/, '配音总览默认必须是 null');
  assert.match(stageSource, /loadVoiceData/, '缺少独立的配音总览加载函数');
  assert.match(stageSource, /voiceLoadError/, '缺少配音总览失败原因');
  assert.match(stageSource, /配音状态暂不可用/, '失败时必须有可操作的中文提示');
  // load() 中配音总览必须在分镜数据之后独立调用，而不是包在同一个 try 里
  const loadBody = stageSource.slice(stageSource.indexOf('async function load()'), stageSource.indexOf('async function reloadShots'));
  assert.ok(loadBody.length > 0, '找不到 load() 实现');
  assert.match(loadBody, /await loadVoiceData\(\)/, 'load() 末尾必须加载配音总览');
});

// ------------------------------------------------------------ template 结构

test('StoryboardStage：顶部只有唯一剧集选择器', () => {
  const selects = template.match(/<select\b[^>]*@change="onEpisodeChange"/g) || [];
  assert.equal(selects.length, 1, `模板里出现了 ${selects.length} 个剧集选择器，必须只有 1 个`);
  assert.match(stageSource, /emit\('select-episode', event\.target\.value\)/, '剧集切换必须向上 emit');
  // 步骤 2 内嵌时必须隐藏重复的剧集选择器
  assert.match(template, /:show-episode-selector="false"/, 'EpisodeVoicePanel 必须隐藏重复剧集选择器');
});

test('StoryboardStage：有序双子步骤切换栏（步骤 1 → 步骤 2）', () => {
  assert.match(template, /class="storyboard-substeps"/, '缺少子步骤切换栏');
  assert.match(template, /v-for="\(tab, index\) in STORYBOARD_TABS"/, '切换栏必须由 STORYBOARD_TABS 渲染');
  assert.match(template, /class="substep-arrow"/, '缺少步骤之间的顺序箭头');
  assert.match(template, /@click="goTab\(tab\.key\)"/, '子步骤必须可点击切换');
  assert.match(template, /voiceProgress\.shotsTabBadge/, '步骤 1 徽章必须来自 summarizeStoryboardVoiceProgress');
  assert.match(template, /voiceProgress\.voicesTabBadge/, '步骤 2 徽章必须来自 summarizeStoryboardVoiceProgress');
  // 顺序：步骤 1 标签出现在步骤 2 标签之前（由纯函数数据驱动，这里再做一次兜底断言）
  assert.ok(
    template.indexOf('STORYBOARD_TABS') < template.indexOf('class="storyboard-substeps"') + 400,
    '子步骤切换栏结构异常'
  );
});

test('StoryboardStage：步骤 1 不再并排渲染整集配音与单镜配音面板', () => {
  const shotsBlock = template.slice(
    template.indexOf("v-if=\"activeTab === 'shots'\""),
    template.indexOf("<!-- ========================= 步骤 2")
  );
  assert.ok(shotsBlock.length > 0, '找不到步骤 1 区段');
  assert.doesNotMatch(shotsBlock, /<EpisodeVoicePanel/, '步骤 1 不得再嵌整集配音工作台');
  assert.doesNotMatch(shotsBlock, /<ShotVoicePanel/, '步骤 1 不得再嵌巨型单镜配音面板');
  // 步骤 1 必须有：空状态主按钮、配音关联状态卡、下一步流转条
  assert.match(shotsBlock, /生成 AI 分镜/, '无分镜时必须直接给出「生成 AI 分镜」主按钮');
  assert.match(shotsBlock, /class="voice-link-card"/, '右侧详情底部必须是紧凑的配音关联状态卡');
  assert.match(shotsBlock, /class="substep-next-bar"/, '步骤 1 底部缺少流转条');
  assert.match(shotsBlock, /前往步骤 2 · 处理本镜配音/, '关联卡缺少前往步骤 2 的真实入口');
  assert.match(shotsBlock, /步骤 2 单镜精调/, '关联卡缺少单镜精调入口');
});

test('StoryboardStage：镜头列表徽章读 buildShotVoiceLinkMap 归一化结果', () => {
  assert.match(
    stageSource,
    /return voiceLinkMap\.value\[shot\.id\] \|\| normalizeShotVoiceLink\(shot\)/,
    '徽章必须经归一化兜底（缺项按镜头自身字段归一化，不猜结论）'
  );
  assert.match(template, /class="voice-badge"/, '镜头列表缺少配音状态徽章');
  assert.match(template, /data-tone="muted" title="配音总览暂不可用/, '配音总览失败时徽章不得伪造状态');
  // 徽章文案来自纯函数枚举，模板只渲染 label
  assert.ok(SHOT_VOICE_STATUS.ready.label && SHOT_VOICE_STATUS.unvoiced.label);
  assert.match(stageSource, /linkFor\(/, '缺少单镜关联信息取数函数');
});

test('StoryboardStage：步骤 2 复用 EpisodeVoicePanel 并接全双向联动事件', () => {
  const voicesBlock = template.slice(template.indexOf("<!-- ========================= 步骤 2"));
  assert.match(voicesBlock, /<EpisodeVoicePanel/, '步骤 2 必须复用整集配音工作台');
  assert.match(voicesBlock, /:focused-shot-id="voiceFocusShotId"/, '缺少跨步骤聚焦镜头');
  assert.match(voicesBlock, /@edit-shot="jumpToShot"/, '缺少「编辑分镜」反跳');
  assert.match(voicesBlock, /@open-shot-detail="openVoiceDrawer"/, '缺少单镜精调抽屉入口');
  assert.match(voicesBlock, /@go-storyboard="goTab\('shots'\)"/, '缺少无分镜时的回流引导');
  assert.match(voicesBlock, /@refresh="onVoiceMutated"/, '配音变更后必须同步刷新镜头时长与徽章');
  // 单镜精调只允许出现在抽屉里
  assert.ok(
    template.indexOf('<ShotVoicePanel') > template.indexOf('class="voice-drawer-mask"'),
    'ShotVoicePanel 必须位于步骤 2 的右侧抽屉内'
  );
  assert.match(template, /:show-episode-batch-button="false"/, '抽屉里不得重复整集批量配音主操作');
  assert.match(template, /:show-back-to-shot-button="true"/, '抽屉里必须能一键跳回步骤 1');
  assert.match(stageSource, /async function jumpToShot[\s\S]{0,220}resolveVoiceJumpTarget\(/, '反跳必须先校验目标镜头');
});

test('StoryboardStage：onVoiceMutated / 抽屉刷新都会重拉镜头与配音总览', () => {
  const mutated = stageSource.slice(stageSource.indexOf('async function onVoiceMutated'), stageSource.indexOf('async function generate'));
  assert.match(mutated, /reloadShots\(\)/, '配音变更后必须重拉镜头（时长写回）');
  const reload = stageSource.slice(stageSource.indexOf('async function reloadShots'), stageSource.indexOf('async function save()'));
  assert.match(reload, /notifyParent\s*=\s*true/, 'reloadShots 必须支持可选 notifyParent 参数以实现静默刷新');
  assert.match(reload, /await loadVoiceData\(\)/, 'reloadShots 必须同步刷新配音总览');
  assert.match(reload, /if\s*\(notifyParent\)\s*emit\('refresh'\)/, 'reloadShots 必须按 notifyParent 控制是否通知父级刷新');
});

test('StoryboardStage：从步骤 2 切回步骤 1 时静默刷新镜头与配音总览（防异步轮询脱节）', () => {
  const goTabBody = stageSource.slice(stageSource.indexOf('async function goTab'), stageSource.indexOf('async function jumpToVoice'));
  assert.ok(goTabBody.length > 0, '找不到 goTab() 实现');
  assert.match(
    goTabBody,
    /prevTab === 'voices' && target === 'shots'/,
    'goTab 必须识别从步骤 2（voices）切回步骤 1（shots）的路径'
  );
  assert.match(
    goTabBody,
    /await reloadShots\(\{\s*notifyParent:\s*false\s*\}\)/,
    '从步骤 2 切回步骤 1 时必须静默刷新 shots 与 loadVoiceData，不向上 emit(refresh)'
  );
});

test('StoryboardStage：步骤 2 工具栏「刷新配音状态」必须同时刷新父级状态与可见 EpisodeVoicePanel', () => {
  assert.match(
    template,
    /@click="refreshVoiceStatus"[^>]*>刷新配音状态<\/button>/,
    '步骤 2 工具栏「刷新配音状态」必须绑定到 refreshVoiceStatus'
  );
  assert.doesNotMatch(
    template,
    /@click="onVoiceMutated"[^>]*>刷新配音状态<\/button>/,
    '「刷新配音状态」不得仅绑定 onVoiceMutated（会漏刷当前可见的 EpisodeVoicePanel）'
  );
  const refreshBody = stageSource.slice(
    stageSource.indexOf('async function refreshVoiceStatus'),
    stageSource.indexOf('async function generate')
  );
  assert.ok(refreshBody.length > 0, '找不到 refreshVoiceStatus() 实现');
  assert.match(refreshBody, /await reloadShots\(/, 'refreshVoiceStatus 必须刷新父级镜头与配音总览');
  assert.match(
    refreshBody,
    /voicePanelRef\.value\?\.load\?\.\(\)/,
    'refreshVoiceStatus 必须调用 voicePanelRef.value?.load?.() 刷新当前可见的 EpisodeVoicePanel'
  );
});

test('StoryboardStage：步骤 1 配音关联卡严禁拼出「— 秒」，且总览未加载时统一降级为「—」', () => {
  const fmtBody = stageSource.slice(stageSource.indexOf('function fmtSeconds('), stageSource.indexOf('function readPersistedTab('));
  assert.ok(fmtBody.length > 0, '找不到 fmtSeconds() 格式化函数');
  assert.match(fmtBody, /text === '—' \? '—' : `\$\{text\} 秒`/, 'fmtSeconds 在未知值时不得拼接单位「秒」');

  const cardStart = template.indexOf('<div class="voice-link-card">');
  const cardEnd = template.indexOf('</div>\n        </section>', cardStart);
  assert.ok(cardStart >= 0 && cardEnd > cardStart, '找不到步骤 1 右侧 voice-link-card 区段');
  const cardBlock = template.slice(cardStart, cardEnd);

  assert.doesNotMatch(cardBlock, /fmt\([^)]+\)\s*\+\s*' 秒'/, '不得直接把 fmt() 与「 秒」硬拼，否则未知值会渲染成「— 秒」');
  assert.match(cardBlock, /voiceDataReady \? fmtSeconds\(linkFor\(selected\)\.voiceDuration\) : '—'/, '实测配音时长必须使用 fmtSeconds 并在未加载时显示「—」');
  assert.match(cardBlock, /voiceDataReady \? fmtSeconds\(linkFor\(selected\)\.durationDelta\) : '—'/, '时长差值必须使用 fmtSeconds 并在未加载时显示「—」');
  assert.match(
    cardBlock,
    /<dt>角色 \/ 拟用音色<\/dt><dd>\{\{\s*voiceDataReady \?[\s\S]*?: '—'\s*\}\}<\/dd>/,
    'voiceDataReady=false 时角色/拟用音色必须显示「—」，不得误报「未关联角色 · 未配置音色」'
  );
  assert.match(
    cardBlock,
    /<dt>定稿配音版本<\/dt><dd>\{\{\s*voiceDataReady \?[\s\S]*?: '—'\s*\}\}<\/dd>/,
    'voiceDataReady=false 时定稿配音版本必须显示「—」，不得误报「未定稿」'
  );
  assert.match(
    cardBlock,
    /v-if="voiceDataReady && linkFor\(selected\)\.needsSync"/,
    'voiceDataReady=false 时不得展示 needsSync 提示'
  );
  assert.match(
    cardBlock,
    /v-else-if="voiceDataReady && linkFor\(selected\)\.hasDialogue === false"/,
    'voiceDataReady=false 时不得展示「无台词」失真提示'
  );
});

// ------------------------------------------------------------ 纯函数 & 组件口径一致

test('组件徽章口径与纯函数输出一致（无分镜必然落回步骤 1）', () => {
  // 组件落点来自 resolveStoryboardTab，这里用真实 payload 验证其与 summarize 的组合语义
  const progression = summarizeStoryboardVoiceProgress([], null);
  assert.equal(progression.shotsTabBadge, '待生成分镜');
  assert.match(progression.voicesTabBadge, /需先制作分镜/);
  const linkMap = buildShotVoiceLinkMap(null);
  assert.deepEqual(linkMap, {}, '空 payload 必须得到空字典，组件才能兜底 normalizeShotVoiceLink');
});

test('组件依赖的脏检测口径：台词改动必然判定为未保存', () => {
  const baseline = { id: 's1', dialogue: '旧台词', duration: 3, characters: ['林墨'] };
  const current = { id: 's1', dialogue: '新台词', duration: 3, characters: ['林墨'] };
  assert.equal(isShotDraftDirty(baseline, current), true);
  assert.equal(isShotDraftDirty(baseline, { ...baseline, dialogue: ' 旧台词 \n' }), false);
});

// ------------------------------------------------ 异步配音轮询与双向同步闭环

const EPISODE_VOICE_FILE = fileURLToPath(new URL('../EpisodeVoicePanel.vue', import.meta.url));
const SHOT_VOICE_FILE = fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url));
const episodeVoiceSource = readFileSync(EPISODE_VOICE_FILE, 'utf8');
const shotVoiceSource = readFileSync(SHOT_VOICE_FILE, 'utf8');

test('EpisodeVoicePanel：异步轮询完成、取消与重试都必须上抛 refresh 事件', () => {
  const cancelBody = episodeVoiceSource.slice(
    episodeVoiceSource.indexOf('async function cancel('),
    episodeVoiceSource.indexOf('async function retry(')
  );
  assert.ok(cancelBody.length > 0, '找不到 EpisodeVoicePanel.cancel()');
  assert.match(cancelBody, /emit\('refresh'\)/, '取消配音后必须通知父级刷新步骤 1 徽章');

  const retryBody = episodeVoiceSource.slice(
    episodeVoiceSource.indexOf('async function retry('),
    episodeVoiceSource.indexOf('async function generateAll(')
  );
  assert.ok(retryBody.length > 0, '找不到 EpisodeVoicePanel.retry()');
  assert.match(retryBody, /emit\('refresh'\)/, '重试配音后必须通知父级刷新步骤 1 徽章');

  const mountedBody = episodeVoiceSource.slice(
    episodeVoiceSource.indexOf('onMounted('),
    episodeVoiceSource.indexOf('onBeforeUnmount(')
  );
  assert.ok(mountedBody.length > 0, '找不到 EpisodeVoicePanel.onMounted() 轮询逻辑');
  assert.match(mountedBody, /if \(unmounted\) return/, '卸载后不得继续注册轮询定时器');
  assert.match(mountedBody, /finishedAny/, '轮询必须检测任一进行中任务结束（不止全部清零）');
  assert.match(mountedBody, /emit\('refresh'\)/, '异步配音任务轮询结束后必须上抛 refresh');
  assert.match(episodeVoiceSource, /defineExpose\(\{\s*load,\s*loadMissing\s*\}\)/, '必须暴露 load 与 loadMissing 供父级同步刷新');
});

test('ShotVoicePanel：单镜抽屉内轮询完成、取消与重试都必须上抛 refresh 事件', () => {
  const cancelBody = shotVoiceSource.slice(
    shotVoiceSource.indexOf('async function cancelJob('),
    shotVoiceSource.indexOf('async function retryJob(')
  );
  assert.ok(cancelBody.length > 0, '找不到 ShotVoicePanel.cancelJob()');
  assert.match(cancelBody, /emit\('refresh'\)/, '单镜取消配音后必须通知父级刷新');

  const retryBody = shotVoiceSource.slice(
    shotVoiceSource.indexOf('async function retryJob('),
    shotVoiceSource.indexOf('async function previewSync(')
  );
  assert.ok(retryBody.length > 0, '找不到 ShotVoicePanel.retryJob()');
  assert.match(retryBody, /emit\('refresh'\)/, '单镜重试配音后必须通知父级刷新');

  const mountedBody = shotVoiceSource.slice(
    shotVoiceSource.indexOf('onMounted('),
    shotVoiceSource.indexOf('onBeforeUnmount(')
  );
  assert.ok(mountedBody.length > 0, '找不到 ShotVoicePanel.onMounted() 轮询逻辑');
  assert.match(mountedBody, /if \(unmounted\) return/, '抽屉快速关闭后不得继续注册轮询定时器');
  assert.match(mountedBody, /emit\('refresh'\)/, '单镜异步配音任务轮询结束后必须上抛 refresh');
});

test('StoryboardStage：步骤 1 仅在 activeJobCount > 0 时只读轮询配音总览，不覆盖未保存草稿', () => {
  assert.match(stageSource, /import\s*\{[^}]*\bonBeforeUnmount\b[^}]*\}\s*from\s*'vue'/, '必须引入 onBeforeUnmount 清理轮询定时器');
  const pollBody = stageSource.slice(
    stageSource.indexOf('function stopVoicePoll('),
    stageSource.indexOf('function resetEpisodeState(')
  );
  assert.ok(pollBody.length > 0, '找不到步骤 1 只读轮询实现');
  assert.match(pollBody, /activeTab\.value === 'shots'/, '只读轮询只应在步骤 1 运行（步骤 2 由 EpisodeVoicePanel 负责）');
  assert.match(pollBody, /voiceProgress\.value\.activeJobCount > 0/, '只在存在进行中配音任务时轮询');
  assert.match(pollBody, /await loadVoiceData\(\)/, '轮询只能调用只读的 loadVoiceData()');
  assert.doesNotMatch(pollBody, /reloadShots\(|shots\.value\s*=|baselines\.value\s*=/, '步骤 1 轮询绝不得覆盖 shots/baselines（否则会冲掉未保存草稿）');
  assert.match(stageSource, /onBeforeUnmount\(\(\) => \{\s*stopVoicePoll\(\);\s*\}\)/, '组件卸载时必须清理配音轮询定时器');
});

test('StoryboardStage：切集与空 episodeId 彻底复位旧镜头/旧子步骤，jumpToShot 预选避免闪现旧镜头', () => {
  const resetBody = stageSource.slice(
    stageSource.indexOf('function resetEpisodeState('),
    stageSource.indexOf('async function loadLinks(')
  );
  assert.ok(resetBody.length > 0, '找不到 resetEpisodeState()');
  assert.match(resetBody, /stopVoicePoll\(\)/, '切集时必须先停掉旧集的只读轮询');
  assert.match(resetBody, /shots\.value = \[\]/, '切集时必须清空旧剧集镜头');
  assert.match(resetBody, /episodeVoiceData\.value = null/, '切集时必须清空旧剧集配音总览');
  assert.match(resetBody, /activeTab\.value = 'shots'/, '空 episodeId 或切集加载前必须复位回步骤 1');

  const loadStart = stageSource.indexOf('async function load()');
  const loadEmptyEnd = stageSource.indexOf('const episodeId = props.episodeId;', loadStart);
  assert.ok(loadStart >= 0 && loadEmptyEnd > loadStart, '找不到 load() 空 episodeId 守卫区段');
  const loadEmptyBody = stageSource.slice(loadStart, loadEmptyEnd);
  assert.match(loadEmptyBody, /resetEpisodeState\(\)/, '空 episodeId 时 load() 必须调用 resetEpisodeState() 复位 activeTab');

  const jumpShotBody = stageSource.slice(
    stageSource.indexOf('async function jumpToShot('),
    stageSource.indexOf('async function saveFromButton(')
  );
  assert.ok(jumpShotBody.length > 0, '找不到 jumpToShot() 实现');
  const selectAt = jumpShotBody.indexOf('selectedId.value = target');
  const goTabAt = jumpShotBody.indexOf("await goTab('shots')");
  assert.ok(selectAt >= 0 && goTabAt > selectAt, 'jumpToShot 必须在 goTab("shots") 之前选中目标镜头，避免切回步骤 1 时闪现旧镜头');
});

test('StoryboardStage：多镜脏状态保存按钮安全包装、精准写回与并发防呆', () => {
  assert.match(stageSource, /async function saveFromButton\(/, '保存按钮必须走异常安全的 saveFromButton，避免未捕获 Promise 拒绝');
  assert.match(template, /@click="saveFromButton"/, '保存按钮必须绑定到 saveFromButton');
  assert.match(template, /otherDirtyCount/, '右侧关联卡在存在其它脏镜头时必须诚实提示将一并保存');
  assert.match(template, /substep-dirty-tip/, '步骤 1 底部流转条在存在未保存镜头时必须提示将自动先保存');

  const saveBody = stageSource.slice(
    stageSource.indexOf('async function save()'),
    stageSource.indexOf('async function goTab')
  );
  assert.match(
    saveBody,
    /if \(!ids\.size && selected\.value\?\.id\) ids\.add\(selected\.value\.id\)/,
    '存在脏镜头时不得把未改动的当前选中镜头一并写回（避免误标 production_outdated）'
  );

  const goTabBody = stageSource.slice(
    stageSource.indexOf('async function goTab'),
    stageSource.indexOf('async function jumpToVoice')
  );
  assert.match(goTabBody, /if \(saving\.value\) return false/, '保存进行中必须拦住重复切页，防止并发双写');
  assert.match(goTabBody, /if \(props\.episodeId !== startEpisodeId\) return false/, '自动保存期间若已切集，不得污染新剧集子步骤');
});

// =====================================================================
// T18 · 分镜配音面板升级：逐行台词/旁白编辑、分角色音色与音效选择试听
// =====================================================================
//
// 为什么用 `import * as` 而不是具名导入：
//   T18 的四个新纯函数与业务侧（L3A）是并行开发的。若用具名导入，任一
//   符号缺失都会让**整个模块**在求值期抛 SyntaxError，从而把上面已有的
//   75 条基线用例一起打挂——失败会互相掩盖，也违反「不得弱化既有测试」。
//   命名空间导入让缺失符号只精准炸在下述 requireFn() 处，报错直接点名缺
//   哪个函数：既不误伤基线，也不做「缺失即跳过」的假通过。
import * as workspace from './storyboardWorkspace.js';

const PANEL_FILE = fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url));
const API_FILE = fileURLToPath(new URL('../../services/api.js', import.meta.url));

/** 断言 T18 契约函数已真实导出；刻意不 skip，避免零断言假通过。 */
function requireFn(name) {
  const fn = workspace[name];
  assert.equal(
    typeof fn,
    'function',
    `storyboardWorkspace.js 必须导出纯函数 ${name}（T18 语音面板逐行编辑/音效归一化的唯一口径来源）`
  );
  return fn;
}

// --------------------------------------------------------------- 夹具

/**
 * 后端 ShotOut 的真实结构（照抄 backend/app/schemas/episode.py:ShotOut）。
 * lines 元素照抄 AudioLineIn：type 只有 dialogue/narration，
 * narration + character = 内心独白，narration 无 character = 纯旁白。
 */
function shotOut(overrides = {}) {
  return {
    id: 'shot_t18',
    episode_id: 'ep_t18',
    shot_index: 1,
    duration: 5,
    scene: '雨夜天台',
    camera: '中景',
    characters: ['林墨'],
    action: '林墨握紧伞柄',
    dialogue: null,
    lines: [],
    sfx_tags: [],
    visual_prompt: 'rainy rooftop, cinematic',
    ...overrides,
  };
}

/** 后端 resolve_shot_sfx 的真实响应结构（照抄 sfx_service.py:resolve_shot_sfx）。 */
function sfxResolution(overrides = {}) {
  return {
    shot_id: 'shot_t18',
    shot_index: 1,
    tags: [],
    items: [],
    resolved_count: 0,
    missing_count: 0,
    file_missing_count: 0,
    not_audio_count: 0,
    unresolved_count: 0,
    ok: true,
    notes: [],
    cache_key: 'k0',
    ...overrides,
  };
}

/** 从多种可能命名中取一个计数（数值或数组长度），取不到返回 undefined。 */
function pickCount(target, names) {
  for (const name of names) {
    const value = name
      .split('.')
      .reduce((node, key) => (node == null ? node : node[key]), target);
    if (typeof value === 'number' && Number.isFinite(value)) return value;
    if (Array.isArray(value)) return value.length;
  }
  return undefined;
}

/**
 * 取归一化音效结果的计数。
 *
 * 契约只规定「resolved/missing/file_missing 归一与计数」，未钉死命名，故
 * 同时接受 camelCase / snake_case / counts.* / 数组长度四种自然写法；但
 * **必须**取到数值，取不到即失败——绝不允许把「结构对不上」静默当成 0。
 */
function sfxCount(result, kind) {
  const alias = {
    resolved: ['resolvedCount', 'resolved_count', 'counts.resolved', 'counts.resolvedCount', 'resolved'],
    missing: ['missingCount', 'missing_count', 'counts.missing', 'counts.missingCount', 'missing'],
    fileMissing: [
      'fileMissingCount',
      'file_missing_count',
      'counts.fileMissing',
      'counts.file_missing',
      'fileMissing',
      'file_missing',
    ],
    unresolved: ['unresolvedCount', 'unresolved_count', 'counts.unresolved', 'counts.unresolvedCount', 'unresolved'],
  }[kind];
  const value = pickCount(result, alias);
  assert.equal(
    typeof value,
    'number',
    `normalizeSfxResolution 结果必须暴露 ${kind} 计数（面板要显示「缺失 N 条」）；当前结构：${JSON.stringify(result)}`
  );
  return value;
}

// ------------------------------------------- normalizeAudioLines（视图模型）

test('T18 normalizeAudioLines：lines 逐行映射且字段齐全（type/character/text/voice/fallback_reason）', () => {
  const normalizeAudioLines = requireFn('normalizeAudioLines');

  const lines = normalizeAudioLines(
    shotOut({
      lines: [
        { type: 'dialogue', character: '林墨', text: '伞给我。' },
        { type: 'narration', character: '林墨', text: '他其实在发抖。' },
        { type: 'narration', character: null, text: '雨更大了。' },
      ],
      sfx_tags: ['rain'],
    })
  );

  assert.ok(Array.isArray(lines), 'normalizeAudioLines 必须返回数组');
  assert.equal(lines.length, 3, '三条 lines 必须逐行映射，绝不能合并或丢弃旁白行');

  // 顺序敏感：逐行编辑器按下标编辑，乱序会写错行。
  assert.deepEqual(
    lines.map((line) => line.text),
    ['伞给我。', '他其实在发抖。', '雨更大了。'],
    '必须保持后端下发顺序'
  );

  for (const [index, line] of lines.entries()) {
    for (const field of ['type', 'character', 'text', 'voice', 'fallback_reason']) {
      assert.ok(
        field in line,
        `第 ${index + 1} 行视图模型缺少字段 ${field}（契约：type/character/text/voice/fallback_reason）`
      );
    }
  }

  assert.equal(lines[0].type, 'dialogue');
  assert.equal(lines[0].character, '林墨');
  // narration 的 character 必须保留，否则「内心独白」会被误降级成「纯旁白」。
  assert.equal(lines[1].character, '林墨', 'narration 带 character 时必须保留说话人');
  assert.equal(lines[2].character, null, '纯旁白的 character 必须是 null，不能是空串');
});

test('T18 normalizeAudioLines：旧镜头无 lines 时从 dialogue 派生单行（绝不静默丢台词）', () => {
  const normalizeAudioLines = requireFn('normalizeAudioLines');

  const lines = normalizeAudioLines(shotOut({ dialogue: '林墨：风起了。', lines: [] }));

  assert.equal(lines.length, 1, '旧数据必须派生出恰好一条行，否则整镜台词凭空消失');
  assert.equal(lines[0].type, 'dialogue', '由 dialogue 派生的行类型应为 dialogue');
  assert.ok(
    String(lines[0].text || '').includes('风起了'),
    `派生的行必须承载原文台词，实际：${JSON.stringify(lines[0])}`
  );
});

test('T18 normalizeAudioLines：lines=[] 但 dialogue 存在时仍派生（与后端 normalize_audio_lines 口径一致）', () => {
  const normalizeAudioLines = requireFn('normalizeAudioLines');

  // 后端 normalize_audio_lines 对 [] 与 None 一视同仁，都会回落到 dialogue；
  // 前端若把 [] 当「明确无台词」就会与落库结果打架。
  const lines = normalizeAudioLines(shotOut({ dialogue: '旁白：夜深了。', lines: [] }));
  assert.equal(lines.length, 1, 'lines=[] 且 dialogue 非空时必须回落派生，和后端落库结果保持一致');
});

test('T18 normalizeAudioLines：无台词无旁白返回空数组（空状态走「纯画面镜头」而非报错）', () => {
  const normalizeAudioLines = requireFn('normalizeAudioLines');

  const lines = normalizeAudioLines(shotOut({ dialogue: null, lines: [] }));
  assert.deepEqual(lines, [], '既无 lines 也无 dialogue 时必须返回 []，由面板渲染「该镜为纯画面镜头」');
});

test('T18 normalizeAudioLines：空值/脏数据安全兜底，不抛异常（null 镜头与非数组 lines）', () => {
  const normalizeAudioLines = requireFn('normalizeAudioLines');

  assert.deepEqual(normalizeAudioLines(null), [], 'null 镜头必须安全返回 []');
  assert.deepEqual(normalizeAudioLines(undefined), [], 'undefined 镜头必须安全返回 []');
  assert.deepEqual(normalizeAudioLines({}), [], '缺字段镜头必须安全返回 []');

  // 历史脏库可能把 lines 写成字符串。此时绝不能抛，且应回落 dialogue。
  const dirty = normalizeAudioLines(shotOut({ lines: 'not-an-array', dialogue: '林墨：脏数据也要能编辑。' }));
  assert.ok(Array.isArray(dirty), '非数组 lines 必须安全兜底为数组');
  assert.equal(dirty.length, 1, '脏 lines 时必须回落到 dialogue 派生，不能整镜台词消失');

  // 行级脏数据：null / 非对象都不能打断整份视图模型。
  const dirtyRows = normalizeAudioLines(
    shotOut({ lines: [null, 'oops', { type: 'dialogue', character: '林墨', text: '正常行' }] })
  );
  assert.ok(Array.isArray(dirtyRows), '行级脏数据不能让整份归一化抛异常');
  assert.ok(
    dirtyRows.some((line) => String(line.text || '').includes('正常行')),
    '脏行必须被跳过，而合法的「正常行」必须保留'
  );
});

// --------------------------------------------------------- lineTypeBadge（徽章）

test('T18 lineTypeBadge：dialogue→对白、narration+character→内心、narration 无 character→旁白', () => {
  const lineTypeBadge = requireFn('lineTypeBadge');

  const dialogueBadge = lineTypeBadge({ type: 'dialogue', character: '林墨', text: '伞给我。' });
  assert.match(String(dialogueBadge), /对白/, `对白行徽章应含「对白」，实际：${dialogueBadge}`);

  // 内心独白：后端 type 只有 narration，是否「内心」完全取决于 character 是否存在。
  const innerBadge = lineTypeBadge({ type: 'narration', character: '林墨', text: '他其实在发抖。' });
  assert.match(String(innerBadge), /内心/, `narration+character 必须判为内心独白，实际：${innerBadge}`);

  const narrationBadge = lineTypeBadge({ type: 'narration', character: null, text: '雨更大了。' });
  assert.match(String(narrationBadge), /旁白/, `narration 无 character 必须判为旁白，实际：${narrationBadge}`);

  // 空串 character 等价于无说话人（后端把空串归一化为 None）。
  const blankCharacterBadge = lineTypeBadge({ type: 'narration', character: '', text: '雨更大了。' });
  assert.match(String(blankCharacterBadge), /旁白/, `character 为空串时必须按纯旁白处理，实际：${blankCharacterBadge}`);
});

test('T18 lineTypeBadge：大小写/空白与未知类型安全兜底（不抛异常、不静默冒充对白）', () => {
  const lineTypeBadge = requireFn('lineTypeBadge');

  // 后端会 strip().lower()，但历史脏数据可能带大写或首尾空白。
  assert.match(
    String(lineTypeBadge({ type: ' NARRATION ', character: null, text: 'x' })),
    /旁白/,
    'type 的大小写与首尾空白必须归一化'
  );
  assert.match(
    String(lineTypeBadge({ type: 'Dialogue', character: '林墨', text: 'x' })),
    /对白/,
    'dialogue 大小写不应影响徽章判定'
  );

  for (const bad of [null, undefined, {}, { type: 'sfx', text: 'boom' }]) {
    const badge = lineTypeBadge(bad);
    assert.equal(typeof badge, 'string', `未知行输入必须返回字符串徽章，实际：${JSON.stringify(bad)}`);
    assert.ok(String(badge).length > 0, '徽章文案不得为空，否则面板会渲染出空白徽标');
  }
});

// -------------------------------------------------- normalizeSfxResolution（音效）

test('T18 normalizeSfxResolution：计数与后端字段逐一对齐（resolved/missing/file_missing）', () => {
  const normalizeSfxResolution = requireFn('normalizeSfxResolution');

  // 夹具照抄 resolve_shot_sfx 真实返回：
  // rain 命中、thunder 未找到、door 命中但文件丢失、voice 命中但非音频。
  const payload = sfxResolution({
    tags: ['door', 'rain', 'thunder', 'voice'],
    items: [
      {
        tag: 'door',
        status: 'file_missing',
        asset_id: 'asset_door',
        file_path: null,
        mime_type: 'audio/mpeg',
        file_size: null,
        message: '标签 door 对应的音效文件已丢失，请重新上传',
      },
      {
        tag: 'rain',
        status: 'resolved',
        asset_id: 'asset_rain',
        file_path: 'projects/p1/audio/rain.mp3',
        mime_type: 'audio/mpeg',
        file_size: 2048,
        message: null,
      },
      {
        tag: 'thunder',
        status: 'missing',
        asset_id: null,
        file_path: null,
        mime_type: null,
        file_size: null,
        message: '未找到标签 thunder 对应的音效，请上传或移除该标签',
      },
      {
        tag: 'voice',
        status: 'not_audio',
        asset_id: 'asset_voice',
        file_path: null,
        mime_type: 'image/png',
        file_size: 1024,
        message: '标签 voice 对应的素材不是音频文件，请更换为音频素材',
      },
    ],
    resolved_count: 1,
    missing_count: 1,
    file_missing_count: 1,
    not_audio_count: 1,
    unresolved_count: 3,
    ok: false,
    notes: ['未找到标签 thunder 对应的音效，请上传或移除该标签'],
    cache_key: 'k1',
  });

  const result = normalizeSfxResolution(payload);

  assert.equal(sfxCount(result, 'resolved'), payload.resolved_count, 'resolved 计数必须与后端 resolved_count 完全一致');
  assert.equal(sfxCount(result, 'missing'), payload.missing_count, 'missing 计数必须与后端 missing_count 完全一致');
  assert.equal(
    sfxCount(result, 'fileMissing'),
    payload.file_missing_count,
    'file_missing 计数必须与后端 file_missing_count 完全一致'
  );

  // 归一化后仍必须能定位「缺失的是哪个标签」，否则面板无法给出「去上传音效」引导。
  const serialized = JSON.stringify(result);
  assert.ok(serialized.includes('thunder'), '必须保留缺失标签名，供面板指引用户上传对应音效');
  assert.ok(
    serialized.includes('音效'),
    '必须保留后端中文可操作提示（如「请上传…音效」），否则缺失警示只剩标签名'
  );
});

test('T18 normalizeSfxResolution：空/缺失载荷不伪造命中（全 0 计数 + ok 为真）', () => {
  const normalizeSfxResolution = requireFn('normalizeSfxResolution');

  for (const empty of [null, undefined, sfxResolution()]) {
    const result = normalizeSfxResolution(empty);
    assert.equal(sfxCount(result, 'resolved'), 0, '无载荷时 resolved 必须是 0');
    assert.equal(sfxCount(result, 'missing'), 0, '无标签时不得凭空报 missing');
    assert.equal(sfxCount(result, 'fileMissing'), 0, '无载荷时 file_missing 必须是 0');
    assert.equal(result.ok, true, '无音效标签的镜头应视为 ok=true（空状态不是错误）');
  }
});

test('T18 normalizeSfxResolution：未知状态不得被当成命中（禁止静默绿灯）', () => {
  const normalizeSfxResolution = requireFn('normalizeSfxResolution');

  const result = normalizeSfxResolution(
    sfxResolution({
      tags: ['weird'],
      items: [
        {
          tag: 'weird',
          status: 'pending_something',
          asset_id: null,
          file_path: null,
          mime_type: null,
          file_size: null,
          message: null,
        },
      ],
      resolved_count: 0,
      missing_count: 0,
      file_missing_count: 0,
      not_audio_count: 0,
      unresolved_count: 1,
      ok: false,
      notes: [],
    })
  );

  assert.equal(sfxCount(result, 'resolved'), 0, '未知状态绝不能计入 resolved');
  // 未知状态必须落到 unresolved，避免面板显示「全部命中」而实际放不出声音。
  const unresolved = pickCount(result, [
    'unresolvedCount',
    'unresolved_count',
    'counts.unresolved',
    'counts.unresolvedCount',
    'unresolved',
  ]);
  if (unresolved !== undefined) {
    assert.equal(unresolved, 1, '未知状态必须计入 unresolved，让面板显示缺失警示');
  }
  assert.equal(result.ok, false, '存在未解析标签时 ok 必须为 false');
});

// ------------------------------------------------ canGenerateLinesVoice（前置条件）

test('T18 canGenerateLinesVoice：存在可合成行才允许生成，空态/纯空白必须禁用', () => {
  const canGenerateLinesVoice = requireFn('canGenerateLinesVoice');

  assert.equal(
    canGenerateLinesVoice(shotOut({ lines: [{ type: 'dialogue', character: '林墨', text: '伞给我。' }] })),
    true,
    '有对白行时必须允许生成配音'
  );

  assert.equal(
    canGenerateLinesVoice(shotOut({ lines: [{ type: 'narration', character: null, text: '雨更大了。' }] })),
    true,
    '只有旁白行时也必须允许生成（旁白需要配音）'
  );

  assert.equal(
    canGenerateLinesVoice(shotOut({ dialogue: '林墨：风起了。', lines: [] })),
    true,
    '旧镜头仅有 dialogue 时必须允许生成，否则老数据全部变成死按钮'
  );

  assert.equal(
    canGenerateLinesVoice(shotOut({ lines: [{ type: 'dialogue', character: '林墨', text: '   ' }] })),
    false,
    '纯空白文本不可合成，必须禁用生成按钮'
  );

  assert.equal(
    canGenerateLinesVoice(shotOut({ lines: [], dialogue: null })),
    false,
    '无行时禁用生成（验收要求：无行时禁用生成）'
  );

  assert.equal(canGenerateLinesVoice(null), false, 'null 镜头必须安全返回 false，不能抛异常');
  assert.equal(canGenerateLinesVoice({}), false, '缺字段镜头必须安全返回 false');
});

// ------------------------------------------------- 面板 / API 接线静态契约

test('T18 api.js：新增音效解析、音效库列表与行更新三个封装，且打到真实后端路由', () => {
  const apiSource = readFileSync(API_FILE, 'utf8');

  assert.match(apiSource, /getShotSfxResolution/, 'api.js 必须提供 getShotSfxResolution（GET /shots/{id}/sfx-resolution）');
  assert.match(apiSource, /listSfxAssets/, 'api.js 必须提供 listSfxAssets（项目音效库列表）');
  assert.match(apiSource, /updateShotAudioLines/, 'api.js 必须提供 updateShotAudioLines（提交 lines/sfx）');

  // 路由真实性：后端 assets.py 实际暴露 /shots/{id}/sfx-resolution。
  assert.match(
    apiSource,
    /\/shots\/\$\{[^}]+\}\/sfx-resolution/,
    'getShotSfxResolution 必须调用 /shots/{id}/sfx-resolution，不能自造不存在的路由'
  );
  // 后端实际是 /projects/{id}/sfx-assets；容忍 /sfx 前缀，但必须指向真实音效库入口。
  assert.match(
    apiSource,
    /\/projects\/\$\{[^}]+\}\/sfx/,
    'listSfxAssets 必须调用 /projects/{id}/sfx(-assets)，与后端 assets.py 路由保持一致'
  );
});

test('T18 ShotVoicePanel.vue：逐行编辑/音效/试听全部接到真实纯函数与 API，无死按钮', () => {
  const panelSource = readFileSync(PANEL_FILE, 'utf8');

  // 1) 必须复用 storyboardWorkspace 的归一化口径，禁止面板内另写一套 mappings。
  assert.match(
    panelSource,
    /from '@\/components\/stages\/storyboardWorkspace(?:\.js)?'/,
    'ShotVoicePanel 必须从 storyboardWorkspace 引入归一化纯函数'
  );
  for (const fn of ['normalizeAudioLines', 'lineTypeBadge', 'normalizeSfxResolution', 'canGenerateLinesVoice']) {
    assert.match(panelSource, new RegExp(fn), `ShotVoicePanel 必须使用纯函数 ${fn}，保证与契约测试同一口径`);
  }

  // 2) 三个 T18 API 必须真实接线（禁止只声明不调用）。
  for (const apiFn of ['getShotSfxResolution', 'listSfxAssets', 'updateShotAudioLines']) {
    assert.match(panelSource, new RegExp(`api\\.${apiFn}\\(`), `ShotVoicePanel 必须以 api.${apiFn}() 真实调用`);
  }

  // 3) 生成按钮前置条件必须绑定 canGenerateLinesVoice（禁止死按钮 / 永远可点）。
  assert.match(
    panelSource,
    /:disabled="[^"]*(?:canGenerateLinesVoice|canGenerate)/,
    '生成配音按钮的 disabled 必须绑定 canGenerateLinesVoice（或其 canGenerate* 计算属性），无台词镜头不得可点'
  );

  // 4) 试听必须使用真实 audio 元素（试听不是假按钮）。
  assert.match(panelSource, /<audio/, '音效/音色试听必须渲染真实 <audio> 元素');

  // 5) 验收点名的两类引导与空状态文案必须存在。
  assert.match(panelSource, /去上传音效/, '未命中音效标签必须提供「去上传音效」引导');
  assert.match(panelSource, /去补角色档案/, '说话人无角色档案时必须提供「去补角色档案」链接');
  assert.match(panelSource, /纯画面镜头/, '无台词无旁白无音效时必须给出「该镜为纯画面镜头」说明而非报错');
});

// ------------------------------------------ T18 引导按钮：单一判定口径（契约）

/**
 * 上一轮返工的根因有两条，必须都在测试里钉死：
 *
 *   ① 面板把「可点性」判了两次（guideActionAttrs 与模板 :disabled），两处可漂移；
 *   ② 「去上传音效」在父级未接线时退化成本机 curl 手册命令（还硬编码
 *      localhost:8000），既不是真实入口，也没把降级写进快照。
 *
 * 修法：判定收敛成 storyboardWorkspace.resolveGuideActionState 纯函数，面板只
 * 渲染它的结果。因此这里**直接 import 纯函数**测三个分支——不再用字符串切片 +
 * new Function 重拼生产代码（那种测试只验证测试自己拼出来的闭包，永远发现不了
 * 「父级没接线」这类真实集成缺陷）。
 */
test('T18 resolveGuideActionState：缺项目 → 一律禁用并给出中文原因（禁止死按钮）', () => {
  for (const kind of ['go-characters', 'go-sfx-upload']) {
    const state = resolveGuideActionState({ kind, hasProject: false, listenerAttached: false });
    assert.equal(state.kind, kind);
    assert.equal(state.enabled, false, `${kind}：无项目时必须禁用`);
    assert.match(state.reason, /项目/, `${kind}：原因必须明确指出缺的是项目选择`);
  }
  assert.match(resolveGuideActionState({ kind: 'go-characters', hasProject: false }).reason, /角色档案/);
  assert.match(resolveGuideActionState({ kind: 'go-sfx-upload', hasProject: false }).reason, /音效库/);
});

test('T18 resolveGuideActionState：父级已接线 → mode=emit（真实跳转，不加兜底提示）', () => {
  for (const kind of ['go-characters', 'go-sfx-upload']) {
    const state = resolveGuideActionState({ kind, hasProject: true, listenerAttached: true });
    assert.equal(state.enabled, true);
    assert.equal(state.mode, 'emit', `${kind}：父级监听存在时必须交给父级真实跳转`);
    assert.doesNotMatch(state.reason, /未接|手册|curl|localhost/, '已接线时不得再显示兜底提示');
  }
});

test('T18 resolveGuideActionState：父级未接线 → 音效走真实上传(upload)，角色只能 hint', () => {
  const sfx = resolveGuideActionState({ kind: 'go-sfx-upload', hasProject: true, listenerAttached: false });
  assert.equal(sfx.enabled, true, '有项目时音效引导必须可点（面板内有真实上传入口）');
  assert.equal(sfx.mode, 'upload', '音效引导必须落到面板内真实上传，而不是手册式提示');
  assert.doesNotMatch(sfx.reason, /curl|localhost|http:/, '禁止在前端给出本机调试命令/地址');

  const characters = resolveGuideActionState({ kind: 'go-characters', hasProject: true, listenerAttached: false });
  assert.equal(characters.enabled, true);
  assert.equal(characters.mode, 'hint', '角色入口本仓不存在独立页面，只能是显式提示');
  assert.match(characters.reason, /当前页未接角色入口/, '提示必须如实说明未接入口，不得伪称跳转');
});

test('T18 resolveGuideActionState：未知目标安全降级为禁用（不抛异常、不误开）', () => {
  for (const input of [undefined, null, {}, { kind: 'go-nowhere', hasProject: true, listenerAttached: true }]) {
    const state = resolveGuideActionState(input);
    assert.equal(state.enabled, false);
    assert.equal(state.mode, 'hint');
    assert.ok(state.reason, '即使未知目标也必须给出中文原因');
  }
});

test('T18 ShotVoicePanel.vue：引导按钮无硬编码地址/调试命令，音效走真实上传入口', () => {
  const panelSource = readFileSync(PANEL_FILE, 'utf8');

  // ① 严禁硬编码本机地址或手册式上传命令（上一轮的打回点）。
  assert.doesNotMatch(panelSource, /localhost/, '面板不得硬编码 localhost 地址');
  assert.doesNotMatch(panelSource, /curl\s/, '面板不得给出 curl 手册命令代替真实入口');
  assert.doesNotMatch(panelSource, /http:\/\/127\.0\.0\.1/, '面板不得硬编码后端地址');

  // ② 音效上传必须是真实入口：隐藏 file input + api.uploadSfxAsset。
  assert.match(panelSource, /uploadSfxAsset\(/, '面板必须调用 api.uploadSfxAsset 真实上传音效');
  assert.match(panelSource, /type="file"[^>]*accept="audio\/\*"|accept="audio\/\*"[^>]*type="file"/s, '必须渲染 accept="audio/*" 的文件选择框');
  assert.match(panelSource, /@change="onSfxFileChange"/, 'file input 必须绑定 change 处理，否则选了文件毫无反应');

  // ③ 判定单源化：面板必须复用 resolveGuideActionState，且模板不再二次调用判定。
  assert.match(panelSource, /resolveGuideActionState/, '面板必须使用纯函数 resolveGuideActionState 作为唯一判定口径');
  const template = panelSource.slice(panelSource.indexOf('<template>'));
  assert.doesNotMatch(
    template,
    /resolveGuideAction\(/,
    '模板里不得再直接调用 resolveGuideAction（双份判定会漂移，:disabled 与 data-action-enabled 会自相矛盾）',
  );
});

test('T18 api.js：uploadSfxAsset 打到真实后端路由且不手写 Content-Type（multipart boundary 必须由浏览器生成）', () => {
  const apiSource = readFileSync(API_FILE, 'utf8');
  assert.match(apiSource, /uploadSfxAsset/, 'api.js 必须提供 uploadSfxAsset');
  const start = apiSource.indexOf('uploadSfxAsset');
  const body = apiSource.slice(start, start + 1600);
  assert.match(body, /\/projects\/\$\{[^}]+\}\/sfx-assets/, '必须 POST /projects/{id}/sfx-assets（后端 assets.py 真实路由）');
  assert.match(body, /method:\s*"POST"/, '音效上传必须是 POST');
  assert.match(body, /new FormData\(\)/, '必须用 FormData 提交文件');
  assert.doesNotMatch(body, /Content-Type/, 'Multipart 请求严禁手写 Content-Type，否则 boundary 丢失导致 422');
});

test('T18 面板：切换镜头必须清空并重载音效命中（避免残留上一镜 missing 警示）', () => {
  const panelSource = readFileSync(PANEL_FILE, 'utf8');
  const watchStart = panelSource.indexOf('watch(\n  () => props.shotId,');
  assert.ok(watchStart > 0, '找不到 props.shotId 的 watch');
  const watchBody = panelSource.slice(watchStart, watchStart + 2200);
  assert.match(
    watchBody,
    /sfxResolution\.value\s*=\s*normalizeSfxResolution\(null\)/,
    '切镜头必须先清空 sfxResolution，否则上一镜的命中/缺失状态会残留',
  );
  assert.match(watchBody, /loadSfxResolution\(\)/, '切镜头必须重载音效命中');
  assert.match(watchBody, /playingSfxTag\.value\s*=\s*''/, '切镜头必须复位试听播放态');
});

test('T18 normalizeLineState：failed/cancelled 必须透出失败态，不得折叠成「N 行待生成」', () => {
  const plan = [
    { source_index: 1, text: '走。' },
    { source_index: 2, text: '雨停了。' },
  ];
  const failed = normalizeLineState({
    status: 'failed',
    line_plan: plan,
    line_state: { total: 2, done: 0, pending: 0, status: 'failed', failed: true, failed_lines: 2, per_line_progress: false },
  });
  assert.equal(failed.failed, true, '后端显式 failed 必须被前端识别');
  assert.equal(failed.pending, 0, '失败时不得再显示「N 行待生成」（那是掩盖异常分支）');
  assert.equal(failed.failedLines, 2, '失败行数必须来自后端 failed_lines');

  // 老后端（没有 failed 字段）也必须按 status 兜底识别，不得静默当成未开始
  const legacyCancelled = normalizeLineState({
    status: 'cancelled',
    line_plan: plan,
    line_state: { total: 2, done: 0, pending: 2, status: 'cancelled', per_line_progress: false },
  });
  assert.equal(legacyCancelled.failed, true);
  assert.equal(legacyCancelled.pending, 0);

  // 正常进行中仍然如实显示待生成行数
  const running = normalizeLineState({
    status: 'running',
    line_plan: plan,
    line_state: { total: 2, done: 0, pending: 2, status: 'running', failed: false, per_line_progress: false },
  });
  assert.equal(running.failed, false);
  assert.equal(running.pending, 2);

  // 无任务（空载荷）时不得伪造任何失败态
  const empty = normalizeLineState(null);
  assert.equal(empty.failed, false);
  assert.equal(empty.total, 0);
});

test('T18 buildShotLinesPayload：显式清空 lines 不发 dialogue（原文由后端保留，不再靠前端回传）', () => {
  // 清空台词行时只发 lines: []，绝不带上 dialogue 键——后端只在调用方显式
  // 传 dialogue 时才改展示字段，因此前端不回传就意味着「保留作者原文」。
  const cleared = buildShotLinesPayload([], ['rain']);
  assert.deepEqual(cleared.lines, []);
  assert.equal('dialogue' in cleared, false, '清空音频行不应连展示原文一起提交');
  // lines=null 表示「本次不改音频行」，请求体里连 lines 键都不该出现
  const sfxOnly = buildShotLinesPayload(null, ['door']);
  assert.equal('lines' in sfxOnly, false);
});

test('T18 derivedDialogue：只收对白行，旁白不得混入展示原文（与后端 derive_dialogue 同口径）', () => {
  // 面板保存时用它将「行 → dialogue」回写；若把旁白算进来，只剩旁白的镜头
  // 会凭空多出一句台词，字幕/导出/「有没有台词」判断全部偏移。
  assert.equal(
    derivedDialogue([
      { type: 'dialogue', character: '林昭', text: '你终于来了。' },
      { type: 'narration', character: null, text: '雨点砸在伞面上。' },
    ]),
    '林昭：你终于来了。',
  );
  // 多条对白用「；」拼接（与后端一致）
  assert.equal(
    derivedDialogue([
      { type: 'dialogue', character: '林昭', text: '走。' },
      { type: 'dialogue', character: '沈青', text: '等一下。' },
    ]),
    '林昭：走。；沈青：等一下。',
  );
  // 只剩旁白 / 空输入 → null（显式清空展示字段，而不是保留过期旧对白）
  assert.equal(derivedDialogue([{ type: 'narration', character: null, text: '风停了。' }]), null);
  assert.equal(derivedDialogue([]), null);
  assert.equal(derivedDialogue(null), null);
  // 脏数据安全：缺 text 的行跳过，未知 type 不冒充对白
  assert.equal(
    derivedDialogue([{ type: 'dialogue', character: '林昭', text: '  ' }, { type: 'sing', text: 'x' }]),
    null,
  );
});

// -------------------------------------- T18 复审 · 上传回执文案（纯函数化）

test('T18 buildSfxUploadNotice：重新解析成功且无残留 → 纯成功回执，不含「未命中」', () => {
  const buildSfxUploadNotice = requireFn('buildSfxUploadNotice');

  const notice = buildSfxUploadNotice({
    fileName: 'rain.mp3',
    tags: ['rain'],
    problemCount: 0,
    refreshFailed: false,
  });
  assert.match(notice, /已上传音效「rain\.mp3」/, '成功回执必须包含文件名');
  assert.match(notice, /标签：rain/, '成功回执必须带上接口返回的标签');
  assert.match(notice, /已全部命中/, '无残留时必须明确「已全部命中」');
  assert.doesNotMatch(notice, /未命中|刷新失败/, '全部命中时不得再出现未命中/失败字样');
});

test('T18 buildSfxUploadNotice：重新解析成功但仍有未命中 → 明确标注是「重新解析后」的结论', () => {
  const buildSfxUploadNotice = requireFn('buildSfxUploadNotice');

  const notice = buildSfxUploadNotice({
    fileName: 'door.mp3',
    tags: ['door'],
    problemCount: 2,
    refreshFailed: false,
  });
  assert.match(notice, /已上传音效「door\.mp3」/, '成功回执必须先陈述上传事实');
  assert.match(notice, /重新解析后本镜仍有 2 个音效标签未命中/, '残留计数必须明确来自重新解析之后');
  assert.match(notice, /标签与本镜标签一致/, '必须引导用户核对上传标签');
});

test('T18 buildSfxUploadNotice：重新解析失败 → 绝不引用计数，如实说明刷新失败（阻断 Bug 回归）', () => {
  const buildSfxUploadNotice = requireFn('buildSfxUploadNotice');

  // 回归场景：loadSfxResolution() 网络失败时 sfxResolution 已被清空，
  // 旧实现会把过期/清空的计数拼成确定性的「仍有 N 个未命中」——静默错误状态。
  const notice = buildSfxUploadNotice({
    fileName: 'thunder.mp3',
    tags: ['thunder'],
    problemCount: 3, // 即使调用方误传了计数，失败分支也绝不引用它
    refreshFailed: true,
  });
  assert.match(notice, /已上传音效「thunder\.mp3」/, '上传成功事实必须保留');
  assert.match(notice, /刷新失败/, '必须如实说明命中情况刷新失败');
  assert.match(notice, /刷新状态/, '必须给出可操作的重试入口');
  assert.doesNotMatch(notice, /仍有\s*\d+\s*个/, '刷新失败时严禁引用任何未命中计数');
  assert.doesNotMatch(notice, /已全部命中/, '刷新失败时不得宣称全部命中');
});

test('T18 buildSfxUploadNotice：脏输入安全兜底（空文件名 / 非数组标签 / 非法计数）', () => {
  const buildSfxUploadNotice = requireFn('buildSfxUploadNotice');

  const fallback = buildSfxUploadNotice({});
  assert.match(fallback, /已上传音效「音频文件」/, '缺文件名时必须用「音频文件」兜底');
  assert.match(fallback, /已全部命中/, '计数缺失（null/undefined）按无残留处理');

  const dirty = buildSfxUploadNotice({ fileName: '  ', tags: 'rain', problemCount: 'oops' });
  assert.match(dirty, /已上传音效「音频文件」/, '空白文件名必须兜底，标签非数组时不得拼出「undefined」');
  assert.doesNotMatch(dirty, /undefined|NaN/);

  assert.equal(typeof buildSfxUploadNotice(null), 'string', 'null 输入不得抛异常');
  assert.equal(typeof buildSfxUploadNotice('oops'), 'string', '非对象输入不得抛异常');
});

test('T18 ShotVoicePanel.vue：上传回执只经 buildSfxUploadNotice 组装，不再手工拼接计数', () => {
  const panelSource = readFileSync(PANEL_FILE, 'utf8');

  assert.match(panelSource, /buildSfxUploadNotice/, '面板必须复用纯函数 buildSfxUploadNotice 组装上传回执');

  const uploadBody = panelSource.slice(
    panelSource.indexOf('async function uploadSfxFile('),
    panelSource.indexOf('function onSfxFileChange(')
  );
  assert.ok(uploadBody.length > 0, '找不到 uploadSfxFile() 实现');
  // 阻断 Bug 的形态：成功回执后面再 `notice.value +=` 追加基于刷新结果的计数断言。
  assert.doesNotMatch(
    uploadBody,
    /notice\.value\s*\+=/,
    '上传回执不得二次拼接（刷新失败时会把过期计数拼成确定性结论）'
  );
  assert.match(uploadBody, /refreshFailed\s*=\s*resolved\s*===\s*SFX_RESOLVE_FAILED/, '必须把「重新解析是否失败」显式传给文案纯函数');
  assert.match(
    uploadBody,
    /problemCount:\s*problems|countReliable\s*\?\s*sfxProblemCount\.value\s*:\s*null/,
    '刷新失败时必须传 null 计数，绝不引用旧状态'
  );
  // 三态返回值是真值字符串，若不逐项比较就会把「解析失败 / 无镜头」当成成功。
  assert.doesNotMatch(
    uploadBody,
    /refreshFailed:\s*!resolved/,
    '返回值是 \'ok\'|\'no-shot\'|\'failed\' 三态字符串，禁止用 !resolved 布尔化（永远为 false）'
  );

  // loadSfxResolution 必须把三态结果返回给调用方，否则上传回执无法区分
  // 「真的重新解析过」「失败后被清空的旧状态」「压根没有镜头」。
  const loaderBody = panelSource.slice(
    panelSource.indexOf('async function loadSfxResolution('),
    panelSource.indexOf('async function loadSfxAssets(')
  );
  assert.ok(loaderBody.length > 0, '找不到 loadSfxResolution() 实现');
  assert.match(loaderBody, /return SFX_RESOLVE_NO_SHOT/, '没有 shotId 必须返回 no-shot（不得谎报成失败）');
  assert.match(loaderBody, /return SFX_RESOLVE_OK/, '解析成功必须返回 ok');
  assert.match(loaderBody, /return SFX_RESOLVE_FAILED/, '解析失败必须返回 failed，调用方据此放弃计数结论');
  assert.doesNotMatch(loaderBody, /return true|return false/, '三态口径下不得再返回布尔值');
});

test('T18 buildSfxUploadNotice：无镜头可解析时既不说「全部命中」也不谎报「刷新失败」', () => {
  const buildSfxUploadNotice = requireFn('buildSfxUploadNotice');
  const unresolved = buildSfxUploadNotice({ fileName: 'rain.wav', tags: ['rain'], unresolved: true });
  assert.match(unresolved, /已上传音效「rain\.wav」/, '上传事实必须保留');
  assert.match(unresolved, /没有可解析的镜头/, '无镜头场景必须如实说明');
  assert.doesNotMatch(unresolved, /全部命中|刷新失败/, '既不能报假绿也不能谎报故障');

  // refreshFailed 优先级最高：真的失败时不得被 unresolved 分支掩盖。
  const failed = buildSfxUploadNotice({ fileName: 'rain.wav', unresolved: true, refreshFailed: true });
  assert.match(failed, /刷新失败/, '真实刷新失败必须优先如实报告');
});

// -------------------------------------- T18 复审 · 引导事件接线的显式声明

test('T18 resolveGuideListenerAttached：显式声明优先于 vnode 嗅探（wrapper/插槽转发不再误判）', () => {
  const resolveGuideListenerAttached = requireFn('resolveGuideListenerAttached');

  // 显式 false 必须压过 vnode 里残留的键（父级显式声明「没接」就是没接）。
  assert.equal(
    resolveGuideListenerAttached({ explicit: false, vnodeProps: { onGoSfxUpload: () => {} }, kind: 'go-sfx-upload' }),
    false,
    '显式 false 必须优先，即使 vnode.props 里恰好有同名键'
  );
  // 显式 true 在 vnode 嗅探失效（v-bind 对象 / 插槽转发 / 中间 wrapper）时兜底。
  assert.equal(
    resolveGuideListenerAttached({ explicit: true, vnodeProps: {}, kind: 'go-sfx-upload' }),
    true,
    '显式 true 必须在嗅探不到键时仍然生效'
  );
});

test('T18 resolveGuideListenerAttached：未显式声明时退回 vnode 嗅探（既有调用方零变化）', () => {
  const resolveGuideListenerAttached = requireFn('resolveGuideListenerAttached');

  assert.equal(
    resolveGuideListenerAttached({ explicit: null, vnodeProps: { onGoSfxUpload: () => {} }, kind: 'go-sfx-upload' }),
    true,
    'kebab-case 事件名必须转换为 onGoSfxUpload 键'
  );
  assert.equal(
    resolveGuideListenerAttached({ explicit: null, vnodeProps: { onGoCharacters: () => {} }, kind: 'go-characters' }),
    true
  );
  assert.equal(
    resolveGuideListenerAttached({ explicit: null, vnodeProps: {}, kind: 'go-sfx-upload' }),
    false,
    '父级未监听时必须判定为未接线'
  );
  // 脏输入安全：null/非对象/空 kind 一律 false，不抛异常。
  assert.equal(resolveGuideListenerAttached(null), false);
  assert.equal(resolveGuideListenerAttached({}), false);
  assert.equal(resolveGuideListenerAttached({ vnodeProps: 'oops', kind: 'go-sfx-upload' }), false);
});

test('T18 ShotVoicePanel.vue：引导接线判定走显式 props + 纯函数，不再裸嗅探 vnode', () => {
  const panelSource = readFileSync(PANEL_FILE, 'utf8');

  assert.match(panelSource, /goSfxUploadAttached/, '面板必须声明 goSfxUploadAttached 显式 props');
  assert.match(panelSource, /goCharactersAttached/, '面板必须声明 goCharactersAttached 显式 props');
  assert.match(
    panelSource,
    /resolveGuideListenerAttached\(/,
    '接线判定必须收敛到纯函数 resolveGuideListenerAttached，契约测试才能锁定'
  );

  const detectBody = panelSource.slice(
    panelSource.indexOf('function detectListenerAttached('),
    panelSource.indexOf('function resolveGuideAction(')
  );
  assert.ok(detectBody.length > 0, '找不到 detectListenerAttached() 实现');
  assert.doesNotMatch(
    detectBody,
    /hasOwnProperty/,
    '组件内不得再直接嗅探 vnode.props（判定必须全部在纯函数里，避免双份漂移）'
  );
});

// ---------------------------------- T18 复审 · 上传回执的时序回归（组件级）

/**
 * 阻断 Bug 回归：uploadSfxFile() 成功后紧接着 loadShot(true) 与 emit('refresh')，
 * 而 notice 在多个刷新路径上都会被置空。旧实现把回执写进 notice，于是真实界面里
 * 用户根本看不到上传结果（纯函数测试全绿也照样是静默丢弃）。
 *
 * 这里直接执行组件真实的 <script setup>：用 asModule() 提供 ref/computed/watch 等
 * 最小响应式实现，api 与非纯函数 import 全部替换成桩，然后按真实顺序驱动
 * uploadSfxFile →（内部）loadSfxResolution / loadShot → emit('refresh')
 * → 父级改 props 触发 watch 重载，最后断言回执仍在、而 notice 已被清空。
 */
function loadShotVoicePanelHarness() {
  const panelFile = fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url));
  const { descriptor, errors } = parse(readFileSync(panelFile, 'utf8'), { filename: panelFile });
  assert.equal(errors.length, 0, `ShotVoicePanel.vue 解析失败：${JSON.stringify(errors[0] || '')}`);
  let code = descriptor.scriptSetup?.content || descriptor.script?.content || '';
  assert.ok(code.length > 1000, '未能取出 ShotVoicePanel.vue 的 <script setup> 内容');

  /**
   * 默认导入 → 注入桩：`import { api } from '../services/api'` ⇒ `const api = H.api`。
   * 刻意全部用 [ \t] 而不是 \s：\s 会跨行吃掉「} from」前的换行，令 ^ 锚点在后续
   * 替换里失配，import 会静默留在代码里（测试看似通过、实际跑的是未替换源码）。
   */
  const swap = (source, pattern, replacement) => {
    const before = source;
    const after = before.replace(pattern, replacement);
    assert.notEqual(after, before, `harness 替换未生效：${pattern}`);
    return after;
  };
  code = swap(
    code,
    /^import[ \t]+[^'\n]*?from[ \t]+'(?:\.\.\/)+services\/api'[ \t]*;?/gm,
    'const api = H.api;'
  );
  // vue 的组合式 API 变成本地 no-op 集合（组件只用到 ref/computed/watch 等）。
  code = swap(
    code,
    /^import[ \t]+\{([^}]*)\}[ \t]+from[ \t]+'vue'[ \t]*;?/gm,
    'const {$1} = __vue__;'
  );
  // storyboardWorkspace 的具名导入放在最后替换：它的匹配跨多行，
  // 若前面还有 ^ 锚定的替换参与竞争，可能因为已经消费掉的换行而整体失配。
  code = swap(
    code,
    /^import[ \t]+\{([\s\S]*?)\}[ \t]+from[ \t]+'@?[^'\n]*stages\/storyboardWorkspace(?:\.js)?'[ \t]*;?/gm,
    'const {$1} = H.workspace;'
  );
  const leftover = code.match(/^\s*import\s.*$/m);
  assert.equal(leftover, null, `harness 未能替换掉全部 import（${leftover && leftover[0]}）`);

  const refs = [];
  const ref = (value) => {
    const box = { value };
    refs.push(box);
    return box;
  };
  const computed = (fn) => ({
    get value() {
      return fn();
    },
  });
  const noop = () => () => {};

  // 组件自己的响应式工具集合：以参数注入，避免被测代码里的同名标识与测试局部变量串味。
  const __vue = {
    ref,
    computed,
    watch: noop,
    onMounted: noop,
    onBeforeUnmount: noop,
    getCurrentInstance: () => null,
  };

  // 编译器宏在运行时是 no-op（组件逻辑只读 props / emit，不依赖它们）。
  // 注意：宏替身必须引用工厂**内部**的 H，而不是外层 __harness 变量——
  // new Function 的函数体看不到测试作用域，直接引用会抛 ReferenceError。
  const defineProps = (spec) => {
    // 与 Vue 一致：以声明为准补齐默认值（否则 0 / '' / null 全变成 undefined，
    // projectId 缺失会让上传在第一道守卫处直接返回，断言只能看到「什么都没发生」）。
    const defaults = {};
    for (const [key, decl] of Object.entries(spec || {})) {
      const value = decl && typeof decl === 'object' ? decl.default : undefined;
      defaults[key] = typeof value === 'function' ? value() : value;
    }
    // 用 thunk 延迟读取：this 即工厂的全局对象，闭包里的 H 在调用时已就绪。
    return { ...defaults, ...(harnessProps() || {}) };
  };
  // 组件里是 `const emit = defineEmits([...])`，返回的必须是**可调用函数**；
  // 返回字符串占位会让 emit 不可调用（TypeError: emit is not a function）。
  const defineEmits = () => (...args) => harnessEmit(...args);
  const defineExpose = () => {};

  // 传给工厂的前两个位置参数名刻意避开被测代码里的标识（H / __vue / ref ...），
  // 否则 function 体（非严格模式）内的同名局部变量会把注入参数遮蔽，抛 ReferenceError。
  const factory = new Function(
    '__harness',
    '__vue__',
    'defineProps',
    'defineEmits',
    'defineExpose',
    'harnessProps',
    'harnessEmit',
    // 返回列表刻意包含 guideStates / guideActionAttrs：上一轮的 harness 只执行了上传
    // 路径，模板真正会求值的引导按钮判定没被跑过，于是「漏 import
    // resolveGuideActionState」这种 ReferenceError 在 111 条全绿测试里隐形。
    `const H = __harness;\n${code}\nreturn { uploadSfxFile, onSfxFileChange, confirmSfxUpload, cancelSfxUpload, goSfxUpload, loadSfxResolution, sfxPendingFile, sfxUploadChecked, sfxUploadFocusTag, sfxUploadCustomTag, previewLineVoice, effectiveLineVoice, preview, canPreviewShot, shotLines, linePlan, draft, sfxUploadNotice, notice, setSfxUploadNotice, guideStates, guideActionAttrs, resolveGuideAction };`
  );

  /** 每轮都注入全新 ref 集合与桩，避免用例之间共享状态。 */
  let currentHarness = { props: {}, emit: () => {} };
  const harnessProps = () => currentHarness.props;
  const harnessEmit = (...args) => currentHarness.emit(...args);
  const run = (harness) => {
    currentHarness = harness;
    return factory(harness, __vue, defineProps, defineEmits, defineExpose, harnessProps, harnessEmit);
  };

  return { run, refs };
}

test('T18 ShotVoicePanel：上传回执在 loadShot + emit(refresh) 之后仍然可见（独立 ref 不被重置）', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');

  const calls = [];
  const emitted = [];
  let shotLoads = 0;
  const harness = {
    props: { shotId: 'shot_a', projectId: 'proj_1', shot: { id: 'shot_a' }, dialogue: '', version: 0 },
    emit: (name) => {
      calls.push(`emit:${name}`);
      emitted.push(name);
    },
    workspace,
    api: {
      isJobActive: () => false,
      shotVoices: async () => {
        shotLoads += 1;
        calls.push(`loadShot#${shotLoads}`);
        return { shot_id: 'shot_a', project_id: 'proj_1', sfx_tags: ['rain'] };
      },
      // 必须同时在顶层与 items 上给出一致的未命中，normalizeSfxResolution 才会
      // 把它计入 problemCount（否则解析"成功"但计数为 0，回执会说「全部命中」）。
      getShotSfxResolution: async () => {
        calls.push('sfxResolution');
        return {
          shot_id: 'shot_a',
          tags: ['rain'],
          items: [{ tag: 'rain', status: 'missing', message: '音效库里没有这个标签' }],
          resolved_count: 0,
          missing_count: 1,
          unresolved_count: 1,
        };
      },
      uploadSfxAsset: async () => {
        calls.push('upload');
        return { filename: 'rain.wav', tags: ['rain'] };
      },
      listSfxAssets: async () => [],
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
      shotVoiceTiming: async () => ({}),
      shotVoiceVersions: async () => [],
      listCharacters: async () => [],
    },
  };
  const panel = run(harness);

  await panel.uploadSfxFile({ name: 'rain.wav' });

  // 顺序断言：先刷新，后写回执——刷新过程不得吞掉回执。
  assert.deepEqual(calls, ['upload', 'sfxResolution', 'loadShot#1', 'emit:refresh'], '上传顺序必须为 upload → 重新解析 → loadShot → emit(refresh)');
  assert.ok(emitted.includes('refresh'), '上传成功必须通知父级刷新');

  assert.match(panel.sfxUploadNotice.value, /已上传音效「rain\.wav」/, '回执必须真实可见');
  assert.match(panel.sfxUploadNotice.value, /仍有 1 个音效标签未命中/, '回执必须引用本次重新解析后的真实计数');

  // 模拟父级刷新触发的各个 notice 重置点（loadShot / refreshAll / 生成 / 试听等）。
  panel.notice.value = '';
  panel.setSfxUploadNotice(panel.sfxUploadNotice.value);
  assert.match(
    panel.sfxUploadNotice.value,
    /已上传音效「rain\.wav」/,
    '任何刷新路径都不得清空上传回执（这正是旧实现静默丢弃回执的地方）'
  );

  // 面板源码必须把回执渲染进模板，否则 ref 有意义但用户仍看不到。
  const panelSource = readFileSync(fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url)), 'utf8');
  assert.match(panelSource, /v-if="sfxUploadNotice"/, '模板必须渲染 sfxUploadNotice，否则回执仍然不可见');
});

test('T18 ShotVoicePanel：解析失败时回执如实报告刷新失败，且不引用旧计数', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const panel = run({
    props: { shotId: 'shot_a', projectId: 'proj_1', shot: {}, dialogue: '' },
    emit: () => {},
    workspace,
    api: {
      isJobActive: () => false,
      shotVoices: async () => ({ shot_id: 'shot_a', project_id: 'proj_1', sfx_tags: [] }),
      getShotSfxResolution: async () => {
        throw new Error('network down');
      },
      uploadSfxAsset: async () => ({ filename: 'wind.wav', tags: [] }),
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
      shotVoiceTiming: async () => ({}),
    },
  });

  await panel.uploadSfxFile({ name: 'wind.wav' });
  assert.match(panel.sfxUploadNotice.value, /刷新失败/, '解析失败必须如实说明');
  assert.doesNotMatch(panel.sfxUploadNotice.value, /全部命中|仍有/, '失败时不得给出任何命中结论');
});

test('T18 ShotVoicePanel：没有镜头可解析时不谎报「刷新失败」（三态 no-shot）', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const panel = run({
    props: { shotId: '', projectId: 'proj_1', shot: null, dialogue: '' },
    emit: () => {},
    workspace,
    api: {
      isJobActive: () => false,
      uploadSfxAsset: async () => ({ filename: 'fire.wav', tags: [] }),
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
    },
  });

  await panel.uploadSfxFile({ name: 'fire.wav' });
  assert.match(panel.sfxUploadNotice.value, /没有可解析的镜头/, '无镜头必须如实说明');
  assert.doesNotMatch(panel.sfxUploadNotice.value, /刷新失败/, '无镜头不是失败，不得谎报');
});

test('T18 ShotVoicePanel：重新选文件时才清空旧回执，切镜 watch 也有清空点', () => {
  const panelSource = readFileSync(fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url)), 'utf8');
  const changeBody = panelSource.slice(
    panelSource.indexOf('function onSfxFileChange('),
    panelSource.indexOf('// ------------------------------------------------ 生成前冻结的显式降级说明')
  );
  assert.ok(changeBody.length > 0, '找不到 onSfxFileChange()');
  assert.match(changeBody, /setSfxUploadNotice\(''\)/, '重新选文件必须清空旧回执');

  const watchStart = panelSource.indexOf('watch(\n  () => props.shotId,');
  assert.ok(watchStart > 0, '找不到 props.shotId 的 watch');
  const watchBody = panelSource.slice(watchStart, watchStart + 2600);
  assert.match(watchBody, /setSfxUploadNotice\(''\)/, '切镜头必须清空回执，避免挂在新镜头上误导用户');
  // 回执不得再走 notice：否则任何 loadShot / 生成 / 试听都会把它清空。
  const uploadBody = panelSource.slice(
    panelSource.indexOf('async function uploadSfxFile('),
    panelSource.indexOf('function onSfxFileChange(')
  );
  assert.doesNotMatch(uploadBody, /notice\.value\s*=\s*buildSfxUploadNotice/, '回执必须写独立 ref，不得复用 notice');
});

// =====================================================================
// T18 返工（第 3 轮）：运行时引导分支真实执行 + 逐行下标口径 + 诚实措辞
// ---------------------------------------------------------------------
// 上一轮阻断根因：ShotVoicePanel.vue 调用了 resolveGuideActionState()，但顶部
// import 漏掉了它。模板在「说话人无角色档案」/「音效未命中」这两个 T18 最核心
// 的引导场景下求值 guideStates 时抛 ReferenceError，面板直接渲染崩溃；而当时
// 的契约测试全是源码正则匹配 + 未执行 guideStates 的 harness，所以全绿。
// 下面的用例**真实执行** harness 里的 guideStates / guideActionAttrs 求值分支。
// =====================================================================
test('T18 组件 harness：缺角色说话人 + missing 音效时两个引导按钮真实求值不崩（补齐 import）', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const panel = run({
    props: {
      shotId: 'shot_a',
      projectId: 'proj_1',
      shot: {
        id: 'shot_a',
        episode_id: 'ep_1',
        dialogue: '',
        lines: [
          { type: 'dialogue', character: '未建档的甲', text: '你在说什么？' },
          { type: 'narration', character: '', text: '夜色渐深。' },
        ],
        sfx_tags: ['rain'],
      },
      dialogue: '',
    },
    emit: () => {},
    workspace,
    api: {
      isJobActive: () => false,
      shotVoices: async () => ({
        shot_id: 'shot_a',
        project_id: 'proj_1',
        sfx_tags: ['rain'],
        lines: [{ type: 'dialogue', character: '未建档的甲', text: '你在说什么？' }],
      }),
      getShotSfxResolution: async () => ({
        shot_id: 'shot_a',
        tags: ['rain'],
        items: [{ tag: 'rain', status: 'missing', message: '音效库里没有这个标签' }],
        resolved_count: 0,
        missing_count: 1,
        unresolved_count: 1,
      }),
      listSfxAssets: async () => [],
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
      shotVoiceTiming: async () => ({}),
      shotVoiceVersions: async () => [],
      listCharacters: async () => [],
    },
  });

  // 关键断言：这两个 computed 在上轮会抛 ReferenceError: resolveGuideActionState is not defined。
  const states = panel.guideStates.value;
  for (const kind of ['go-characters', 'go-sfx-upload']) {
    const state = states[kind];
    assert.ok(state && typeof state === 'object', `${kind} 必须返回状态对象`);
    assert.equal(typeof state.enabled, 'boolean', `${kind}.enabled 必须是布尔（决定 :disabled）`);
    assert.equal(typeof state.mode, 'string', `${kind}.mode 必须是字符串`);
    assert.ok(state.reason && state.reason.length > 0, `${kind}.reason 必须有可读中文提示`);
    assert.equal(typeof state.listenerAttached, 'boolean', `${kind}.listenerAttached 必须显式给出`);
    // 模板真正用的属性绑定也必须可执行，且与状态同源。
    const attrs = panel.guideActionAttrs(kind);
    assert.equal(attrs['data-action'], kind);
    assert.equal(attrs['data-action-enabled'], state.enabled ? 'true' : 'false');
    assert.equal(attrs.title, state.reason);
    assert.equal(attrs['aria-disabled'], state.enabled ? 'false' : 'true');
  }
  // 有项目 + 父级未接线：角色走就地说明（hint），音效走面板内真实上传（upload）。
  assert.equal(states['go-characters'].enabled, true);
  assert.equal(states['go-characters'].mode, 'hint');
  assert.equal(states['go-sfx-upload'].enabled, true);
  assert.equal(states['go-sfx-upload'].mode, 'upload');
});

test('T18 组件 harness：没有项目时两个引导按钮都被真实禁用（无死按钮）', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const panel = run({
    props: { shotId: 'shot_a', projectId: '', shot: { id: 'shot_a', dialogue: '你好' }, dialogue: '你好' },
    emit: () => {},
    workspace,
    api: {
      isJobActive: () => false,
      shotVoices: async () => ({ shot_id: 'shot_a', sfx_tags: [] }),
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
      shotVoiceTiming: async () => ({}),
      shotVoiceVersions: async () => [],
      listCharacters: async () => [],
    },
  });
  const states = panel.guideStates.value;
  for (const kind of ['go-characters', 'go-sfx-upload']) {
    assert.equal(states[kind].enabled, false, `${kind} 缺项目时必须禁用`);
    assert.match(states[kind].reason, /请先选择项目/, `${kind} 必须说明阻塞原因`);
    assert.equal(panel.guideActionAttrs(kind)['aria-disabled'], 'true');
  }
});

test('T18 纯函数：normalizeLinePlan 的 0 基 index 与 normalizeAudioLines 的 line.index 逐一相等', async () => {
  const { normalizeAudioLines, normalizeLinePlan } = await import('./storyboardWorkspace.js');
  const shot = {
    dialogue: '',
    lines: [
      { type: 'dialogue', character: '林清', text: '第一句' },
      { type: 'narration', character: '', text: '第二段旁白' },
      { type: 'narration', character: '林清', text: '第三段内心独白' },
    ],
  };
  const lines = normalizeAudioLines(shot);
  assert.equal(lines.length, 3);

  // 后端 build_line_plan 的 source_index 是 1 基，且列表顺序与 audio_lines 一致。
  const plan = normalizeLinePlan({
    line_plan: [
      { source_index: 1, type: 'dialogue', character: '林清', text: '第一句', voice: 'zh-CN-XiaoxiaoNeural', voice_source: 'character', duration: 1.4, measured: true },
      { source_index: 2, type: 'narration', character: null, text: '第二段旁白', voice: 'zh-CN-YunxiNeural', voice_source: 'narrator', duration: 2.0, measured: true },
      { source_index: 3, type: 'narration', character: '林清', text: '第三段内心独白', voice: 'zh-CN-XiaoxiaoNeural', voice_source: 'character', duration: 1.9, measured: true },
    ],
  });

  // 面板用 linePlanBySource.get(line.index) 取该行的音色/时长：下标序列必须逐一相等。
  assert.deepEqual(
    plan.map((row) => row.index),
    lines.map((line) => line.index),
    'normalizeLinePlan.index 必须与 normalizeAudioLines.line.index 同口径（0 基）'
  );
  // sourceIndex 原样保留 1 基，供需要展示「第 N 行」的场景使用。
  assert.deepEqual(plan.map((row) => row.sourceIndex), [1, 2, 3]);

  // 缺省 source_index 时按列表序号推导（仍是 1 基 → 0 基）。
  const fallbackPlan = normalizeLinePlan({ line_plan: [{ text: 'a' }, { text: 'b' }] });
  assert.deepEqual(fallbackPlan.map((row) => [row.sourceIndex, row.index]), [[1, 0], [2, 1]]);

  // 逐行音色不再错位：第 1 行拿到的是第 1 行的音色。
  const byIndex = new Map(plan.map((row) => [row.index, row]));
  assert.equal(byIndex.get(lines[0].index).voice, 'zh-CN-XiaoxiaoNeural');
  assert.equal(byIndex.get(lines[1].index).voice, 'zh-CN-YunxiNeural');
});

test('T18 纯函数：normalizeLinePlan 的脏 source_index 不撞键、缺省时按原始位置推导', async () => {
  const { normalizeAudioLines, normalizeLinePlan } = await import('./storyboardWorkspace.js');

  // source_index（1 基）取 0 是非法值。早先 Number.isInteger(0) 为真 →
  // index 被 clamp 成 0，与真正的第 1 行撞同一个 Map 键，
  // 导致逐行音色/时长被静默覆盖。现在 0 / 负数一律视同缺失，退回原始位置。
  const dirty = normalizeLinePlan({
    line_plan: [
      { source_index: 0, voice: 'v-first' },
      { source_index: 1, voice: 'v-second' },
    ],
  });
  // 合法行保持自己的 source_index（v-second 仍是第 1 行），非法行顺延到未占用位置。
  // 关键不变量是「index 互不相同」——早先两者都落到 0，音色会被静默覆盖。
  assert.deepEqual(dirty.map((row) => row.index), [1, 0], '合法行不得被非法行挤走');
  const dirtyByIndex = new Map(dirty.map((row) => [row.index, row]));
  assert.equal(dirtyByIndex.size, 2, '两项必须落在不同键上');
  assert.equal(dirtyByIndex.get(0).voice, 'v-second', 'source_index=1 的行必须仍命中第 0 键');
  assert.equal(dirtyByIndex.get(1).voice, 'v-first');

  // 负数 / 小数同样不是合法的 1 基正整数 → 顺延到空位，且互不撞键。
  const weird = normalizeLinePlan({ line_plan: [{ source_index: -3 }, { source_index: 1.5 }] });
  assert.deepEqual(weird.map((row) => row.index), [0, 1]);
  assert.equal(new Set(weird.map((row) => row.index)).size, 2);

  // 显式值不得被改动，也不得与之撞键。
  const explicit = normalizeLinePlan({ line_plan: [{ source_index: 5 }, { source_index: 7 }] });
  assert.deepEqual(explicit.map((row) => row.index), [4, 6]);
  assert.deepEqual(explicit.map((row) => row.sourceIndex), [5, 7]);

  // 缺省 source_index 必须用「原始数组位置」推导：normalizeAudioLines 的 line.index
  // 取自未过滤的原始位置，若这里用 .filter() 之后的序号就会在脏行之后整体错位一行。
  const shotWithDirtyRow = {
    dialogue: '',
    lines: ['not-an-object', { type: 'dialogue', character: '林清', text: '唯一一句' }],
    line_plan: [{ voice: 'v-zero' }, { voice: 'v-one' }],
  };
  const lines = normalizeAudioLines(shotWithDirtyRow);
  assert.equal(lines.length, 1);
  assert.equal(lines[0].index, 1, '脏行本身不应被丢弃序号，真实行 index 为 1');
  const plan = normalizeLinePlan(shotWithDirtyRow);
  assert.deepEqual(plan.map((row) => [row.sourceIndex, row.index]), [[1, 0], [2, 1]]);
  assert.equal(
    new Map(plan.map((row) => [row.index, row])).get(lines[0].index).voice,
    'v-one',
    '缺省 source_index 时要命中真实行位置上的计划，而不是过滤后的错位行'
  );
});

test('T18 组件源码：linePlanBySource 用 0 基 row.index 建键（与模板 line.index 对齐）', () => {
  const panelSource = readFileSync(fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url)), 'utf8');
  const start = panelSource.indexOf('const linePlanBySource = computed(');
  assert.ok(start > 0, '找不到 linePlanBySource');
  const body = panelSource.slice(start, start + 400);
  assert.match(body, /map\.set\(row\.index, row\)/, 'linePlanBySource 必须以 0 基 row.index 为键');
  assert.doesNotMatch(body, /map\.set\(row\.sourceIndex/, '不得再用 1 基 sourceIndex 建键（会逐行错位）');
  assert.match(panelSource, /linePlanBySource\.get\(line\.index\)/, '模板必须以 line.index 取值');
});

test('T18 组件源码：降级说明不谎称已冻结进任务快照（后端 VoiceGenerateRequest 不接收 notes）', () => {
  const panelSource = readFileSync(fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url)), 'utf8');
  const payloadBody = panelSource.slice(
    panelSource.indexOf('function payload()'),
    panelSource.indexOf('async function preview()')
  );
  assert.ok(payloadBody.length > 0, '找不到 payload()');
  assert.doesNotMatch(payloadBody, /body\.notes\s*=/, 'payload 不得再发送后端未声明的 notes 字段');

  const generateBody = panelSource.slice(
    panelSource.indexOf('async function generate('),
    panelSource.indexOf('async function generateEpisode(')
  );
  assert.ok(generateBody.length > 0, '找不到 generate()');
  // 只检查**用户可见文案**（notice.value 赋值），不检查解释性注释——
  // 注释里出现「绝不宣称已冻结」这类反例说明是正当的。
  // stripComments：只保留代码行，避免把「绝不宣称已冻结」这类反例注释判成违规文案。
  const stripComments = (body) => body
    .split('\n')
    .filter((line) => !/^\s*(\/\/|\*|\/\*)/.test(line))
    .join('\n');
  const noticeAssignments = stripComments(generateBody)
    .split('\n')
    .filter((line) => /notice\.value\s*(\+=|=)/.test(line))
    .join('\n');
  assert.ok(noticeAssignments.length > 0, '找不到 generate() 里的 notice 赋值');
  assert.doesNotMatch(noticeAssignments, /已冻结/, '生成回执不得宣称「已冻结」');
  assert.match(noticeAssignments, /未写入任务快照/, '生成回执必须如实说明降级说明未写入任务快照');
  assert.match(noticeAssignments, /仅面板提示/, '生成回执必须说明降级说明仅面板提示');

  // payload 里也不得再有任何用户可见文案（请求体本身不含 notes）。
  assert.doesNotMatch(payloadBody, /\bnotes\b\s*:/, 'payload 不得包含 notes 键');

  // 全文件范围内不得再出现「已冻结 N 条显式降级说明」这类虚假承诺。
  assert.doesNotMatch(panelSource, /已冻结 \$\{[^}]*\} 条显式降级说明/);
});

// =====================================================================
// T18 L2 验收修复：单文件不绑全镜标签 + 纯旁白入口统一 + 行内默认音色试听
// =====================================================================
test('T18 buildSfxUploadTagChoices：默认只勾选未命中标签，已命中标签绝不自动绑定', async () => {
  const { buildSfxUploadTagChoices } = await import('./storyboardWorkspace.js');
  const items = [
    { tag: 'rain', status: 'resolved', resolved: true, label: '命中' },
    { tag: 'thunder', status: 'missing', resolved: false, label: '音效库缺失' },
    { tag: 'door', status: 'file_missing', resolved: false, label: '文件丢失' },
  ];
  const general = buildSfxUploadTagChoices({ items, tags: ['rain', 'thunder', 'door'] });
  assert.deepEqual(general.defaultSelected, ['thunder', 'door'], '已命中的 rain 不得被默认勾选');

  const focused = buildSfxUploadTagChoices({ items, tags: ['rain', 'thunder', 'door'], focusTag: 'thunder' });
  assert.deepEqual(focused.defaultSelected, ['thunder'], '点具体缺失标签上传时只预选该标签');
});

test('T18 validateSfxUploadTags：合法标签去重归一，非法标签给中文错误不静默丢弃', async () => {
  const { validateSfxUploadTags, isValidSfxTag } = await import('./storyboardWorkspace.js');
  assert.equal(isValidSfxTag('rain'), true);
  assert.equal(isValidSfxTag('footstep_2'), true);
  assert.equal(isValidSfxTag('雨声'), false);
  assert.equal(isValidSfxTag('2rain'), false);
  assert.deepEqual(validateSfxUploadTags([' Rain ', 'rain', 'door']), {
    ok: true,
    tags: ['rain', 'door'],
    error: '',
  });
  const bad = validateSfxUploadTags(['rain', '雨声']);
  assert.equal(bad.ok, false);
  assert.deepEqual(bad.tags, []);
  assert.match(bad.error, /雨声/);
});

test('T18 试听回落纯函数：行内未指定音色用 line_plan 音色，纯旁白镜头可整段试听', async () => {
  const { resolveLinePreviewVoice, resolveShotPreviewText, canPreviewShotVoice } = await import('./storyboardWorkspace.js');
  assert.equal(resolveLinePreviewVoice({ voice: '' }, { voice: 'zh-CN-YunxiNeural' }), 'zh-CN-YunxiNeural');
  assert.equal(resolveLinePreviewVoice({ voice: 'zh-CN-XiaoxiaoNeural' }, { voice: 'zh-CN-YunxiNeural' }), 'zh-CN-XiaoxiaoNeural');
  assert.equal(resolveLinePreviewVoice({ voice: '' }, null), '');

  const narrationShot = {
    dialogue: '',
    lines: [
      { type: 'narration', character: '', text: '夜色渐深。' },
      { type: 'narration', character: '林清', text: '我不能再等了。' },
    ],
  };
  assert.equal(resolveShotPreviewText(narrationShot, ''), '夜色渐深。；我不能再等了。');
  assert.equal(canPreviewShotVoice(narrationShot, ''), true);
  assert.equal(resolveShotPreviewText(narrationShot, ' 手写试听 '), '手写试听');
  assert.equal(canPreviewShotVoice({ dialogue: '', lines: [] }, ''), false);
});

test('T18 ShotVoicePanel：选中音效文件先确认标签，只上传用户勾选的代表标签', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const uploads = [];
  const panel = run({
    props: {
      shotId: 'shot_a',
      projectId: 'proj_1',
      shot: { id: 'shot_a', dialogue: '', lines: [], sfx_tags: ['rain', 'thunder', 'door'] },
      dialogue: '',
    },
    emit: () => {},
    workspace,
    api: {
      isJobActive: () => false,
      shotVoices: async () => ({
        shot_id: 'shot_a',
        project_id: 'proj_1',
        sfx_tags: ['rain', 'thunder', 'door'],
        lines: [],
      }),
      getShotSfxResolution: async () => ({
        shot_id: 'shot_a',
        tags: ['rain', 'thunder', 'door'],
        items: [
          { tag: 'rain', status: 'resolved', asset_id: 'asset_rain' },
          { tag: 'thunder', status: 'missing', message: '音效库里没有这个标签' },
          { tag: 'door', status: 'missing', message: '音效库里没有这个标签' },
        ],
        resolved_count: 1,
        missing_count: 2,
        unresolved_count: 2,
      }),
      uploadSfxAsset: async (pid, file, tags) => {
        uploads.push({ pid, name: file.name, tags: [...tags] });
        return { filename: file.name, tags };
      },
      listSfxAssets: async () => [],
      listVoices: async () => ({}),
      getVoiceConfig: async () => ({}),
      shotVoiceTiming: async () => ({}),
      shotVoiceVersions: async () => [],
      listCharacters: async () => [],
    },
  });
  await panel.loadSfxResolution();

  // 用户从「thunder」的「上传音效」入口选了一个文件。
  panel.goSfxUpload('thunder');
  panel.onSfxFileChange({ target: { files: [{ name: 'thunder.wav' }], value: 'x' } });
  assert.equal(uploads.length, 0, '选完文件不得未经确认直接上传');
  assert.equal(panel.sfxPendingFile.value?.name, 'thunder.wav');
  assert.deepEqual(panel.sfxUploadChecked.value, ['thunder'], '只预选当前缺失标签，不带上已命中的 rain 或其它缺失标签');

  panel.confirmSfxUpload();
  await new Promise((resolve) => setTimeout(resolve, 0));
  assert.deepEqual(uploads, [{ pid: 'proj_1', name: 'thunder.wav', tags: ['thunder'] }]);
  assert.equal(panel.sfxPendingFile.value, null, '上传完成后清空待确认草稿');
});

test('T18 ShotVoicePanel：行内试听回落到 line_plan 音色，纯旁白镜头整段试听可用', async () => {
  const { run } = loadShotVoicePanelHarness();
  const workspace = await import('./storyboardWorkspace.js');
  const previews = [];
  const originalAudio = globalThis.Audio;
  globalThis.Audio = class {
    constructor(url) { this.url = url; }
    play() { return Promise.resolve(); }
    pause() {}
  };
  try {
    const panel = run({
      props: {
        shotId: 'shot_narr',
        projectId: 'proj_1',
        shot: {
          id: 'shot_narr',
          dialogue: '',
          lines: [{ type: 'narration', character: '', text: '夜色渐深。' }],
          sfx_tags: [],
        },
        dialogue: '',
      },
      emit: () => {},
      workspace,
      api: {
        isJobActive: () => false,
        shotVoices: async () => ({
          shot_id: 'shot_narr',
          project_id: 'proj_1',
          dialogue: '',
          default_text: '',
          lines: [{ type: 'narration', character: '', text: '夜色渐深。' }],
          sfx_tags: [],
          line_plan: [
            { source_index: 1, type: 'narration', character: null, text: '夜色渐深。', voice: 'zh-CN-YunxiNeural', voice_source: 'narrator' },
          ],
        }),
        previewVoice: async (shotId, body) => {
          previews.push({ shotId, ...body });
          return { url: 'blob:mock-preview', voice: body.voice };
        },
        uploadSfxAsset: async () => ({ filename: 'unused.wav', tags: [] }),
        getShotSfxResolution: async () => ({ shot_id: 'shot_narr', tags: [], items: [] }),
        listSfxAssets: async () => [],
        listCharacters: async () => [],
      },
    });
    // 通过一次上传路径触发 loadShot(true) 拉取 line_plan（harness 中 watch/onMounted 为 no-op）。
    await panel.uploadSfxFile({ name: 'unused.wav' }, []);
    previews.length = 0;

    assert.equal(panel.canPreviewShot.value, true, '纯旁白镜头必须可整段试听');
    assert.equal(panel.effectiveLineVoice(panel.shotLines.value[0]), 'zh-CN-YunxiNeural');

    await panel.previewLineVoice(panel.shotLines.value[0]);
    assert.equal(previews[0]?.voice, 'zh-CN-YunxiNeural', '行内未指定音色时必须用 line_plan 的实际音色试听');

    await panel.preview();
    assert.equal(previews[1]?.text, '夜色渐深。', '纯旁白镜头整段试听必须回退传逐行拼接文本，而不是空文本');
  } finally {
    if (originalAudio === undefined) delete globalThis.Audio;
    else globalThis.Audio = originalAudio;
  }
});

test('T18 组件模板：纯旁白镜头不再误报「没有台词」，底部试听/重新生成与顶部同口径', () => {
  const panelSource = readFileSync(fileURLToPath(new URL('../ShotVoicePanel.vue', import.meta.url)), 'utf8');
  const template = panelSource.slice(panelSource.indexOf('<template>'), panelSource.lastIndexOf('</template>'));
  assert.doesNotMatch(template, /v-if="!hasDialogue" class="voice-warn"/, '可合成旁白镜头不得再弹「还没有台词」警告');
  assert.doesNotMatch(template, /:disabled="busy \|\| !hasDialogue \|\| !!activeJob \|\| !versions\.length"/, '底部重新生成不得再用 !hasDialogue 卡死纯旁白镜头');
  assert.match(template, /:disabled="busy \|\| !canGenerateLines \|\| !!activeJob \|\| !versions\.length"/);
  assert.match(template, /:disabled="previewing \|\| busy \|\| !canPreviewShot"/);
  assert.match(template, /data-role="sfx-upload-confirm"/, '模板必须渲染上传前标签确认卡片');
});
