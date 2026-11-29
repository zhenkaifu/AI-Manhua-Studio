const BASE = "http://127.0.0.1:8000";
const API = BASE + "/api/v1";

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
  const r = await fetch(API + path, options);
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
    const r = await fetch(BASE + "/generate", {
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

  // 只读解析：该镜头默认会用哪个音色、为什么（角色默认 / 全局默认 / 显式），
  // 供角色档案改过音色后即时刷新提示，不创建任务、不改任何记录。
  voiceResolution: (sid) => req(`/shots/${sid}/voice-resolution`),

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
    const r = await fetch(`${API}/shots/${sid}/voice-preview`, {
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
};
