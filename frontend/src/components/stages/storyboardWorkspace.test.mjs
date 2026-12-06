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
  buildShotVoiceLinkMap,
  isShotDraftDirty,
  normalizeShotVoiceLink,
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
