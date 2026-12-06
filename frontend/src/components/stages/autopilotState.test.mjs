/**
 * T8 · Autopilot 与 Profiles / Preflight 视图模型纯函数契约测试（node --test）。
 *
 * 样本字段逐字对齐后端：
 *   - ``GET /api/v1/profiles``
 *   - ``GET /api/v1/preflight``
 *   - ``GET /api/v1/autopilot/runs/{run_id}``
 */

import assert from "node:assert/strict";
import test from "node:test";

import {
  AUTOPILOT_STEPS,
  buildRunBadgeText,
  canCancelRun,
  canOpenDelivery,
  canResumeRun,
  canStartNextEpisode,
  canStartWithPreflight,
  computeElapsedSeconds,
  findEpisodeLabel,
  formatArtifactBadges,
  formatDuration,
  formatShotProgress,
  formatTimestamp,
  isPreflightForProfile,
  isRunActive,
  normalizeAutopilotRun,
  normalizePreflightReport,
  normalizeProfilesPayload,
  pickInitialProfile,
  preflightStatusMeta,
  runStatusMeta,
  selectActiveOrLatestRun,
  shouldAutoOpenAutopilot,
  stepStatusMeta,
  validateNovelInput,
} from "./autopilotState.js";

function sampleProfilesPayload(overrides = {}) {
  return {
    profiles: [
      {
        name: "local_dev",
        label: "本地轻量档（SD1.5 LCM＋IPAdapter + LTX-Video，720p/30fps）",
        tier: "local",
        description: "本机 ComfyUI 实时预览档",
        image_model: "fast:sd15:anything-v5.safetensors",
        video_model_id: "ltxv",
        video_steps: 8,
        video_fps: 8,
        video_size: [512, 288],
        width: 1280,
        height: 720,
        fps: 30,
        llm_provider: "ollama",
        llm_model: "qwen3:4b",
        is_default: true,
      },
      {
        name: "cloud_hq",
        label: "云端高画质档（SDXL 动漫 + Wan2.1 I2V，1080p/30fps）",
        tier: "cloud",
        description: "云端 GPU 出片档",
        image_model: "checkpoint:sdxl:animagineXL_v31.safetensors",
        video_model_id: "wan21",
        video_steps: 20,
        video_fps: 24,
        video_size: [1280, 720],
        width: 1920,
        height: 1080,
        fps: 30,
        llm_provider: "deepseek",
        llm_model: "deepseek-chat",
        is_default: false,
      },
    ],
    default_profile: "local_dev",
    configured_profile: "local_dev",
    profile_configuration_valid: true,
    ...overrides,
  };
}

function samplePreflightReport(overrides = {}) {
  return {
    profile_id: "local_dev",
    profile_label: "本地轻量档（SD1.5 LCM＋IPAdapter + LTX-Video，720p/30fps）",
    overall_status: "ok",
    ready: true,
    checked_at: "2026-12-06T06:00:00+00:00",
    profile_summary: {
      profile_id: "local_dev",
      profile_label: "本地轻量档",
      tier: "local",
      image_model: "fast:sd15:anything-v5.safetensors",
      video_model_id: "ltxv",
      video_model_label: "LTX-Video 2B",
      video_size: [512, 288],
      video_fps: 8,
      delivery: "1280×720@30fps",
      llm_provider: "ollama",
      llm_model: "qwen3:4b",
    },
    checks: [
      {
        id: "profile_config",
        category: "profile",
        label: "算力与模型 Profile",
        status: "ok",
        summary: "已解析本地轻量档",
        detail: "",
        fix_hint: "",
        missing_items: [],
      },
      {
        id: "comfyui_runtime",
        category: "comfyui",
        label: "ComfyUI 运行时与依赖",
        status: "ok",
        summary: "ComfyUI 在线且依赖齐备",
        detail: "节点与权重均已就绪",
        fix_hint: "",
        missing_items: [],
      },
    ],
    counts: { ok: 2, warn: 0, error: 0 },
    ...overrides,
  };
}

function sampleRunPayload(overrides = {}) {
  return {
    id: "run-001",
    project_id: "proj-001",
    episode_id: "ep-001",
    profile_id: "local_dev",
    profile_snapshot: {
      name: "local_dev",
      label: "本地轻量档（SD1.5 LCM＋IPAdapter + LTX-Video，720p/30fps）",
      tier: "local",
      width: 1280,
      height: 720,
      fps: 30,
    },
    status: "running",
    current_step: "shot_images",
    steps: [
      {
        key: "ingest_novel",
        label: "导入小说与解析章节",
        status: "completed",
        started_at: "2026-12-06T06:00:00Z",
        finished_at: "2026-12-06T06:00:01Z",
        duration_seconds: 1.0,
        summary: "已解析 2 章（共 1500 字）",
        artifacts: { chapter_count: 2, character_count: 1500 },
        error: null,
      },
      {
        key: "story_bible",
        label: "整理故事设定",
        status: "completed",
        started_at: "2026-12-06T06:00:01Z",
        finished_at: "2026-12-06T06:00:15Z",
        duration_seconds: 14.2,
        summary: "故事设定已就绪（青石夜雨）",
        artifacts: { title: "青石夜雨" },
        error: null,
      },
      {
        key: "shot_images",
        label: "逐镜生成与定稿图片",
        status: "running",
        started_at: "2026-12-06T06:01:00Z",
        finished_at: null,
        duration_seconds: null,
        summary: null,
        artifacts: {},
        error: null,
      },
    ],
    completed_steps: 2,
    total_steps: 10,
    current_shot_index: 3,
    total_shots: 8,
    export_id: null,
    error_message: null,
    created_at: "2026-12-06T06:00:00Z",
    updated_at: "2026-12-06T06:01:25Z",
    started_at: "2026-12-06T06:00:00Z",
    finished_at: null,
    ...overrides,
  };
}

// ------------------------------------------------------------ Profiles

test("normalizeProfilesPayload：解析 local_dev / cloud_hq 成套参数与默认档", () => {
  const state = normalizeProfilesPayload(sampleProfilesPayload());
  assert.equal(state.profiles.length, 2);
  assert.equal(state.defaultProfile, "local_dev");
  assert.equal(state.configurationValid, true);

  const [local, cloud] = state.profiles;
  assert.equal(local.tierLabel, "本地档");
  assert.equal(local.deliveryText, "1280×720 @ 30fps");
  assert.equal(local.videoSizeText, "512×288");
  assert.equal(local.llmProviderLabel, "本地 Ollama");
  assert.equal(local.isDefault, true);

  assert.equal(cloud.tierLabel, "云端档");
  assert.equal(cloud.deliveryText, "1920×1080 @ 30fps");
  assert.equal(cloud.llmProviderLabel, "DeepSeek API");
  assert.equal(cloud.isDefault, false);
});

test("pickInitialProfile：优先已选合法档位，否则默认档，空列表返回空串", () => {
  const state = normalizeProfilesPayload(sampleProfilesPayload());
  assert.equal(pickInitialProfile(state, "cloud_hq"), "cloud_hq");
  assert.equal(pickInitialProfile(state, "nonexistent"), "local_dev");
  assert.equal(pickInitialProfile(state, ""), "local_dev");
  assert.equal(pickInitialProfile({ profiles: [], defaultProfile: "local_dev" }), "");
});

// ------------------------------------------------------------ Preflight

test("normalizePreflightReport：绿灯/黄灯/红灯语义严格映射，红灯绝不放行", () => {
  const okView = normalizePreflightReport(samplePreflightReport());
  assert.equal(okView.ready, true);
  assert.equal(okView.overallStatus, "ok");
  assert.equal(okView.statusMeta.light, "green");
  assert.equal(canStartWithPreflight(okView).allowed, true);
  assert.equal(canStartWithPreflight(okView).blocked, false);

  const warnView = normalizePreflightReport(
    samplePreflightReport({
      overall_status: "warn",
      ready: true,
      counts: { ok: 1, warn: 1, error: 0 },
      checks: [
        {
          id: "ffmpeg_and_font",
          category: "media",
          label: "FFmpeg 与中文字体",
          status: "warn",
          summary: "未找到中文字体，将降级为外挂 SRT 字幕",
          detail: "",
          fix_hint: "安装中文字体或设置 FFMPEG_SUBTITLE_FONT",
          missing_items: ["中文字体文件"],
        },
      ],
    })
  );
  assert.equal(warnView.ready, true);
  assert.equal(warnView.statusMeta.light, "yellow");
  assert.equal(warnView.warningChecks.length, 1);
  const warnDecision = canStartWithPreflight(warnView);
  assert.equal(warnDecision.allowed, true);
  assert.equal(warnDecision.warning, true);
  assert.ok(warnDecision.reason.includes("黄灯"));

  // 防御：即使后端错误地传 ready: true，只要有 error 检查项仍必须判为阻断！
  const errorView = normalizePreflightReport(
    samplePreflightReport({
      overall_status: "error",
      ready: true,
      counts: { ok: 1, warn: 0, error: 1 },
      checks: [
        {
          id: "comfyui_runtime",
          category: "comfyui",
          label: "ComfyUI 运行时与依赖",
          status: "error",
          summary: "缺少 Wan2.1 权重",
          detail: "models/diffusion_models 下未找到权重",
          fix_hint: "下载权重并放到 models/diffusion_models",
          missing_items: ["wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors"],
        },
      ],
    })
  );
  assert.equal(errorView.ready, false);
  assert.equal(errorView.statusMeta.light, "red");
  assert.equal(errorView.blockingChecks.length, 1);
  assert.equal(errorView.blockingChecks[0].hasActionableFix, true);
  const errDecision = canStartWithPreflight(errorView);
  assert.equal(errDecision.allowed, false);
  assert.equal(errDecision.blocked, true);
  assert.ok(errDecision.reason.includes("红灯"));
});

test("canStartWithPreflight：尚未体检时按 requireCheck 给出明确结论", () => {
  assert.equal(canStartWithPreflight(null).allowed, true);
  assert.equal(canStartWithPreflight(null, { requireCheck: true }).allowed, false);
  assert.equal(canStartWithPreflight(null, { requireCheck: true }).blocked, true);
});

// ------------------------------------------------------------ Duration & Shot & Artifacts

test("formatDuration 与 computeElapsedSeconds：未知返回「—」或 null，绝不造假", () => {
  for (const bad of [null, undefined, "", "abc", -3, Number.NaN]) {
    assert.equal(formatDuration(bad), "—");
  }
  assert.equal(formatDuration(0), "0s");
  assert.equal(formatDuration(3.45), "3.5s");
  assert.equal(formatDuration(65), "1分5秒");
  assert.equal(formatDuration(120), "2分");
  assert.equal(formatDuration(3661), "1小时1分1秒");

  assert.equal(computeElapsedSeconds(null), null);
  assert.equal(computeElapsedSeconds("invalid-date"), null);
  assert.equal(
    computeElapsedSeconds("2026-12-06T06:00:00Z", "2026-12-06T06:01:30Z"),
    90
  );
  assert.equal(
    computeElapsedSeconds("2026-12-06T06:00:00Z", null, Date.parse("2026-12-06T06:00:45Z")),
    45
  );
});

test("formatShotProgress：仅在 totalShots > 0 时显示真实镜头计数", () => {
  assert.equal(formatShotProgress(3, 8), "第 3 / 8 镜");
  assert.equal(formatShotProgress(0, 8), "共 8 镜");
  assert.equal(formatShotProgress(null, 0), "");
  assert.equal(formatShotProgress(2, null), "");
  // 当前镜头号不超出总镜数
  assert.equal(formatShotProgress(10, 8), "第 8 / 8 镜");
});

test("formatArtifactBadges：把产物字典翻成人话摘要标签", () => {
  const ingestBadges = formatArtifactBadges("ingest_novel", {
    chapter_count: 3,
    character_count: 4200,
  });
  assert.deepEqual(ingestBadges, [
    { label: "章节", value: "3 章" },
    { label: "原文", value: "4,200 字" },
  ]);

  const exportBadges = formatArtifactBadges("export_episode", {
    job_id: "job-1",
    export_id: "exp-1",
  });
  assert.deepEqual(exportBadges, [{ label: "成片导出", value: "已生成 MP4" }]);

  const voiceBadges = formatArtifactBadges("shot_voices", {
    total_shots: 6,
    generated: 4,
    reused: 1,
    silent: 1,
  });
  assert.equal(voiceBadges.length, 4);
});

// ------------------------------------------------------------ Run Normalization & Actions

test("normalizeAutopilotRun：补齐 10 步、计算实时耗时与当前镜头、绝不伪造百分比", () => {
  const nowMs = Date.parse("2026-12-06T06:01:30Z");
  const view = normalizeAutopilotRun(sampleRunPayload(), { nowMs });

  assert.equal(view.id, "run-001");
  assert.equal(view.steps.length, AUTOPILOT_STEPS.length);
  assert.equal(view.completedSteps, 2);
  assert.equal(view.totalSteps, 10);
  assert.equal(view.stepProgressText, "已完成 2 / 10 步");
  // 契约：对象上不允许存在伪造的 percent / percentage 字段
  assert.equal("percent" in view, false);
  assert.equal("percentage" in view, false);

  assert.equal(view.isActive, true);
  assert.equal(view.canCancel, true);
  assert.equal(view.canResume, false);
  assert.equal(view.canOpenDelivery, false);
  assert.equal(view.canStartNextEpisode, false);
  assert.equal(view.elapsedText, "1分30秒");
  assert.equal(view.shotProgressText, "第 3 / 8 镜");

  const imgStep = view.steps.find((s) => s.key === "shot_images");
  assert.equal(imgStep.isCurrent, true);
  assert.equal(imgStep.durationText, "30s");
  assert.equal(imgStep.shotProgressText, "第 3 / 8 镜");

  const ingestStep = view.steps.find((s) => s.key === "ingest_novel");
  assert.equal(ingestStep.durationText, "1s");
  assert.equal(ingestStep.artifactBadges.length, 2);
});

test("运行态按钮判定：失败/取消可断点续跑，完成后可跳转成片验收与一键续跑下一集", () => {
  const failed = sampleRunPayload({
    status: "failed",
    error_message: "步骤「生成分镜脚本」失败：LLM 超时",
    finished_at: "2026-12-06T06:02:00Z",
  });
  assert.equal(isRunActive(failed), false);
  assert.equal(canCancelRun(failed), false);
  assert.equal(canResumeRun(failed), true);
  assert.equal(canOpenDelivery(failed), false);
  assert.equal(canStartNextEpisode(failed), false);

  const cancelled = sampleRunPayload({ status: "cancelled" });
  assert.equal(canResumeRun(cancelled), true);
  assert.equal(canCancelRun(cancelled), false);

  const completed = sampleRunPayload({
    status: "completed",
    export_id: "exp-99",
    finished_at: "2026-12-06T06:10:00Z",
  });
  assert.equal(canResumeRun(completed), false);
  assert.equal(canCancelRun(completed), false);
  assert.equal(canOpenDelivery(completed), true);
  assert.equal(canStartNextEpisode(completed), true);
});

test("selectActiveOrLatestRun：刷新/重进时优先恢复目标运行或活跃运行", () => {
  const doneRun = sampleRunPayload({ id: "run-old", status: "completed" });
  const runningRun = sampleRunPayload({ id: "run-live", status: "running" });

  assert.equal(selectActiveOrLatestRun([doneRun, runningRun], "")?.id, "run-live");
  assert.equal(selectActiveOrLatestRun([doneRun, runningRun], "run-old")?.id, "run-old");
  assert.equal(selectActiveOrLatestRun([doneRun], "missing-id")?.id, "run-old");
  assert.equal(selectActiveOrLatestRun([], ""), null);
});

// ------------------------------------------------------------ 小说输入校验（绝不截断）

test("validateNovelInput：完整保留长小说全文不截断，拒绝不支持的文件格式", () => {
  const longNovel = "第一章 风起青萍\n" + "林渊立于雨中，望向远方灯火。".repeat(2000);
  const res = validateNovelInput(longNovel, null);
  assert.equal(res.valid, true);
  assert.equal(res.mode, "text");
  assert.equal(res.characterCount, longNovel.length);

  assert.equal(validateNovelInput("   \n\t ", null).valid, false);
  assert.equal(validateNovelInput("", { name: "story.epub" }).valid, true);
  assert.equal(validateNovelInput("", { name: "story.DOCX" }).valid, true);
  const badFile = validateNovelInput("", { name: "video.mp4" });
  assert.equal(badFile.valid, false);
  assert.ok(badFile.reason.includes("TXT"));
});

test("未知后端枚举降级安全：绝不返回空字符串", () => {
  assert.equal(runStatusMeta("new_status").label, "new_status");
  assert.equal(stepStatusMeta("new_step_status").label, "new_step_status");
  assert.ok(preflightStatusMeta("weird").label.includes("weird"));
});

test("空值数字与辅助展示函数：null 不被误判为 0，时间/剧集/徽标输出准确", () => {
  const nullBadges = formatArtifactBadges("ingest_novel", {
    chapter_count: null,
    character_count: "",
    episode_count: null,
  });
  assert.deepEqual(nullBadges, []);

  const runWithNullShots = normalizeAutopilotRun(
    sampleRunPayload({ current_shot_index: null, total_shots: null })
  );
  assert.equal(runWithNullShots.currentShotIndex, null);
  assert.equal(runWithNullShots.totalShots, null);
  assert.equal(runWithNullShots.shotProgressText, "");
  assert.equal(buildRunBadgeText(runWithNullShots), "2/10");

  const doneView = normalizeAutopilotRun(sampleRunPayload({ status: "completed" }));
  assert.equal(buildRunBadgeText(doneView), "整集制作完成");

  assert.equal(formatTimestamp(null), "—");
  assert.equal(formatTimestamp("not-a-date"), "—");
  assert.match(formatTimestamp("2026-12-06T06:00:00Z"), /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$/);

  const eps = [
    { id: "ep-1", episode_number: 1, title: "风起青萍" },
    { id: "ep-2", episode_number: 2, title: "" },
  ];
  assert.equal(findEpisodeLabel("ep-1", eps), "第 1 集 · 风起青萍");
  assert.equal(findEpisodeLabel("ep-2", eps), "第 2 集");
  assert.equal(findEpisodeLabel("missing", eps), "待分配剧集");
});

test("isPreflightForProfile 与 shouldAutoOpenAutopilot：防止切档错读旧体检，活跃运行刷新自动展开", () => {
  const localReport = normalizePreflightReport(samplePreflightReport({ profile_id: "local_dev" }));
  assert.equal(isPreflightForProfile(localReport, "local_dev"), true);
  assert.equal(isPreflightForProfile(localReport, "cloud_hq"), false);
  assert.equal(isPreflightForProfile(null, "local_dev"), false);

  const runningView = normalizeAutopilotRun(sampleRunPayload({ status: "running" }));
  const doneView = normalizeAutopilotRun(sampleRunPayload({ status: "completed" }));
  assert.equal(shouldAutoOpenAutopilot(runningView, "0"), true);
  assert.equal(shouldAutoOpenAutopilot(doneView, "1"), true);
  assert.equal(shouldAutoOpenAutopilot(doneView, "0"), false);
  assert.equal(shouldAutoOpenAutopilot(null, ""), false);
});

test("normalizeAutopilotRun：逐镜阶段中途失败或停止时保留失败时的真实镜头计数", () => {
  const failedAtShot = normalizeAutopilotRun(
    sampleRunPayload({
      status: "failed",
      current_step: "shot_images",
      current_shot_index: 5,
      total_shots: 8,
      steps: [
        {
          key: "shot_images",
          label: "逐镜生成与定稿图片",
          status: "failed",
          duration_seconds: 42.5,
          error: "ComfyUI 显存不足",
        },
      ],
    })
  );
  const imgStep = failedAtShot.steps.find((s) => s.key === "shot_images");
  assert.equal(imgStep.shotProgressText, "第 5 / 8 镜");
  assert.equal(imgStep.durationText, "42.5s");
  assert.equal(imgStep.error, "ComfyUI 显存不足");
});
