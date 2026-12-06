/**
 * T8 · 「小说直出一键制作（Autopilot）」与环境体检（Profiles / Preflight）纯函数工具箱。
 *
 * 严格无 I/O、无 DOM 依赖，供 ``AutopilotPanel.vue``、``SettingsView.vue``、
 * ``WorkspaceView.vue`` 共用，并由 ``autopilotState.test.mjs``（node --test）锁定契约。
 *
 * 纪律（对齐 AGENTS.md）：
 *   1. 绝不伪造百分比：只展示后端真实步骤数（已完成 X / 10 步）、真实阶段状态、
 *      真实耗时（来自 ``duration_seconds`` 或 ``started_at`` 到当前/结束时间）、
 *      真实当前镜头（第 N / M 镜）与后端产出的产物摘要；
 *   2. 绝不截断作者原文：校验函数只检查非空与字数统计，原样保留完整正文；
 *   3. 绝不隐藏失败或把红灯当绿灯：体检 ``ready`` 严格要求无任何 ``error`` 项；
 *   4. 未知后端枚举一律降级为可读文案，绝不渲染空白或抛出异常。
 */

/** 与后端 ``autopilot_service.AUTOPILOT_STEPS`` 逐项对齐的 10 步流水线定义。 */
export const AUTOPILOT_STEPS = [
  { key: "ingest_novel", label: "导入小说与解析章节" },
  { key: "story_bible", label: "整理故事设定" },
  { key: "episode_plan", label: "生成剧集规划" },
  { key: "script", label: "改编单集剧本" },
  { key: "assets", label: "提取关键资产与参考图" },
  { key: "storyboard", label: "生成分镜脚本" },
  { key: "shot_images", label: "逐镜生成与定稿图片" },
  { key: "shot_voices", label: "逐镜生成角色配音" },
  { key: "shot_videos", label: "逐镜动画化生成视频" },
  { key: "export_episode", label: "整集合成与导出成片" },
];

/** 会推进 ``current_shot_index / total_shots`` 的逐镜阶段。 */
export const PER_SHOT_STEP_KEYS = new Set([
  "shot_images",
  "shot_voices",
  "shot_videos",
]);

/** 支持上传的小说文档后缀（与后端 ``production.read_novel_upload`` 一致）。 */
export const NOVEL_UPLOAD_EXTENSIONS = [".txt", ".md", ".docx", ".epub", ".pdf"];
export const NOVEL_UPLOAD_ACCEPT = NOVEL_UPLOAD_EXTENSIONS.join(",");

/** Autopilot 运行状态 → 中文展示与交互标记。 */
export const RUN_STATUS_META = {
  pending: { label: "排队等待中", tone: "info", active: true },
  running: { label: "全自动制作中", tone: "running", active: true },
  completed: { label: "整集制作完成", tone: "ok", active: false },
  failed: { label: "中途失败（可断点续跑）", tone: "error", active: false },
  cancelled: { label: "已手动停止（可断点续跑）", tone: "warn", active: false },
};

/** 单步状态 → 中文展示。 */
export const STEP_STATUS_META = {
  pending: { label: "待执行", tone: "muted" },
  running: { label: "执行中", tone: "running" },
  completed: { label: "已完成", tone: "ok" },
  failed: { label: "失败", tone: "error" },
  cancelled: { label: "已停止", tone: "warn" },
};

/** Preflight 三色体检灯 → 中文展示。 */
export const PREFLIGHT_STATUS_META = {
  ok: { label: "绿灯 · 环境就绪", shortLabel: "通过", tone: "ok", light: "green" },
  warn: { label: "黄灯 · 可运行（有降级提示）", shortLabel: "警告", tone: "warn", light: "yellow" },
  error: { label: "红灯 · 存在阻塞缺失项", shortLabel: "阻断", tone: "error", light: "red" },
};

const TIER_LABELS = {
  local: "本地档",
  cloud: "云端档",
};

const LLM_PROVIDER_LABELS = {
  ollama: "本地 Ollama",
  deepseek: "DeepSeek API",
};

function toFiniteOrNull(value) {
  if (value === null || value === undefined || value === "") return null;
  const n = Number(value);
  return Number.isFinite(n) ? n : null;
}

export function runStatusMeta(status) {
  return (
    RUN_STATUS_META[status] || {
      label: status ? String(status) : "未知状态",
      tone: "muted",
      active: false,
    }
  );
}

export function stepStatusMeta(status) {
  return (
    STEP_STATUS_META[status] || {
      label: status ? String(status) : "未知",
      tone: "muted",
    }
  );
}

export function preflightStatusMeta(status) {
  return (
    PREFLIGHT_STATUS_META[status] || {
      label: status ? `未知状态（${status}）` : "尚未体检",
      shortLabel: status ? String(status) : "未知",
      tone: "muted",
      light: "unknown",
    }
  );
}

export function isRunActive(run) {
  return !!run && (run.status === "pending" || run.status === "running");
}

export function canCancelRun(run) {
  return isRunActive(run);
}

export function canResumeRun(run) {
  return !!run && (run.status === "failed" || run.status === "cancelled");
}

export function canOpenDelivery(run) {
  return !!run && run.status === "completed" && Boolean(run.episode_id || run.export_id);
}

export function canStartNextEpisode(run) {
  return !!run && run.status === "completed" && Boolean(run.project_id);
}

// ------------------------------------------------------------ Profiles 归一化

/**
 * 归一化 ``GET /api/v1/profiles`` 响应。
 *
 * 后端字段：
 *   { profiles: [{ name, label, tier, description, image_model, video_model_id,
 *                  video_steps, video_fps, video_size, width, height, fps,
 *                  llm_provider, llm_model, is_default }],
 *     default_profile, configured_profile, profile_configuration_valid }
 */
export function normalizeProfilesPayload(payload) {
  const rawList = Array.isArray(payload?.profiles) ? payload.profiles : [];
  const profiles = rawList
    .filter((item) => item && typeof item === "object" && item.name)
    .map((item) => {
      const size = Array.isArray(item.video_size) ? item.video_size : [];
      const videoSizeText =
        size.length >= 2 && Number(size[0]) > 0 && Number(size[1]) > 0
          ? `${size[0]}×${size[1]}`
          : "—";
      const deliveryText =
        Number(item.width) > 0 && Number(item.height) > 0
          ? `${item.width}×${item.height}${Number(item.fps) > 0 ? ` @ ${item.fps}fps` : ""}`
          : "—";
      const llmProvider = String(item.llm_provider || "");
      return {
        name: String(item.name),
        label: String(item.label || item.name),
        tier: String(item.tier || ""),
        tierLabel: TIER_LABELS[item.tier] || (item.tier ? String(item.tier) : "自定义档"),
        description: String(item.description || ""),
        imageModel: String(item.image_model || ""),
        videoModelId: String(item.video_model_id || ""),
        videoSteps: Number(item.video_steps || 0),
        videoFps: Number(item.video_fps || 0),
        videoSize: size.length >= 2 ? [Number(size[0]), Number(size[1])] : [],
        videoSizeText,
        width: Number(item.width || 0),
        height: Number(item.height || 0),
        fps: Number(item.fps || 0),
        deliveryText,
        llmProvider,
        llmProviderLabel: LLM_PROVIDER_LABELS[llmProvider] || llmProvider || "—",
        llmModel: String(item.llm_model || ""),
        isDefault: item.is_default === true,
      };
    });

  const defaultProfile = String(payload?.default_profile || "");
  const configuredProfile = String(payload?.configured_profile || defaultProfile || "");
  const configurationValid =
    payload?.profile_configuration_valid !== undefined
      ? Boolean(payload.profile_configuration_valid)
      : profiles.some((p) => p.name === defaultProfile);

  return {
    profiles,
    defaultProfile,
    configuredProfile,
    configurationValid,
  };
}

/**
 * 选择当前生效的 Profile 名称：优先保留已选且合法的档位，其次默认档位，最后列表首项。
 * 绝不凭空编造不存在的档位名。
 */
export function pickInitialProfile(profilesState, preferredProfileId = "") {
  const list = Array.isArray(profilesState?.profiles) ? profilesState.profiles : [];
  if (!list.length) return "";
  const names = new Set(list.map((p) => p.name));
  if (preferredProfileId && names.has(preferredProfileId)) return preferredProfileId;
  if (profilesState?.defaultProfile && names.has(profilesState.defaultProfile)) {
    return profilesState.defaultProfile;
  }
  return list[0].name;
}

// ------------------------------------------------------------ Preflight 归一化

/**
 * 归一化 ``GET /api/v1/preflight`` 响应为三色体检视图模型。
 *
 * 严格口径：只要存在任意 ``error`` 项（或后端 ``overall_status === 'error'``），
 * ``ready`` 必为 ``false``，绝不假装绿灯可启动。
 */
export function normalizePreflightReport(report) {
  if (!report || typeof report !== "object") return null;

  const rawChecks = Array.isArray(report.checks) ? report.checks : [];
  const checks = rawChecks.map((item, idx) => {
    const status = String(item?.status || "unknown");
    const missingItems = Array.isArray(item?.missing_items)
      ? item.missing_items.map((x) => String(x)).filter(Boolean)
      : [];
    const fixHint = String(item?.fix_hint || "").trim();
    const detail = String(item?.detail || "").trim();
    return {
      id: String(item?.id || `check_${idx}`),
      category: String(item?.category || ""),
      label: String(item?.label || item?.id || `检查项 ${idx + 1}`),
      status,
      statusMeta: preflightStatusMeta(status),
      summary: String(item?.summary || ""),
      detail,
      fixHint,
      missingItems,
      hasActionableFix: Boolean(fixHint || missingItems.length),
    };
  });

  const computedCounts = {
    ok: checks.filter((c) => c.status === "ok").length,
    warn: checks.filter((c) => c.status === "warn").length,
    error: checks.filter((c) => c.status === "error").length,
  };
  const rawCounts = report.counts && typeof report.counts === "object" ? report.counts : null;
  const parsedOk = toFiniteOrNull(rawCounts?.ok);
  const parsedWarn = toFiniteOrNull(rawCounts?.warn);
  const parsedError = toFiniteOrNull(rawCounts?.error);
  const counts = {
    ok: parsedOk !== null && parsedOk >= 0 ? parsedOk : computedCounts.ok,
    warn: parsedWarn !== null && parsedWarn >= 0 ? parsedWarn : computedCounts.warn,
    error: parsedError !== null && parsedError >= 0 ? parsedError : computedCounts.error,
  };

  let overallStatus = String(report.overall_status || "");
  if (!overallStatus) {
    if (counts.error > 0) overallStatus = "error";
    else if (counts.warn > 0) overallStatus = "warn";
    else if (counts.ok > 0) overallStatus = "ok";
    else overallStatus = "unknown";
  }

  const ready =
    report.ready === true &&
    overallStatus !== "error" &&
    counts.error === 0 &&
    computedCounts.error === 0;

  const summary =
    report.profile_summary && typeof report.profile_summary === "object"
      ? report.profile_summary
      : {};

  return {
    profileId: String(report.profile_id || summary.profile_id || ""),
    profileLabel: String(report.profile_label || summary.profile_label || ""),
    overallStatus,
    statusMeta: preflightStatusMeta(overallStatus),
    ready,
    checkedAt: report.checked_at ? String(report.checked_at) : "",
    profileSummary: {
      profileId: String(summary.profile_id || report.profile_id || ""),
      profileLabel: String(summary.profile_label || report.profile_label || ""),
      tier: String(summary.tier || ""),
      imageModel: String(summary.image_model || ""),
      videoModelId: String(summary.video_model_id || ""),
      videoModelLabel: String(summary.video_model_label || ""),
      videoSize: Array.isArray(summary.video_size) ? summary.video_size : [],
      videoFps: Number(summary.video_fps || 0),
      delivery: String(summary.delivery || ""),
      llmProvider: String(summary.llm_provider || ""),
      llmModel: String(summary.llm_model || ""),
    },
    counts,
    checks,
    blockingChecks: checks.filter((c) => c.status === "error"),
    warningChecks: checks.filter((c) => c.status === "warn"),
  };
}

/**
 * 结合体检报告判断是否允许一键启动：
 * - 红灯（ready=false）：明确阻断并给出缺失项数量；
 * - 黄灯（warn）：允许启动但高亮提示降级风险；
 * - 绿灯（ok）：安静通过；
 * - 尚未体检：默认允许（或可由调用方要求先体检），给出中性提示。
 */
export function canStartWithPreflight(preflightView, { requireCheck = false } = {}) {
  if (!preflightView) {
    return {
      allowed: !requireCheck,
      blocked: requireCheck,
      warning: false,
      reason: requireCheck ? "请先执行环境体检确认当前档位依赖就绪" : "尚未执行体检，建议先检测当前档位环境",
    };
  }
  if (!preflightView.ready || preflightView.overallStatus === "error") {
    const errCount = preflightView.counts?.error || preflightView.blockingChecks?.length || 1;
    return {
      allowed: false,
      blocked: true,
      warning: false,
      reason: `当前档位体检存在 ${errCount} 项红灯缺失，请按下方修复提示补齐并重新体检后再启动`,
    };
  }
  if (preflightView.overallStatus === "warn") {
    const warnCount = preflightView.counts?.warn || preflightView.warningChecks?.length || 1;
    return {
      allowed: true,
      blocked: false,
      warning: true,
      reason: `当前档位有 ${warnCount} 项黄灯降级提示，可以启动但建议先查看下方说明`,
    };
  }
  return {
    allowed: true,
    blocked: false,
    warning: false,
    reason: "",
  };
}

// ------------------------------------------------------------ 耗时、镜头与产物格式化

/** 耗时格式化：未知或非法返回「—」，绝不返回 NaN 或假 0。 */
export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || seconds === "") return "—";
  const n = Number(seconds);
  if (!Number.isFinite(n) || n < 0) return "—";
  if (n === 0) return "0s";
  if (n < 60) {
    return `${Number(n.toFixed(1))}s`;
  }
  const totalSec = Math.floor(n);
  const hours = Math.floor(totalSec / 3600);
  const minutes = Math.floor((totalSec % 3600) / 60);
  const rem = totalSec % 60;
  if (hours > 0) {
    return `${hours}小时${minutes}分${rem}秒`;
  }
  return rem > 0 ? `${minutes}分${rem}秒` : `${minutes}分`;
}

/**
 * 由真实 ISO 时间戳计算经过秒数（不伪造任何数字）。
 * 若开始时间缺失或无法解析则返回 ``null``。
 */
export function computeElapsedSeconds(startedAt, finishedAt = null, nowMs = Date.now()) {
  if (!startedAt) return null;
  const startMs = Date.parse(startedAt);
  if (!Number.isFinite(startMs)) return null;
  const endMs = finishedAt ? Date.parse(finishedAt) : Number(nowMs);
  if (!Number.isFinite(endMs)) return null;
  return Math.max(0, (endMs - startMs) / 1000);
}

/**
 * 格式化当前镜头进度（绝不编造百分比）。
 * 仅在 ``totalShots > 0`` 时输出真实计数。
 */
export function formatShotProgress(currentShotIndex, totalShots) {
  const total = Number(totalShots);
  if (!Number.isFinite(total) || total <= 0) return "";
  const current = Number(currentShotIndex);
  if (Number.isFinite(current) && current > 0) {
    const clamped = Math.min(Math.floor(current), Math.floor(total));
    return `第 ${clamped} / ${Math.floor(total)} 镜`;
  }
  return `共 ${Math.floor(total)} 镜`;
}

/**
 * 把单步的 ``artifacts`` 字典翻译成简洁中文摘要标签，供前端逐阶段展示。
 * 过滤掉纯内部 UUID（除 ``export_id`` 标注为「成片已导出」），避免界面堆砌技术噪音。
 */
export function formatArtifactBadges(stepKey, artifacts) {
  if (!artifacts || typeof artifacts !== "object") return [];
  const badges = [];
  const push = (label, value) => {
    if (value !== undefined && value !== null && String(value) !== "") {
      badges.push({ label, value: String(value) });
    }
  };

  const chapterCount = toFiniteOrNull(artifacts.chapter_count);
  if (chapterCount !== null && chapterCount >= 0) {
    push("章节", `${chapterCount} 章`);
  }
  const characterCount = toFiniteOrNull(artifacts.character_count);
  if (characterCount !== null && characterCount > 0) {
    push("原文", `${characterCount.toLocaleString("en-US")} 字`);
  }
  if (typeof artifacts.title === "string" && artifacts.title.trim()) {
    push("剧名", artifacts.title.trim());
  }
  const episodeCount = toFiniteOrNull(artifacts.episode_count);
  if (episodeCount !== null && episodeCount > 0) {
    push("规划剧集", `${episodeCount} 集`);
  }
  const episodeNumber = toFiniteOrNull(artifacts.episode_number);
  if (episodeNumber !== null && episodeNumber > 0) {
    push("当前制作", `第 ${episodeNumber} 集`);
  }
  const majorEventCount = toFiniteOrNull(artifacts.major_event_count);
  if (majorEventCount !== null && majorEventCount > 0) {
    push("大事件", `${majorEventCount} 条`);
  }
  const sceneCount = toFiniteOrNull(artifacts.scene_count);
  if (sceneCount !== null && sceneCount > 0) {
    push("场次", `${sceneCount} 场`);
  }
  const totalDuration = toFiniteOrNull(artifacts.total_duration);
  if (totalDuration !== null && totalDuration > 0) {
    push("剧本时长", formatDuration(totalDuration));
  }
  if (Array.isArray(artifacts.generated_reference_jobs)) {
    push("新参考图", `${artifacts.generated_reference_jobs.length} 张`);
  }
  const totalShots = toFiniteOrNull(artifacts.total_shots);
  if (totalShots !== null && totalShots > 0) {
    push("镜头", `${totalShots} 镜`);
  }
  const generated = toFiniteOrNull(artifacts.generated);
  if (generated !== null && generated > 0) {
    push("新生成", `${generated} 镜`);
  }
  const reused = toFiniteOrNull(artifacts.reused);
  if (reused !== null && reused > 0) {
    push("复用", `${reused} 镜`);
  }
  const silent = toFiniteOrNull(artifacts.silent);
  if (silent !== null && silent > 0) {
    push("无台词", `${silent} 镜`);
  }
  if (stepKey === "export_episode" && artifacts.export_id) {
    push("成片导出", "已生成 MP4");
  }

  return badges;
}

// ------------------------------------------------------------ AutopilotRun 归一化

/**
 * 归一化后端 ``AutopilotRun``（``GET /autopilot/runs/{id}`` 等路由的响应）为前端视图模型。
 *
 * 注意：绝不生成伪造百分比字段；进度只通过「已完成 X / 10 步」、单步状态、
 * 实时耗时与当前镜头计数表达。
 */
export function normalizeAutopilotRun(run, { nowMs = Date.now() } = {}) {
  if (!run || typeof run !== "object") return null;

  const status = String(run.status || "pending");
  const statusMeta = runStatusMeta(status);
  const active = isRunActive(run);

  const rawSteps = Array.isArray(run.steps) ? run.steps : [];
  const rawByKey = new Map();
  for (const s of rawSteps) {
    if (s && typeof s === "object" && s.key) {
      rawByKey.set(String(s.key), s);
    }
  }

  const currentStepKey = run.current_step ? String(run.current_step) : "";
  const currentShotIndex = toFiniteOrNull(run.current_shot_index);
  const totalShots = toFiniteOrNull(run.total_shots);
  const runShotProgressText = formatShotProgress(currentShotIndex, totalShots);

  const orderedDefs = [...AUTOPILOT_STEPS];
  // 保留后端可能新增的未知步骤，不静默丢弃
  for (const s of rawSteps) {
    if (s?.key && !orderedDefs.some((d) => d.key === s.key)) {
      orderedDefs.push({ key: String(s.key), label: String(s.label || s.key) });
    }
  }

  const steps = orderedDefs.map((def, idx) => {
    const raw = rawByKey.get(def.key) || {};
    const stepStatus = String(raw.status || "pending");
    const stepMeta = stepStatusMeta(stepStatus);
    const isCurrent = active && currentStepKey === def.key;

    let durationSeconds = null;
    if (raw.duration_seconds !== null && raw.duration_seconds !== undefined && raw.duration_seconds !== "") {
      const parsed = Number(raw.duration_seconds);
      if (Number.isFinite(parsed) && parsed >= 0) durationSeconds = parsed;
    } else if (stepStatus === "running" && raw.started_at) {
      durationSeconds = computeElapsedSeconds(raw.started_at, null, nowMs);
    } else if (raw.started_at && raw.finished_at) {
      durationSeconds = computeElapsedSeconds(raw.started_at, raw.finished_at, nowMs);
    }

    const stepShotProgress =
      PER_SHOT_STEP_KEYS.has(def.key) &&
      (stepStatus === "running" ||
        isCurrent ||
        (currentStepKey === def.key &&
          (stepStatus === "failed" || stepStatus === "cancelled")))
        ? runShotProgressText
        : "";

    const artifacts = raw.artifacts && typeof raw.artifacts === "object" ? raw.artifacts : {};

    return {
      index: idx + 1,
      key: def.key,
      label: String(raw.label || def.label),
      status: stepStatus,
      statusMeta: stepMeta,
      isCurrent,
      startedAt: raw.started_at || null,
      finishedAt: raw.finished_at || null,
      durationSeconds,
      durationText: formatDuration(durationSeconds),
      summary: String(raw.summary || ""),
      artifacts,
      artifactBadges: formatArtifactBadges(def.key, artifacts),
      shotProgressText: stepShotProgress,
      error: String(raw.error || ""),
    };
  });

  const completedSteps = steps.filter((s) => s.status === "completed").length;
  const totalSteps = steps.length;
  const currentStepObj = steps.find((s) => s.key === currentStepKey) || null;
  const failedStepObj = steps.find((s) => s.status === "failed") || null;

  const elapsedSeconds = computeElapsedSeconds(
    run.started_at || null,
    active ? null : run.finished_at || null,
    nowMs
  );

  const snapshot =
    run.profile_snapshot && typeof run.profile_snapshot === "object"
      ? run.profile_snapshot
      : {};

  return {
    id: String(run.id || ""),
    projectId: String(run.project_id || ""),
    episodeId: run.episode_id ? String(run.episode_id) : "",
    profileId: String(run.profile_id || snapshot.name || ""),
    profileLabel: String(snapshot.label || run.profile_id || ""),
    profileSnapshot: snapshot,
    status,
    statusMeta,
    isActive: active,
    canCancel: canCancelRun(run),
    canResume: canResumeRun(run),
    canOpenDelivery: canOpenDelivery(run),
    canStartNextEpisode: canStartNextEpisode(run),
    currentStepKey,
    currentStepLabel: currentStepObj?.label || "",
    failedStepLabel: failedStepObj?.label || "",
    completedSteps,
    totalSteps,
    stepProgressText: `已完成 ${completedSteps} / ${totalSteps} 步`,
    currentShotIndex,
    totalShots,
    shotProgressText: runShotProgressText,
    exportId: run.export_id ? String(run.export_id) : "",
    errorMessage: String(run.error_message || ""),
    createdAt: run.created_at || null,
    updatedAt: run.updated_at || null,
    startedAt: run.started_at || null,
    finishedAt: run.finished_at || null,
    elapsedSeconds,
    elapsedText: formatDuration(elapsedSeconds),
    steps,
  };
}

/**
 * 刷新/重进页面时从后端 ``runs[]`` 列表恢复应展示的运行记录：
 *   1. 若 ``preferredRunId`` 命中列表中的记录，优先恢复它；
 *   2. 否则优先恢复当前仍在进行中（pending/running）的运行；
 *   3. 否则恢复最近一条历史运行（后端已按 created_at 倒序）。
 */
export function selectActiveOrLatestRun(runs, preferredRunId = "") {
  const list = Array.isArray(runs) ? runs.filter((r) => r && r.id) : [];
  if (!list.length) return null;
  if (preferredRunId) {
    const matched = list.find((r) => r.id === preferredRunId);
    if (matched) return matched;
  }
  const active = list.find((r) => isRunActive(r));
  if (active) return active;
  return list[0];
}

// ------------------------------------------------------------ 小说输入校验（绝不截断）

/**
 * 校验粘贴正文或上传文件是否满足启动条件。
 * 绝不截断 ``novelText``，原样返回字数统计供 UI 展示。
 */
export function validateNovelInput(novelText, selectedFile = null) {
  if (selectedFile) {
    const fileName = String(selectedFile.name || "");
    const lower = fileName.toLowerCase();
    const supported = NOVEL_UPLOAD_EXTENSIONS.some((ext) => lower.endsWith(ext));
    if (!supported) {
      return {
        valid: false,
        mode: "upload",
        characterCount: 0,
        reason: `暂不支持该文件格式（${fileName || "未知文件"}），仅支持 TXT、Markdown、DOCX、EPUB、PDF`,
      };
    }
    return {
      valid: true,
      mode: "upload",
      characterCount: typeof novelText === "string" ? novelText.length : 0,
      reason: "",
    };
  }

  const raw = typeof novelText === "string" ? novelText : "";
  const trimmed = raw.trim();
  if (!trimmed) {
    return {
      valid: false,
      mode: "text",
      characterCount: 0,
      reason: "请粘贴完整小说正文，或选择一个小说文档（TXT / MD / DOCX / EPUB / PDF）",
    };
  }
  return {
    valid: true,
    mode: "text",
    characterCount: raw.length,
    reason: "",
  };
}

/**
 * 格式化 ISO 时间戳为简洁中文时间，非法或缺失返回「—」。
 */
export function formatTimestamp(isoString) {
  if (!isoString) return "—";
  const ms = Date.parse(isoString);
  if (!Number.isFinite(ms)) return "—";
  const d = new Date(ms);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
}

/**
 * 查找剧集的可读标签（如「第 1 集 · 雨夜初逢」），未命中时返回兜底文案。
 */
export function findEpisodeLabel(episodeId, episodes = [], fallback = "待分配剧集") {
  if (!episodeId) return fallback;
  const list = Array.isArray(episodes) ? episodes : [];
  const ep = list.find((item) => item && item.id === episodeId);
  if (!ep) return fallback;
  const num = Number(ep.episode_number);
  const title = String(ep.title || "").trim();
  if (Number.isFinite(num) && num > 0) {
    return title ? `第 ${num} 集 · ${title}` : `第 ${num} 集`;
  }
  return title || fallback;
}

/**
 * 供顶栏按钮和历史选择器使用的简短真实进度摘要（绝不含伪造百分比）。
 */
export function buildRunBadgeText(runView) {
  if (!runView) return "";
  if (runView.isActive) {
    return `${runView.completedSteps}/${runView.totalSteps}`;
  }
  return runView.statusMeta?.label || runView.status || "";
}

/**
 * 判断体检视图是否与当前选中的 Profile 一致，防止切档瞬间把旧档位绿灯当成新档位结果。
 */
export function isPreflightForProfile(preflightView, profileId) {
  if (!preflightView) return false;
  if (!profileId) return true;
  return preflightView.profileId === String(profileId);
}

/**
 * 工作台加载/刷新时是否应自动展开小说直出面板：
 * - 只要后端存在进行中（pending/running）任务，强制展开以实现无损恢复；
 * - 否则尊重用户上次的展开/收起偏好。
 */
export function shouldAutoOpenAutopilot(runView, storedPreference = "") {
  if (runView?.isActive) return true;
  return storedPreference === "1";
}
