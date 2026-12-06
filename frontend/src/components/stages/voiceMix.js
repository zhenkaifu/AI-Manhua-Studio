/**
 * T6 · 配音阶段的纯函数工具箱（无任何 I/O，方便单测与复用）。
 *
 * 放到 stages/ 下的原因：只有「配音工作台（EpisodeVoicePanel）」与
 * 「导出前复核（EpisodeDeliveryPanel / VideoProductionPanel）」两处消费，
 * 不值得为它引入全局 store，也不想让两个组件各抄一份口径不同的判定。
 *
 * 纪律：
 *   - 不猜测后端字段。所有状态文案都由后端返回的 ``status`` / ``ready`` /
 *     ``reasons`` 直接决定，缺失时宁可显示「未知」也不伪造进度或成功；
 *   - 纯函数只做「把后端结构翻成人话」，不发请求、不读 DOM。
 */

/** 缺音原因 → 中文说明（与 voice_generation_service.missing_voice_shots 的枚举一一对应）。 */
export const MISSING_STATUS = {
  no_voice: { label: "完全没有配音", tone: "danger", action: "生成配音" },
  unselected: { label: "有版本但未定稿", tone: "warn", action: "定稿最新版本" },
  file_lost: { label: "定稿音频文件丢失", tone: "danger", action: "重新生成" },
  unmeasured: { label: "读不出时长", tone: "warn", action: "人工核对" },
};

/** 未知枚举也要能显示，绝不因为后端加了新状态就渲染空字符串。 */
export function missingStatus(status) {
  return MISSING_STATUS[status] || { label: status || "未知状态", tone: "warn", action: "" };
}

/**
 * 缺音计数归一化（T6）：同一个语义在后端有两种拼法，必须在这里一次性收敛。
 *
 *   * ``GET /episodes/{id}/voices/missing``   → ``count`` / ``unmeasured_count``
 *   * ``GET /episodes/{id}/export/preflight`` → ``missing_voice_count`` /
 *     ``missing_voice_unmeasured_count``
 *   * 本模块供组件兜底用的视图模型            → ``count`` / ``unmeasured``
 *
 * 为什么单独抽出来：``EpisodeDeliveryPanel`` 的「一键补配」禁用理由直接读这两个
 * 数字，之前只读 ``unmeasured``（视图模型字段），而主接口下发的是
 * ``unmeasured_count``，于是「只是读不出时长」这条禁用理由永远走不到——
 * 按钮在**该灰的时候可点**，点下去又被后端判定「无需补配」，典型的死按钮。
 * 所有调用方统一走这里，避免再次拼错字段名。
 */
export function missingCounts(payload) {
  const toNumber = (value) => {
    const n = Number(value);
    return Number.isFinite(n) && n > 0 ? n : 0;
  };
  return {
    count: toNumber(payload?.count ?? payload?.missing_voice_count ?? 0),
    unmeasured: toNumber(
      payload?.unmeasured_count ??
        payload?.unmeasured ??
        payload?.missing_voice_unmeasured_count ??
        0
    ),
  };
}

/**
 * 缺音体检结果 → 视图模型。
 *
 * ``GET /episodes/{id}/voices/missing`` 的真实字段：
 *   { count, unmeasured_count, total_shot_count, voiced_shot_count,
 *     silent_shot_ids[], shots[], notice, fill_url, fill_available }
 *
 * ``blocking``（count）只统计会让人声缺失的镜头；``unmeasured`` 单独计数，
 * 因为它「有声音但对不齐」，属于提示而非阻断。
 */
export function missingSummary(payload) {
  const shots = Array.isArray(payload?.shots) ? payload.shots : [];
  const { count, unmeasured } = missingCounts(payload);
  return {
    count,
    unmeasured,
    total: Number(payload?.total_shot_count ?? 0),
    voiced: Number(payload?.voiced_shot_count ?? 0),
    silent: Array.isArray(payload?.silent_shot_ids) ? payload.silent_shot_ids.length : 0,
    shots: shots.map((item) => ({
      ...item,
      statusLabel: missingStatus(item?.status).label,
      tone: missingStatus(item?.status).tone,
      actionLabel: missingStatus(item?.status).action,
    })),
    // 只有真正「会没声音」或「读不出时长」才需要提醒；其余情况安静通过。
    needsAttention: count + unmeasured > 0,
    notice: payload?.notice || "",
    // 后端明确下发不可补配时必须说明原因，而不是留一个点不动的按钮。
    fillAvailable: payload?.fill_available !== false,
  };
}

/**
 * 合音预览体检结果 → 视图模型。
 *
 * ``GET /shots/{id}/mix-info`` 的真实字段：
 *   { ready, preview_url, reasons[], notice, has_dialogue,
 *     video_id, video_duration, voice_id, voice_version, voice_duration,
 *     voice_fell_back, fill_url, cpu_only, notice_about_gpu }
 *
 * ``ready=false`` 时 ``reasons`` 就是「为什么不能试听」的原文，前端照抄，
 * 这样后端加的每一个客观原因都能被用户看到，不会出现点了没反应的死按钮。
 */
export function mixReadiness(payload, shotIndex) {
  const reasons = Array.isArray(payload?.reasons) ? payload.reasons.filter(Boolean) : [];
  const ready = payload?.ready === true && reasons.length === 0;
  if (!payload) {
    // 形状必须与下面的正常分支完全一致：调用方（``mixState``）会用同一套字段
    // 渲染卡片，少一个键就会让某个分支读到 undefined 而静默渲染成空白。
    return {
      ready: false,
      reasons: ["暂时读不到该镜头的合音条件，请刷新后重试"],
      url: "",
      notice: "",
      hasDialogue: false,
      videoDuration: null,
      voiceDuration: null,
      voiceVersion: null,
      fellBack: false,
      fillUrl: "",
      gpuNotice: "",
      shotIndex: shotIndex ?? null,
    };
  }
  return {
    ready,
    reasons: ready ? [] : reasons.length ? reasons : ["该镜头当前不具备合音条件"],
    // 注意：后端下发的是根相对路径（/api/v1/shots/{id}/mix-preview）。
    // 本仓库的 vite 没有配 /api 代理，直接把相对路径塞给 <audio>/new Audio()
    // 会打到前端端口变成 404，所以播放一律走 api.mixPreviewUrl() 的绝对地址；
    // 这里保留原始值仅用于说明「后端确实提供了预览入口」。
    url: ready ? payload.preview_url || "" : "",
    notice: payload.notice || "",
    hasDialogue: payload.has_dialogue === true,
    videoDuration: payload.video_duration ?? null,
    voiceDuration: payload.voice_duration ?? null,
    voiceVersion: payload.voice_version ?? null,
    fellBack: payload.voice_fell_back === true,
    // 缺配音导致的不可试听，直接把「去补配」入口带给用户
    fillUrl: payload.fill_url || "",
    gpuNotice: payload.notice_about_gpu || "",
    shotIndex: shotIndex ?? payload.shot_index ?? null,
  };
}

// ------------------------------------------------------- 合音入口的前置条件

/**
 * 合音「缺口」判定（T6 回归修复）：把「缺视频」和「缺配音」拆成两个独立事实。
 *
 * 为什么必须拆开：``VideoProductionPanel`` 的合音引导块曾经用
 * ``voice_status !== 'ready' && !== 'silent'`` 就渲染一个「重新生成视频」按钮，
 * 结果把两种完全相反的缺口混成同一类——
 *   * 已有视频但缺配音 → 把作者引去重复生视频（真正该做的是补配音）；
 *   * 已有配音但缺视频 → 真正需要生成视频，按钮反而不出现。
 * 引导逻辑由此完全倒置。判定收敛到这里，模板只读结论，不再自己写条件。
 */
export function mixLacksVideo(shot) {
  return !Array.isArray(shot?.videos) || shot.videos.length === 0;
}

/**
 * 合音缺不缺音轨（第二参数是 ``mixReadiness`` 的结果，可为空）。
 *
 * 不能简单写成 ``status !== 'ready' && !== 'silent'``：
 *   * ``unmeasured``（定稿配音读不出时长）音频文件其实存在，后端照样能混音，
 *     算成「缺配音」会让作者对着一块没问题的镜头去补配；
 *   * ``ready`` 但音频文件被删的情况，只有后端体检的 ``reasons`` 才能发现。
 */
export function mixLacksVoice(shot, readiness) {
  const status = shot?.voice_status;
  if (status === 'silent') return false; // 无台词：不算缺配音
  if (status === 'missing') return true; // 确定没有可用配音
  const reasons = Array.isArray(readiness?.reasons) ? readiness.reasons : [];
  return reasons.some(
    (reason) =>
      typeof reason === 'string' && (reason.includes('配音') || reason.includes('混音'))
  );
}

/**
 * 真正该提供「生成视频」入口的场景：缺视频 + 有定稿图 + 没有进行中任务。
 * 缺配音场景绝不提供它——那只会让作者重复生视频却仍然合不出声。
 */
export function canGenerateForMix(shot) {
  return mixLacksVideo(shot) && !!shot?.selected_image && !shot?.active_job;
}

/**
 * 合音入口是否该出现：无台词镜头后端永远混不出音轨（``ready`` 恒为 false），
 * 给它一个「合音预览」按钮就是把作者引向一个必然落空的点击。
 */
export function mixEntryAvailable(shot) {
  return shot?.voice_status !== 'silent';
}

/** 时长展示：未知一律「—」，绝不显示假 0。 */
export function seconds(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (Number.isNaN(n)) return "—";
  return String(Number(n.toFixed(2)));
}

// -------------------------------------------------- T9：时间轴、返工与重合片纯函数

/** 显式降级枚举 → 徽章视图（与 backend episode_export_service.DEGRADATION_LABELS 严格对齐）。 */
export const TIMELINE_DEGRADATIONS = {
  still_image_fallback: {
    label: "定稿图定格",
    detail: "定稿图定格（该镜还没有分镜视频）",
    tone: "warn",
  },
  silent_missing_voice: {
    label: "缺配音（静音）",
    detail: "无人声（有台词但缺可用配音）",
    tone: "danger",
  },
  silent_no_dialogue: {
    label: "无台词静音",
    detail: "无台词（剧本未写台词，本来无需配音）",
    tone: "muted",
  },
  voice_unselected_fallback: {
    label: "未定稿配音兜底",
    detail: "未选定稿，使用最新配音版本",
    tone: "warn",
  },
  voice_extended_duration: {
    label: "配音拉长镜头",
    detail: "镜头已拉长以容纳超长台词",
    tone: "info",
  },
};

/** 单个降级标签翻译：未知枚举也保留后端原文或枚举名，绝不渲染空白。 */
export function degradationBadge(tag, backendLabel = "") {
  const key = String(tag || "").trim();
  const known = TIMELINE_DEGRADATIONS[key];
  if (known) {
    return {
      key,
      label: known.label,
      detail: backendLabel || known.detail,
      tone: known.tone,
    };
  }
  const fallback = String(backendLabel || key || "未知降级");
  return {
    key: key || "unknown",
    label: fallback,
    detail: fallback,
    tone: "warn",
  };
}

/** 相对最新成片的改动字段（对应 backend _CHANGE_KEYS）。 */
export const CHANGED_FIELD_LABELS = {
  asset_id: "画面素材",
  shot_video_id: "分镜视频",
  voice_id: "配音版本",
  voice_version: "配音版本",
  segment_duration: "镜头时长",
  subtitle: "台词字幕",
};

/** 把 changed_fields 转为去重后的中文标签数组；未知字段保留原文。 */
export function formatChangedFields(fields) {
  if (!Array.isArray(fields) || fields.length === 0) return [];
  const seen = new Set();
  const out = [];
  for (const field of fields) {
    if (!field) continue;
    const key = String(field);
    const label = CHANGED_FIELD_LABELS[key] || key;
    if (!seen.has(label)) {
      seen.add(label);
      out.push(label);
    }
  }
  return out;
}

/** 单镜返工动作顺序与中文名（与 backend REWORK_ACTIONS 严格一致）。 */
export const REWORK_ACTION_ORDER = ["image", "video", "voice", "duration"];

export const REWORK_ACTION_LABELS = {
  image: "重新生成定稿图",
  video: "重新生成分镜视频",
  voice: "重新配音",
  duration: "改镜头时长",
};

/** 秒数 → ``MM:SS.d`` 时间码；未知或负数返回「—」，正确处理 59.96 → 01:00.0 进位。 */
export function formatTimecode(value) {
  if (value === null || value === undefined || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  const tenths = Math.round(n * 10);
  const totalSeconds = Math.floor(tenths / 10);
  const dec = tenths % 10;
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${String(mins).padStart(2, "0")}:${String(secs).padStart(2, "0")}.${dec}`;
}

/** 累计起止时间区间展示（素材缺失导致起止未知时如实提示）。 */
export function formatTimeRange(start, end) {
  const s = formatTimecode(start);
  const e = formatTimecode(end);
  if (s === "—" || e === "—") return "时间未定";
  return `${s} – ${e}`;
}

/**
 * 单镜逐动作 blockers 严格归一化（零死按钮契约）。
 *
 * 纪律：
 *   1. 只信任后端显式下发的 ``ready === true`` 且 ``reason`` 为空；
 *   2. 后端若漏掉某动作（或整条 blockers 缺失），默认判为不可执行并给出明确中文原因，
 *      绝不私自猜测「大概能点」；
 *   3. 不可执行时必然有非空 ``reason``，前端直接绑定按钮禁用态与原因文案。
 */
export function normalizeShotBlockers(shot) {
  const rawList = Array.isArray(shot?.blockers) ? shot.blockers : [];
  const rawMap = new Map();
  for (const item of rawList) {
    if (item && typeof item.action === "string") {
      rawMap.set(item.action, item);
    }
  }
  const byAction = {};
  const list = [];
  for (const action of REWORK_ACTION_ORDER) {
    const raw = rawMap.get(action);
    const defaultLabel = REWORK_ACTION_LABELS[action] || action;
    if (!raw) {
      const entry = {
        action,
        label: defaultLabel,
        ready: false,
        disabled: true,
        reason: "尚未读取到该动作的后端前置条件，请刷新时间轴后重试",
        url: "",
      };
      byAction[action] = entry;
      list.push(entry);
      continue;
    }
    const reasonText = typeof raw.reason === "string" ? raw.reason.trim() : "";
    const ready = raw.ready === true && reasonText === "";
    const entry = {
      action,
      label: raw.label || defaultLabel,
      ready,
      disabled: !ready,
      reason: ready ? "" : reasonText || "当前不满足执行条件，请检查素材或等待任务完成",
      url: typeof raw.url === "string" ? raw.url : "",
    };
    byAction[action] = entry;
    list.push(entry);
  }
  return { byAction, list };
}

/** 读取指定动作的 blocker 状态（找不到动作同样保守禁用）。 */
export function getActionBlocker(shot, action) {
  const { byAction } = normalizeShotBlockers(shot);
  return (
    byAction[action] || {
      action: String(action || ""),
      label: REWORK_ACTION_LABELS[action] || String(action || "未知操作"),
      ready: false,
      disabled: true,
      reason: "不支持的操作类型",
      url: "",
    }
  );
}

/** 单镜时长输入校验（与 backend rework_shot 1–600 整数秒保持一致）。 */
export function validateReworkDuration(raw) {
  if (raw === null || raw === undefined || String(raw).trim() === "") {
    return { valid: false, value: null, reason: "请输入目标镜头时长（1–600 整数秒）" };
  }
  const n = Number(raw);
  if (!Number.isInteger(n)) {
    return { valid: false, value: null, reason: "镜头时长必须为整数秒（例如 4）" };
  }
  if (n < 1 || n > 600) {
    return { valid: false, value: null, reason: `镜头时长必须在 1–600 秒之间，当前输入为 ${n} 秒` };
  }
  return { valid: true, value: n, reason: "" };
}

/** 归一化时间轴单镜对象（纯函数，保留全部后端原始字段并补齐视图派生值）。 */
export function normalizeTimelineShot(shot) {
  if (!shot || typeof shot !== "object") return null;
  const degradations = Array.isArray(shot.degradations) ? shot.degradations : [];
  const backendLabels = Array.isArray(shot.degradation_labels) ? shot.degradation_labels : [];
  const degradationBadges = degradations.map((tag, index) =>
    degradationBadge(tag, backendLabels[index] || "")
  );
  const { byAction: blockersByAction, list: blockersList } = normalizeShotBlockers(shot);
  const activeJob =
    shot.active_job && ["pending", "running"].includes(shot.active_job.status)
      ? shot.active_job
      : null;
  const changedSinceExport = shot.changed_since_export === true;
  const changedFieldLabels = formatChangedFields(shot.changed_fields);
  const subtitle = typeof shot.subtitle === "string" ? shot.subtitle.trim() : "";
  const dialogue = typeof shot.dialogue === "string" ? shot.dialogue.trim() : "";

  return {
    ...shot,
    startText: formatTimecode(shot.start_time),
    endText: formatTimecode(shot.end_time),
    timeRangeText: formatTimeRange(shot.start_time, shot.end_time),
    segmentDurationText: seconds(shot.segment_duration ?? shot.duration),
    scriptDurationText: seconds(shot.duration),
    degradationBadges,
    changedSinceExport,
    needsRecompose: changedSinceExport,
    changedFieldLabels,
    blockersByAction,
    blockersList,
    activeJob,
    hasActiveJob: activeJob !== null,
    hasDialogue: dialogue.length > 0,
    hasSubtitle: subtitle.length > 0,
    hasImagePreview: Boolean(shot.image_url),
    hasVideoPreview: Boolean(shot.video_url),
    hasVoicePreview: Boolean(shot.voice_url),
  };
}

/**
 * 归一化整集时间轴（``GET /episodes/{id}/timeline``）。
 *
 * 严格按 ``shot_index`` 升序排序（绝不依赖数组恰好有序，也不篡改原数组），
 * 并把「是否存在变更镜头 → 高亮快速重合片」收口成单一真值。
 */
export function normalizeEpisodeTimeline(payload) {
  if (!payload || typeof payload !== "object") return null;
  const rawShots = Array.isArray(payload.shots) ? payload.shots : [];
  const shots = rawShots
    .map(normalizeTimelineShot)
    .filter(Boolean)
    .sort((a, b) => {
      const idxDiff = (Number(a.shot_index) || 0) - (Number(b.shot_index) || 0);
      if (idxDiff !== 0) return idxDiff;
      return String(a.shot_id || "").localeCompare(String(b.shot_id || ""));
    });

  const changedShots = shots.filter((s) => s.changedSinceExport);
  const changedShotCount =
    typeof payload.changed_shot_count === "number" && Number.isFinite(payload.changed_shot_count)
      ? Math.max(0, payload.changed_shot_count)
      : changedShots.length;
  const changedShotIds = Array.isArray(payload.changed_shot_ids)
    ? payload.changed_shot_ids
    : changedShots.map((s) => s.shot_id);

  const degCounts = payload.degradations && typeof payload.degradations === "object"
    ? payload.degradations
    : {};
  const degLabels = payload.degradation_labels && typeof payload.degradation_labels === "object"
    ? payload.degradation_labels
    : {};
  const degradationSummary = Object.entries(degCounts)
    .filter(([, count]) => Number(count) > 0)
    .map(([tag, count]) => ({
      ...degradationBadge(tag, degLabels[tag] || ""),
      count: Number(count),
    }));

  const fr = payload.fast_recompose && typeof payload.fast_recompose === "object"
    ? payload.fast_recompose
    : null;
  const frReason = typeof fr?.reason === "string" ? fr.reason.trim() : "";
  const frAvailable = fr?.available === true && frReason === "";
  const fastRecompose = {
    available: frAvailable,
    highlighted: frAvailable && changedShotCount > 0,
    url: typeof fr?.url === "string" ? fr.url : "",
    expectedReusedCount: Math.max(0, Number(fr?.expected_reused_count ?? 0) || 0),
    expectedRerenderedCount: Math.max(0, Number(fr?.expected_rerendered_count ?? 0) || 0),
    reason: frAvailable ? "" : frReason || "当前无法快速重合片，请先检查成片版本与素材状态",
  };

  const activeExportJob =
    payload.active_export_job &&
    ["pending", "running"].includes(payload.active_export_job.status)
      ? payload.active_export_job
      : null;

  return {
    episodeId: payload.episode_id || "",
    episodeTitle: payload.episode_title || "",
    preferVideo: payload.prefer_video !== false,
    totalDuration: Number.isFinite(Number(payload.total_duration))
      ? Number(payload.total_duration)
      : null,
    totalDurationText: formatTimecode(payload.total_duration),
    shotCount: shots.length,
    shots,
    missing: Array.isArray(payload.missing) ? payload.missing : [],
    notes: Array.isArray(payload.notes) ? payload.notes : [],
    degradationSummary,
    exportedVersion: payload.exported_version ?? null,
    exportedExportId: payload.exported_export_id ?? null,
    exportedFileUrl: payload.exported_file_url || "",
    changedShotCount,
    changedShotIds,
    hasChangedShots: changedShotCount > 0,
    hasActiveShotJobs: shots.some((s) => s.hasActiveJob),
    activeExportJob,
    fastRecompose,
    exportConfig:
      payload.export_config && typeof payload.export_config === "object"
        ? payload.export_config
        : {},
  };
}

/**
 * 解析成片版本的缓存复用 / 重渲染镜头计数（兼容顶层镜像与 config_json）。
 */
export function exportRecomposeStats(item) {
  if (!item || typeof item !== "object") {
    return {
      fastRecompose: false,
      reusedCount: 0,
      rerenderedCount: 0,
      hasCounts: false,
      summaryText: "",
    };
  }
  const config = item.config && typeof item.config === "object" ? item.config : {};
  const fastRecompose = Boolean(item.fast_recompose ?? config.fast_recompose);
  const rawReused = item.reused_shot_count ?? config.reused_shot_count;
  const rawRerendered = item.rerendered_shot_count ?? config.rerendered_shot_count;
  const reusedCount = Math.max(0, Number(rawReused) || 0);
  const rerenderedCount = Math.max(0, Number(rawRerendered) || 0);
  const hasCounts = reusedCount > 0 || rerenderedCount > 0;

  let summaryText = "";
  if (fastRecompose) {
    summaryText = `快速重合片 · 复用 ${reusedCount} 镜 / 重渲染 ${rerenderedCount} 镜`;
  } else if (hasCounts) {
    summaryText =
      reusedCount > 0
        ? `复用 ${reusedCount} 镜 / 重渲染 ${rerenderedCount} 镜`
        : `完整渲染 · ${rerenderedCount} 镜`;
  }
  return {
    fastRecompose,
    reusedCount,
    rerenderedCount,
    hasCounts,
    summaryText,
  };
}

/**
 * 音视频播放器状态机（T9 强约束）：
 * onError 发生时**同步**复位 URL、播放态与加载态，同时把可操作中文错误保留在
 * 独立字段上，避免已损坏的 <audio>/<video> 残留在页面形成黑框死 UI。
 */
export function createMediaPlayerState(initialUrl = "") {
  return {
    url: typeof initialUrl === "string" ? initialUrl : "",
    activeId: "",
    loading: false,
    playing: false,
    error: "",
    errorId: "",
  };
}

export function resetMediaPlayerOnError(state, message, errorTargetId = "") {
  const targetId = errorTargetId || state?.activeId || "";
  return {
    ...(state && typeof state === "object" ? state : {}),
    url: "",
    activeId: "",
    loading: false,
    playing: false,
    error: String(message || "媒体加载失败，请重试"),
    errorId: targetId,
  };
}
