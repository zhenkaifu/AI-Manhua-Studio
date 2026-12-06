/**
 * T6 前端视图模型契约测试（纯函数，无 DOM / 无网络 / 无 I/O）。
 *
 * 运行方式：
 *     cd frontend && node --test "src/components/stages/*.test.mjs"
 *
 * 为什么需要它：
 *     ``EpisodeVoicePanel`` / ``EpisodeDeliveryPanel`` / ``VideoProductionPanel``
 *     都是模板驱动渲染，读错字段名**不会抛错**，只会静默渲染成「—」、空字符串，
 *     或者让某个按钮永远处于错误的禁用/可用状态（死按钮）。后端契约测试只能
 *     证明「后端下发了什么」，证明不了「前端读对了什么」。
 *
 *     本文件把 ``voiceMix.js`` 里那层「翻译」钉成契约，用的都是后端真实响应
 *     结构的样本（键名逐字照抄 test_voice_ui_contract.py / test_t5_frontend_contract.py
 *     里断言过的字段），确保：
 *       1. 缺音计数在三种不同来源下都能归一化（否则禁用理由永远不生效）；
 *       2. ``ready`` 判定不会被 ``notice`` / ``has_dialogue`` 之类的旁证污染；
 *       3. 未知枚举与缺失字段一律「如实显示」，绝不伪造 0 或假成功。
 */

import assert from 'node:assert/strict';
import test from 'node:test';

import {
  MISSING_STATUS,
  canGenerateForMix,
  missingCounts,
  missingStatus,
  missingSummary,
  mixEntryAvailable,
  mixLacksVideo,
  mixLacksVoice,
  mixReadiness,
  seconds,
} from './voiceMix.js';

/** ``GET /episodes/{id}/voices/missing`` 的真实形状（字段名照抄后端）。 */
function missingPayload(overrides = {}) {
  return {
    episode_id: 'ep1',
    episode_title: '第一集',
    count: 1,
    unmeasured_count: 0,
    total_shot_count: 2,
    voiced_shot_count: 1,
    silent_shot_ids: ['shot-2'],
    shots: [
      {
        shot_id: 'shot-1',
        shot_index: 1,
        status: 'no_voice',
        reason: '镜头 1 还没有配音',
        hint: '点「一键补配」为它生成配音',
        action: 'generate',
        recommended_voice: 'zh-CN-YunxiNeural',
        candidate_voice_id: null,
        active_job: null,
        fill_url: '/api/v1/episodes/ep1/voices/fill-missing',
      },
    ],
    notice: '本集还有 1 个镜头缺配音（镜头 1）。现在导出会得到无声片段，请先补配或确认接受无声。',
    fill_url: '/api/v1/episodes/ep1/voices/fill-missing',
    fill_available: true,
    ...overrides,
  };
}

/** ``GET /episodes/{id}/export/preflight`` 的真实形状（键名完全不同）。 */
function preflightPayload(overrides = {}) {
  return {
    ready: false,
    missing: [],
    notes: [],
    shot_count: 2,
    video_count: 0,
    image_count: 2,
    voice_count: 1,
    total_duration: 8,
    missing_voice_count: 1,
    missing_voice_unmeasured_count: 0,
    missing_voice: [
      {
        shot_id: 'shot-1',
        shot_index: 1,
        status: 'no_voice',
        reason: '镜头 1 还没有配音',
        hint: '点「一键补配」为它生成配音',
        action: 'generate',
        recommended_voice: 'zh-CN-YunxiNeural',
      },
    ],
    voice_notice: '本集还有 1 个镜头缺配音（镜头 1）。',
    missing_voice_fill: {
      available: true,
      label: '一键补配',
      url: '/api/v1/episodes/ep1/voices/fill-missing',
      check_url: '/api/v1/episodes/ep1/voices/missing',
    },
    ...overrides,
  };
}

// ------------------------------------------------------------------ 计数归一化

test('missingCounts：主清单接口用 count / unmeasured_count', () => {
  const counts = missingCounts(missingPayload({ count: 2, unmeasured_count: 3 }));
  assert.deepEqual(counts, { count: 2, unmeasured: 3 });
});

test('missingCounts：导出前体检用 missing_voice_count / missing_voice_unmeasured_count', () => {
  const counts = missingCounts(
    preflightPayload({ missing_voice_count: 2, missing_voice_unmeasured_count: 4 })
  );
  assert.deepEqual(counts, { count: 2, unmeasured: 4 });
});

test('missingCounts：已归一化的视图模型（count / unmeasured）可直接复用', () => {
  assert.deepEqual(missingCounts({ count: 1, unmeasured: 5 }), { count: 1, unmeasured: 5 });
});

test('missingCounts：缺失字段一律 0，绝不产生 NaN 让按钮判定失真', () => {
  for (const payload of [undefined, null, {}, { count: null }, { count: 'abc' }]) {
    const counts = missingCounts(payload);
    assert.equal(counts.count, 0, `count 应为 0：${JSON.stringify(payload)}`);
    assert.equal(counts.unmeasured, 0, `unmeasured 应为 0：${JSON.stringify(payload)}`);
  }
});

test('missingCounts：负数/字符串数字按后端下发的真实值收敛', () => {
  assert.deepEqual(missingCounts({ count: -3, unmeasured: -1 }), { count: 0, unmeasured: 0 });
  assert.deepEqual(missingCounts({ count: '2', unmeasured_count: '1' }), {
    count: 2,
    unmeasured: 1,
  });
});

// ------------------------------------------------------------------ 视图模型

test('missingSummary：逐镜状态被翻成中文并可展示（不留空字符串）', () => {
  const view = missingSummary(missingPayload());
  assert.equal(view.count, 1);
  assert.equal(view.unmeasured, 0);
  assert.equal(view.total, 2);
  assert.equal(view.voiced, 1);
  assert.equal(view.silent, 1);
  assert.equal(view.needsAttention, true);
  assert.equal(view.shots.length, 1);

  const [item] = view.shots;
  assert.equal(item.statusLabel, MISSING_STATUS.no_voice.label);
  assert.equal(item.tone, 'danger');
  assert.equal(item.actionLabel, '生成配音');
  // 后端原文字段必须原样透传，不允许前端改写原因
  assert.equal(item.reason, '镜头 1 还没有配音');
  assert.equal(item.hint, '点「一键补配」为它生成配音');
});

test('missingSummary：只有「读不出时长」时仍算需要提醒（提示而非阻断）', () => {
  const view = missingSummary(
    missingPayload({ count: 0, unmeasured_count: 2, shots: [], notice: '本集有 2 个镜头读不出时长' })
  );
  assert.equal(view.count, 0);
  assert.equal(view.unmeasured, 2);
  assert.equal(view.needsAttention, true);
});

test('missingSummary：真正配音完整时安静通过，不制造假警告', () => {
  const view = missingSummary(
    missingPayload({
      count: 0,
      unmeasured_count: 0,
      shots: [],
      notice: null,
      fill_available: false,
      voiced_shot_count: 2,
      silent_shot_ids: [],
    })
  );
  assert.equal(view.count + view.unmeasured, 0);
  assert.equal(view.needsAttention, false);
  assert.equal(view.notice, '');
  assert.equal(view.fillAvailable, false);
});

test('missingSummary：从未查到结果（null）不得被当成「没有缺音」', () => {
  const view = missingSummary(null);
  assert.equal(view.count, 0);
  assert.equal(view.unmeasured, 0);
  assert.equal(view.needsAttention, false);
  // 关键：空清单 + notice 为空，组件必须自己渲染「还没取到结果」的文案，
  // 而不是把 null 当成「本集配音完整」的结论。
  assert.deepEqual(view.shots, []);
});

test('missingStatus：后端新增未知枚举时也要显示原文，不能渲染成空白', () => {
  const unknown = missingStatus('brand_new_status');
  assert.equal(unknown.label, 'brand_new_status');
  assert.ok(unknown.tone);
  assert.equal(missingStatus(undefined).label, '未知状态');
});

// ------------------------------------------------------------------ 合音体检

test('mixReadiness：ready=true 且无原因 → 可播放并带出双时长', () => {
  const state = mixReadiness(
    {
      ready: true,
      preview_url: '/api/v1/shots/shot-1/mix-preview',
      reasons: [],
      notice: null,
      has_dialogue: true,
      video_duration: 4,
      voice_duration: 3.5,
      voice_version: 2,
      voice_fell_back: false,
      fill_url: '/api/v1/episodes/ep1/voices/fill-missing',
      cpu_only: true,
      notice_about_gpu: '纯 CPU 混流，不占用显存',
    },
    1
  );
  assert.equal(state.ready, true);
  assert.deepEqual(state.reasons, []);
  assert.equal(state.videoDuration, 4);
  assert.equal(state.voiceDuration, 3.5);
  assert.equal(state.fellBack, false);
  assert.equal(state.shotIndex, 1);
  assert.equal(state.gpuNotice, '纯 CPU 混流，不占用显存');
  // cpu_only 说明不是「不能播」的理由
  assert.equal(state.hasDialogue, true);
});

test('mixReadiness：ready=false 时必须给出可展示原因，而不是空列表', () => {
  const state = mixReadiness(
    {
      ready: false,
      preview_url: null,
      reasons: ['镜头 1 还没有定稿视频', '镜头 1 还没有定稿配音'],
      notice: '镜头 1 还没有定稿视频',
      has_dialogue: true,
      fill_url: '/api/v1/episodes/ep1/voices/fill-missing',
      cpu_only: true,
    },
    1
  );
  assert.equal(state.ready, false);
  assert.equal(state.reasons.length, 2);
  assert.ok(state.reasons.every((reason) => reason.includes('镜头 1')));
  // 不可播放时绝不泄漏一个可点地址，否则作者会以为能播
  assert.equal(state.url, '');
  // 补配入口要透传出来，前端才能把「去补配」做成真按钮
  assert.ok(state.fillUrl.endsWith('/voices/fill-missing'));
});

test('mixReadiness：后端说 ready 但给了原因时，宁可判为不可播（不假装成功）', () => {
  const state = mixReadiness({ ready: true, reasons: ['FFmpeg 不可用'], preview_url: '/x' }, 1);
  assert.equal(state.ready, false);
  assert.equal(state.url, '');
  assert.deepEqual(state.reasons, ['FFmpeg 不可用']);
});

test('mixReadiness：完全没有体检结果时如实说「读不到」，不猜可用', () => {
  const state = mixReadiness(undefined, 3);
  assert.equal(state.ready, false);
  assert.equal(state.url, '');
  assert.equal(state.shotIndex, 3);
  assert.ok(state.reasons.length >= 1);
  assert.ok(state.reasons[0].includes('刷新'));
});

// ------------------------------------------------ 合音入口的前置条件（T6 回归）

/** ``GET /episodes/{id}/videos`` 里单镜的合音相关字段（照抄后端下发形状）。 */
function mixShot(overrides = {}) {
  return {
    shot_id: 's1',
    shot_index: 1,
    voice_status: 'ready',
    selected_image: { asset_id: 'a1' },
    videos: [{ id: 'v1', asset_id: 'a1' }],
    active_job: null,
    ...overrides,
  };
}

test('mixLacksVoice：有台词却没配音才算缺音，无台词(unmeasured)不算', () => {
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'missing' })), true);
  // 无台词：不算缺配音，也不存在「补配」这种动作
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'silent' })), false);
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'ready' })), false);
  // unmeasured 的音频文件其实存在，后端照样能混音 → 不是缺配音
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'unmeasured' })), false);
});

test('mixLacksVoice：定稿配音文件丢失时以后端 reasons 为准', () => {
  const readiness = mixReadiness(
    { ready: false, reasons: ['镜头 1 有台词但还没有可用配音，请先补配'] },
    1
  );
  // voice_status 仍是 ready，但后端体检说音频不可用 → 必须认作缺音
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'ready' }), readiness), true);
  // 与配音无关的失败原因（如 FFmpeg 不可用）不得被误判成缺配音
  const ffmpeg = mixReadiness({ ready: false, reasons: ['FFmpeg 不可用'] }, 1);
  assert.equal(mixLacksVoice(mixShot({ voice_status: 'ready' }), ffmpeg), false);
});

test('mixLacksVideo：只有真的没有视频才算缺视频', () => {
  assert.equal(mixLacksVideo(mixShot({ videos: [] })), true);
  assert.equal(mixLacksVideo(mixShot({ videos: undefined })), true);
  assert.equal(mixLacksVideo(mixShot()), false);
});

test('canGenerateForMix：仅「缺视频 + 有定稿图 + 无进行中任务」才给生成入口', () => {
  assert.equal(canGenerateForMix(mixShot({ videos: [] })), true);
  // 已有视频但缺配音：绝不提供「重新生成视频」，那会把作者引去重复生视频
  assert.equal(
    canGenerateForMix(mixShot({ videos: [], voice_status: 'missing' })) &&
      mixLacksVoice(mixShot({ videos: [], voice_status: 'missing' })),
    true
  );
  assert.equal(canGenerateForMix(mixShot({ videos: [{ id: 'v1' }] })), false);
  // 没有定稿图：生成视频一定失败，不给按钮（改为提示回图像审核）
  assert.equal(canGenerateForMix(mixShot({ videos: [], selected_image: null })), false);
  // 有进行中任务：与主操作栏保持一致，不并发生成
  assert.equal(canGenerateForMix(mixShot({ videos: [], active_job: { id: 'j1' } })), false);
});

test('mixEntryAvailable：无台词镜头不提供合音入口（后端必然混不出音轨）', () => {
  assert.equal(mixEntryAvailable(mixShot({ voice_status: 'silent' })), false);
  for (const status of ['ready', 'missing', 'unmeasured', undefined]) {
    assert.equal(mixEntryAvailable(mixShot({ voice_status: status })), true);
  }
});

test('合音引导不会倒置：缺配音时不给视频入口，缺视频时才给', () => {
  const lacksVoice = mixShot({ videos: [{ id: 'v1' }], voice_status: 'missing' });
  assert.equal(mixLacksVoice(lacksVoice), true);
  assert.equal(canGenerateForMix(lacksVoice), false);

  const lacksVideo = mixShot({ videos: [], voice_status: 'ready' });
  assert.equal(mixLacksVoice(lacksVideo), false);
  assert.equal(canGenerateForMix(lacksVideo), true);
});

// ------------------------------------------------------------------ 时长展示

test('seconds：未知一律「—」，绝不显示假 0 或 NaN', () => {
  for (const value of [null, undefined, '']) {
    assert.equal(seconds(value), '—');
  }
  assert.equal(seconds(0), '0');
  assert.equal(seconds(2.456), '2.46');
  assert.equal(seconds('abc'), '—');
});
