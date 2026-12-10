// 后端根地址。默认本机 FastAPI（main.py 监听 127.0.0.1:8000）。
// 允许用构建期环境变量覆盖，避免云端部署 / 换端口时只能改源码：
//   VITE_API_BASE_URL=https://api.example.com npm run build
// 注意：改这里只改「请求地址」，后端 CORS 白名单仍需放行前端 origin，
// 否则浏览器依旧只会抛 TypeError: Failed to fetch（见 main.py 的 CORS 注释）。
const BASE = (
  import.meta.env?.VITE_API_BASE_URL || "http://127.0.0.1:8000"
).replace(/\/+$/, "");
const API = BASE + "/api/v1";

// fetch 在网络层失败（后端未启动、端口不对、被 CORS 拦下）时只会抛
// ``TypeError: Failed to fetch``，浏览器为安全起见不给出真实原因。
// 原样透出会让用户只看到这句英文、误以为「后端没启动」——而实际常见原因
// 是前端跑在 5174 等非白名单端口上被 CORS 拦掉。这里统一换成可操作的中文
// 提示，并把真正请求的地址带出来，便于自查端口 / CORS 配置。
const NETWORK_ERROR_HINT = `无法连接到后端 ${BASE}。请确认后端服务已启动，且该地址的 CORS 已放行当前前端地址。`;

function toNetworkError(err) {
  // 只改写网络层失败；HTTP 4xx/5xx 已由 req() 转成带 detail 的业务错误。
  if (err instanceof TypeError) {
    const wrapped = new Error(NETWORK_ERROR_HINT);
    // 打标记供 UI 区分「连不上后端」与「后端返回的业务错误」：
    // 前者文案已自带完整指引，界面不要再追加「请确认后端服务已启动」造成重复
    // 或把业务错误误标成连不上。
    wrapped.isNetworkError = true;
    return wrapped;
  }
  return err;
}

/** 统一包装 fetch：网络层异常转中文可操作提示，不吞掉原始错误类型。 */
async function safeFetch(url, options) {
  try {
    return await fetch(url, options);
  } catch (err) {
    throw toNetworkError(err);
  }
}

// 后端把声音名以 UTF-8 hex 放进响应头（HTTP 头不支持裸非 ASCII）
function decodeVoiceHeader(value) {
  if (!value) return "";
  try {
    const bytes = new Uint8Array(value.match(/.{1,2}/g).map((b) => parseInt(b, 16)));
    return new TextDecoder("utf-8").decode(bytes);
  } catch {
    return value;
  }
}

async function req(path, options = {}) {
  const r = await safeFetch(API + path, options);
  if (!r.ok) {
    let msg = r.statusText;
    try {
      const d = await r.json();
      msg = typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail);
    } catch {}
    throw new Error(msg);
  }
  return r.json();
}

const json = (method, path, body) =>
  req(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });

export const api = {
  // Phase 1：小说生成剧本（不在 /api/v1 下）
  async generate(novel) {
    const r = await safeFetch(BASE + "/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ novel }),
    });
    const d = await r.json();
    if (!r.ok)
      throw new Error(
        typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail)
      );
    return d;
  },

  // Projects
  listProjects: () => req("/projects"),
  createProject: (data) => json("POST", "/projects", data),
  updateProject: (id, data) => json("PUT", `/projects/${id}`, data),
  deleteProject: (id) => req(`/projects/${id}`, { method: "DELETE" }),

  // Characters
  listCharacters: (pid) => req(`/projects/${pid}/characters`),
  createCharacter: (pid, data) => json("POST", `/projects/${pid}/characters`, data),
  updateCharacter: (id, data) => json("PUT", `/characters/${id}`, data),
  deleteCharacter: (id) => req(`/characters/${id}`, { method: "DELETE" }),
  uploadCharacterRef: (id, file) => {
    const fd = new FormData();
    fd.append("file", file);
    return req(`/characters/${id}/reference-image`, { method: "POST", body: fd });
  },

  // Scenes
  listScenes: (pid) => req(`/projects/${pid}/scenes`),
  createScene: (pid, data) => json("POST", `/projects/${pid}/scenes`, data),
  updateScene: (id, data) => json("PUT", `/scenes/${id}`, data),
  deleteScene: (id) => req(`/scenes/${id}`, { method: "DELETE" }),
  uploadSceneRef: (id, file) => {
    const fd = new FormData();
    fd.append("file", file);
    return req(`/scenes/${id}/reference-image`, { method: "POST", body: fd });
  },

  // Assets
  listAssets: (pid) => req(`/projects/${pid}/assets`),
  deleteAsset: (id) => req(`/assets/${id}`, { method: "DELETE" }),
  assetFileUrl: (id) => `${API}/assets/${id}/file`,
  // BGM 音频素材（整集导出用）：上传返回 AudioAssetOut
  // {id,asset_type,mime_type,file_path,file_size,is_audio,created_at}
  listAudioAssets: (pid) => req(`/projects/${pid}/audio-assets`),
  uploadAudioAsset: (pid, file) => {
    const fd = new FormData();
    fd.append("file", file);
    return req(`/projects/${pid}/audio-assets`, { method: "POST", body: fd });
  },
  // BGM 试听：音频素材同样经 /assets/{id}/file 提供文件，避免再开一条重复路由
  audioFileUrl: (aid) => `${API}/assets/${aid}/file`,

  // Extraction
  extract: (pid, novel) => json("POST", `/projects/${pid}/extract`, { novel }),
  confirmExtraction: (id, draft) =>
    json("POST", `/extractions/${id}/confirm`, { draft }),

  // Episodes & Entity Linking（Phase 2.5）
  listEpisodes: (pid) => req(`/projects/${pid}/episodes`),
  getEpisode: (id) => req(`/episodes/${id}`),
  generateEpisode: (pid, novel) =>
    json("POST", `/projects/${pid}/episodes/generate`, { novel }),
  linkEntities: (eid) => req(`/episodes/${eid}/link-entities`, { method: "POST" }),
  episodeLinks: (eid) => req(`/episodes/${eid}/entity-links`),
  setShotLinks: (sid, links) => json("PUT", `/shots/${sid}/entity-links`, { links }),
  getShotLinks: (sid) => req(`/shots/${sid}/entity-links`),
  resolveEntity: (sid, data) => json("POST", `/shots/${sid}/resolve-entity`, data),
  generationContext: (sid) => req(`/shots/${sid}/generation-context`),

  // Image Generation（Stage 3）
  imageModels: () => req("/image-models"),
  generateShot: (sid, data = { variations: 2 }) =>
    json("POST", `/shots/${sid}/generate`, data),
  generateAll: (eid, data = { variations: 1 }) =>
    json("POST", `/episodes/${eid}/generate-all`, data),
  generateCharacter: (id, data = {}) => json("POST", `/characters/${id}/generate`, data),
  generateScene: (id, data = {}) => json("POST", `/scenes/${id}/generate`, data),
  listProps: (pid) => req(`/projects/${pid}/props`),
  createProp: (pid, data) => json("POST", `/projects/${pid}/props`, data),
  updateProp: (id, data) => json("PUT", `/props/${id}`, data),
  deleteProp: (id) => req(`/props/${id}`, { method: "DELETE" }),
  generateProp: (id, data = {}) => json("POST", `/props/${id}/generate`, data),
  extractAssetsFromScripts: (pid) => req(`/projects/${pid}/assets/extract-from-scripts`, { method: "POST" }),
  missingAssetReport: (pid, episodeId) => req(`/projects/${pid}/assets/missing-report${episodeId ? `?episode_id=${episodeId}` : ""}`),
  generateMissingAssets: (pid, data) => json("POST", `/projects/${pid}/assets/generate-missing`, data || {}),
  gallery: (eid) => req(`/episodes/${eid}/gallery`),
  listJobs: (pid, status) =>
    req(`/projects/${pid}/generation-jobs${status ? `?status=${status}` : ""}`),
  cancelJob: (jid) => req(`/generation-jobs/${jid}/cancel`, { method: "POST" }),
  retryJob: (jid) => req(`/generation-jobs/${jid}/retry`, { method: "POST" }),
  selectImage: (iid) => req(`/shot-images/${iid}/select`, { method: "POST" }),

  // Sprint 6.5：Prompt 编辑与重新生成
  getShotPrompt: (sid) => req(`/shots/${sid}/prompt`),
  saveShotPrompt: (sid, data) => json("PUT", `/shots/${sid}/prompt`, data),
  regenerateShot: (sid, data) => json("POST", `/shots/${sid}/regenerate`, data),

  // Voice Generation（P1 · Edge-TTS）
  voiceVoices: (localePrefix = "zh-") =>
    req(`/voice-voices?locale_prefix=${encodeURIComponent(localePrefix)}`),
  voiceConfig: () => req("/voice-config"),
  shotVoices: (sid) => req(`/shots/${sid}/voices`),
  episodeVoices: (eid) => req(`/episodes/${eid}/voices`),
  generateVoice: (sid, data = {}) => json("POST", `/shots/${sid}/generate-voice`, data),
  regenerateVoice: (sid, data = {}) => json("POST", `/shots/${sid}/regenerate-voice`, data),
  generateEpisodeVoices: (eid, data = {}) =>
    json("POST", `/episodes/${eid}/generate-voices`, data),
  selectVoice: (vid) => req(`/voices/${vid}/select`, { method: "POST" }),
  cancelVoiceJob: (jid) => req(`/voice-jobs/${jid}/cancel`, { method: "POST" }),
  retryVoiceJob: (jid) => req(`/voice-jobs/${jid}/retry`, { method: "POST" }),
  voiceFileUrl: (vid) => `${API}/voices/${vid}/file`,

  // T6：导出前缺配音体检 + 一键补配 + 单镜合音预览
  //   /episodes/{id}/voices/missing → {count, unmeasured_count, shots[], notice,
  //                                    fill_url, fill_available, voiced_shot_count, ...}
  //   /episodes/{id}/voices/fill-missing → {requested_count, filled_count,
  //                                    skipped_count, failed_count, filled/skipped/failed}
  // 两个接口都只做转达：前端不自行推断「谁缺配音」，也不伪造补配进度。
  missingVoices: (eid) => req(`/episodes/${eid}/voices/missing`),
  fillMissingVoices: (eid) =>
    req(`/episodes/${eid}/voices/fill-missing`, { method: "POST" }),
  //   /shots/{id}/mix-info → {ready, preview_url, reasons[], notice, has_dialogue,
  //                           voice_version, voice_duration, video_duration,
  //                           fill_url, cpu_only, notice_about_gpu}
  // ready=false 时 reasons 就是「为什么不能试听」，前端据此渲染原因而不是死按钮。
  mixInfo: (sid) => req(`/shots/${sid}/mix-info`),
  // 合音预览是一次性临时 MP4（纯 CPU 混流，不占显存），只做播放、不产生任何版本。
  mixPreviewUrl: (sid) => `${API}/shots/${sid}/mix-preview`,

  // 只读解析：该镜头默认会用哪个音色、为什么（角色默认 / 全局默认 / 显式），
  // 供角色档案改过音色后即时刷新提示，不创建任务、不改任何记录。
  voiceResolution: (sid) => req(`/shots/${sid}/voice-resolution`),

  // T18 · 分镜配音面板：逐行音频行与音效
  // ---------------------------------------------------------------------
  // /shots/{id}/sfx-resolution → 该镜 sfx_tags 在项目音效库里的命中结果：
  //   {shot_id, shot_index, tags[], items[{tag,status,asset_id,file_path,
  //    mime_type,file_size,message}], resolved_count, missing_count,
  //    file_missing_count, not_audio_count, unresolved_count, ok, notes, cache_key}
  // 只读解析，不改任何记录；空音效库时全部显式 missing，不报错。
  getShotSfxResolution: (sid, projectId = "") => {
    const qs = projectId ? `?project_id=${encodeURIComponent(projectId)}` : "";
    return req(`/shots/${sid}/sfx-resolution${qs}`);
  },
  // 项目音效库（asset_type="sfx" 的音频素材，含服务端解析出的 tags[]），
  // 供面板「从音效库添加标签」弹层与逐个试听。
  listSfxAssets: (pid) => req(`/projects/${pid}/sfx-assets`),
  // 上传音效素材 → POST /projects/{pid}/sfx-assets（multipart：文件字段名 file，
  // 标签字段名 tags，逗号分隔的小写英文短标签）。
  //
  // 为什么放在这里而不是让用户照着 curl 命令手敲：上一轮面板把「去上传音效」
  // 降级成 `curl -F ... http://localhost:8000/...` 的手册提示（前端硬编码
  // localhost:8000），既违反「前端不得硬编码地址」，也等于让按钮变成死路。
  // 现在改为真实上传入口。
  //
  // 注意：**绝不手写 Content-Type**。multipart 的 boundary 必须由浏览器根据
  // FormData 自动生成，手写只会让后端解析失败（返回 422）。
  uploadSfxAsset: async (pid, file, tags = []) => {
    const form = new FormData();
    form.append("file", file);
    const tagList = (Array.isArray(tags) ? tags : [tags])
      .map((tag) => String(tag ?? "").trim())
      .filter(Boolean);
    form.append("tags", tagList.join(","));
    const r = await safeFetch(`${API}/projects/${pid}/sfx-assets`, {
      method: "POST",
      body: form,
    });
    if (!r.ok) {
      let msg = r.statusText;
      try {
        const d = await r.json();
        msg = typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail);
      } catch {}
      throw new Error(msg);
    }
    return r.json();
  },
  // 提交逐行音频行与音效标签 —— **单镜原地更新**。
  //
  // T18 根因修复：后端 PUT /shots/{id}/production 的白名单此前不含 lines / sfx，
  // 前端只能绕道 POST /projects/{pid}/episodes/import 落库；那个接口每次都新建
  // 一整集（新 Episode + 全新 Shot id），旧 shotId 重拉立即回滚，库内还会堆积
  // 垃圾剧集。现在后端白名单补齐，这里改为原地更新同一个镜头：
  //   * 不新增任何 Episode / Shot 记录，shot id 不变；
  //   * 只提交本次真正改动的字段（lines / sfx / dialogue 任一可为 undefined），
  //     后端把 null/缺省视为「不改该字段」，绝不会因只改音效而清空台词。
  updateShotAudioLines: (shotId, payload = {}) => {
    const body = {};
    if (payload.lines !== undefined) body.lines = Array.isArray(payload.lines) ? payload.lines : [];
    if (payload.sfx !== undefined) body.sfx = Array.isArray(payload.sfx) ? payload.sfx : [];
    if (payload.dialogue !== undefined) body.dialogue = String(payload.dialogue ?? "");
    return json("PUT", `/shots/${shotId}/production`, body);
  },

  // 整集配音总览（配音工作台的数据源）：
  //   {episode_id,title,default_voice,shots[],selected_total_duration,
  //    voiced_count,needs_sync_count,suggested_total_duration,
  //    shot_total_duration,episode_total_duration, voice_tail_padding,timing_tolerance}
  // 逐镜：shot_id/shot_index/duration/dialogue/has_dialogue/recommended_voice/
  //   recommended_voice_source/character_name/voices[]/selected_voice_id/
  //   active_job/last_job/timing{shot_duration,voice_fell_back,voice_is_selected}/
  //   voice_duration/suggested_duration/suggested_shot_duration/duration_delta/needs_sync
  // 前端逐镜音色下拉的默认值 = recommended_voice（角色档案 → 全局默认），
  // 只有作者显式点选才改成别的音色，绝不整集强套同一个声音。

  // 配音时长 ↔ 镜头时长同步（T1 后端接口）
  //   shotVoiceTiming → {shot_duration, voice_duration, suggested_duration,
  //                      suggested_shot_duration, duration_delta, needs_sync,
  //                      voice_is_selected, voice_fell_back, notice, ...}
  // 所有时长都是 ffprobe 实测；没有配音 / 探测失败时为 null，前端显示「时长未知」。
  shotVoiceTiming: (sid) => req(`/shots/${sid}/voice-timing`),
  episodeVoiceTiming: (eid) => req(`/episodes/${eid}/voice-timing`),
  // apply=false（默认）只预览「将会改成多少」，apply=true 才真正写回 Shot.duration
  syncShotVoiceDuration: (sid, apply = false) =>
    req(`/shots/${sid}/voice-duration/sync?apply=${apply ? "true" : "false"}`, {
      method: "POST",
    }),
  syncEpisodeVoiceDurations: (eid, apply = false) =>
    req(`/episodes/${eid}/voice-duration/sync?apply=${apply ? "true" : "false"}`, {
      method: "POST",
    }),

  /** 任务是否仍可观察（排队 / 运行）。前端据此决定是否轮询，不推测进度。 */
  isJobActive: (job) => !!job && ["pending", "running"].includes(job.status),

  // 试听：返回 Blob URL（短音频、不落库）。失败时抛出后端的中文 detail。
  async previewVoice(sid, data = {}) {
    const r = await safeFetch(`${API}/shots/${sid}/voice-preview`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    if (!r.ok) {
      let msg = r.statusText;
      try {
        const d = await r.json();
        msg = typeof d.detail === "string" ? d.detail : JSON.stringify(d.detail);
      } catch {}
      throw new Error(msg);
    }
    const blob = await r.blob();
    return { url: URL.createObjectURL(blob), voice: decodeVoiceHeader(r.headers.get("X-Voice-Name")) };
  },

  // Video Generation（Stage 8）
  //   shots[]: shot_id/shot_index/description/duration/dialogue/selected_image/
  //     active_job/last_job/videos[]/voice_status/voice_id/voice_version/
  //     voice_duration/voice_notice/suggested_duration/suggested_shot_duration/
  //     needs_duration_sync/duration_sync_notice/duration_source
  // duration_source 是真实枚举 voice|script|missing（任务快照同口径），
  // 前端只做翻译，不自行推断「会不会跟着配音走」。
  episodeVideos: (eid) => req(`/episodes/${eid}/videos`),
  generateVideo: (sid, data) => json("POST", `/shots/${sid}/generate-video`, data),
  generateAllVideos: (eid, data) => json("POST", `/episodes/${eid}/generate-videos`, data),
  // 点击「生成视频」前的只读配音体检：不建任务、不改任何记录。
  // 返回 {status, has_dialogue, voice_duration, suggested_duration, notice, blocking, ...}
  videoVoiceCheck: (sid) => req(`/shots/${sid}/video-voice-check`),

  // Episode Export（P2 · FFmpeg 整集合成与导出）
  // 字段严格对齐后端 episode_export_service：
  //   job       → {id,status,progress,progress_message,error_message,export_id,export_version}
  //   preflight → {ready,missing[],notes[],total_duration,ffmpeg{available,detail}}
  //   export    → {id,version,file_size,duration,width,height,fps,subtitle_mode,notes,file_url,subtitle_url}
  exportConfig: () => req("/export-config"),
  // preflight 现在还会返回 bgm: {asset_id, ok, detail, mime_type, file_size}
  exportPreflight: (eid, preferVideo = true, bgmAssetId = "") => {
    const params = new URLSearchParams({ prefer_video: preferVideo ? "true" : "false" });
    if (bgmAssetId) params.set("bgm_asset_id", bgmAssetId);
    return req(`/episodes/${eid}/export/preflight?${params.toString()}`);
  },
  createExport: (eid, data = {}) => json("POST", `/episodes/${eid}/export`, data),
  listExports: (eid) => req(`/episodes/${eid}/exports`),
  exportJob: (jid) => req(`/episode-export-jobs/${jid}`),
  cancelExportJob: (jid) =>
    req(`/episode-export-jobs/${jid}/cancel`, { method: "POST" }),
  retryExportJob: (jid) =>
    req(`/episode-export-jobs/${jid}/retry`, { method: "POST" }),
  getExport: (xid) => req(`/episode-exports/${xid}`),
  exportFileUrl: (xid) => `${API}/episode-exports/${xid}/file`,
  exportSubtitleUrl: (xid) => `${API}/episode-exports/${xid}/subtitle`,

  // T5/T9：成片时间轴逐镜明细、单镜局部返工与快速重合片
  // 后端时间轴下发的 image_url / video_url / voice_url / exported_file_url 为根相对路径
  // （/api/v1/...）；本仓库 Vite 未配 /api 代理，媒体标签必须经 resolveMediaUrl 补全后端根地址。
  resolveMediaUrl: (url) => {
    if (!url || typeof url !== "string") return "";
    const trimmed = url.trim();
    if (!trimmed) return "";
    if (/^(https?:|blob:|data:)/i.test(trimmed)) return trimmed;
    return trimmed.startsWith("/") ? `${BASE}${trimmed}` : `${BASE}/${trimmed}`;
  },
  episodeTimeline: (eid, preferVideo = true) => {
    const params = new URLSearchParams({
      prefer_video: preferVideo ? "true" : "false",
    });
    return req(`/episodes/${eid}/timeline?${params.toString()}`);
  },
  fastRecompose: (eid, data = {}) =>
    json("POST", `/episodes/${eid}/fast-recompose`, data || {}),
  reworkShot: (sid, data) => json("POST", `/shots/${sid}/rework`, data),

  // Production Management System
  dashboard: () => req("/dashboard"),
  workflow: (pid) => req(`/projects/${pid}/workflow`),
  stage: (pid, stage, episodeId) => req(`/projects/${pid}/workflow/${stage}${episodeId ? `?episode_id=${episodeId}` : ""}`),
  saveStage: (pid, stage, content, episodeId) => json("PUT", `/projects/${pid}/workflow/${stage}${episodeId ? `?episode_id=${episodeId}` : ""}`, content),
  generateStage: (pid, stage, episodeId) => req(`/projects/${pid}/workflow/${stage}/generate${episodeId ? `?episode_id=${episodeId}` : ""}`, { method: "POST" }),
  reviewStage: (pid, stage, episodeId) => req(`/projects/${pid}/workflow/${stage}/review${episodeId ? `?episode_id=${episodeId}` : ""}`, { method: "POST" }),
  approveStage: (pid, stage, episodeId) => req(`/projects/${pid}/workflow/${stage}/approve${episodeId ? `?episode_id=${episodeId}` : ""}`, { method: "POST" }),
  rejectStage: (pid, stage, episodeId) => req(`/projects/${pid}/workflow/${stage}/reject${episodeId ? `?episode_id=${episodeId}` : ""}`, { method: "POST" }),
  resumeProject: (pid, stage, episodeId) => json("POST", `/projects/${pid}/resume`, { stage, episode_id: episodeId || null }),
  importNovel: (pid, name, text) => json("POST", `/projects/${pid}/novel`, { name, text }),
  uploadNovel: (pid, file) => {
    const fd = new FormData(); fd.append("file", file);
    return req(`/projects/${pid}/novel/import`, { method: "POST", body: fd });
  },
  uploadStoryBible: (pid, file) => {
    const fd = new FormData(); fd.append("file", file);
    return req(`/projects/${pid}/story-bible/import`, { method: "POST", body: fd });
  },
  uploadMajorEvents: (pid, file) => {
    const fd = new FormData(); fd.append("file", file);
    return req(`/projects/${pid}/episode-plan/import`, { method: "POST", body: fd });
  },
  aiRevisePlan: (pid, data) => json("POST", `/projects/${pid}/workflow/2/ai-revise`, data),
  revisions: (stateId) => req(`/production-states/${stateId}/revisions`),
  updateShotProduction: (sid, data) => json("PUT", `/shots/${sid}/production`, data),
  duplicateShot: (sid) => req(`/shots/${sid}/duplicate`, { method: "POST" }),
  reorderShots: (eid, ids) => json("PUT", `/episodes/${eid}/shots/reorder`, ids),
  storyboardQuality: (eid) => req(`/episodes/${eid}/storyboard-quality`),
  readiness: (eid) => req(`/episodes/${eid}/readiness`),
  productionPackage: (eid) => req(`/episodes/${eid}/production-package`),
  productionPackageUrl: (eid) => `${API}/episodes/${eid}/production-package/download`,

  // Profiles & Preflight（T4 · 算力档位与启动前环境体检）
  //   /profiles  → {profiles[], default_profile, configured_profile, profile_configuration_valid}
  //   /preflight → {profile_id, profile_label, overall_status, ready, checked_at,
  //                 profile_summary, checks[], counts{ok, warn, error}}
  profiles: () => req("/profiles"),
  preflight: (profileId = "", checkLlmNetwork = true) => {
    const params = new URLSearchParams();
    if (profileId) params.set("profile_id", profileId);
    params.set("check_llm_network", checkLlmNetwork ? "true" : "false");
    return req(`/preflight?${params.toString()}`);
  },

  // Autopilot（T7/T8 · 小说直出一键制作全自动编排）
  startAutopilot: (data) => json("POST", "/autopilot/start", data),
  uploadAutopilot: (file, fields = {}) => {
    const fd = new FormData();
    fd.append("file", file);
    for (const key of [
      "project_name",
      "novel_name",
      "project_id",
      "episode_id",
      "visual_style",
      "profile_id",
    ]) {
      const value = fields?.[key];
      if (value !== undefined && value !== null && String(value).trim() !== "") {
        fd.append(key, String(value));
      }
    }
    return req("/autopilot/upload", { method: "POST", body: fd });
  },
  listAutopilotRuns: ({ projectId = "", status = "", limit = 50 } = {}) => {
    const params = new URLSearchParams();
    if (projectId) params.set("project_id", projectId);
    if (status) params.set("status", status);
    if (limit) params.set("limit", String(limit));
    const qs = params.toString();
    return req(`/autopilot/runs${qs ? `?${qs}` : ""}`);
  },
  getAutopilotRun: (runId) => req(`/autopilot/runs/${runId}`),
  cancelAutopilotRun: (runId) =>
    req(`/autopilot/runs/${runId}/cancel`, { method: "POST" }),
  resumeAutopilotRun: (runId) =>
    req(`/autopilot/runs/${runId}/resume`, { method: "POST" }),
  startNextEpisodeAutopilot: (projectId, data = {}) =>
    json("POST", `/projects/${projectId}/autopilot/next-episode`, data),
  isAutopilotActive: (run) => !!run && ["pending", "running"].includes(run.status),
};
