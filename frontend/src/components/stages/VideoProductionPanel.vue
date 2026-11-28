<script setup>
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue';
import { api } from '../../services/api';

const props = defineProps({ projectId: { type: String, required: true }, episodeId: { type: String, default: '' } });
const emit = defineEmits(['error']);
const data = ref(null);
const loading = ref(false);
const busy = ref(false);
const busyId = ref('');
const error = ref('');
const notice = ref('');
const editorId = ref('');
const drafts = ref({});
const selectedVideos = ref({});
let timer = null;
const DEFAULTS = {
  motion_prompt: 'clearly visible natural body movement, gentle blinking, hair and clothes swaying, preserve the original character, outfit, background and composition, static camera',
  negative_prompt: 'camera movement, zoom, scene change, different character, changed outfit, changed background, distorted face, extra limbs, morphing, flicker, blurry, low quality, frozen frame',
  seed: '', size: '512x288', width: 512, height: 288, duration: 3, fps: 8, steps: 8,
};
const activeCount = computed(() => data.value?.shots.filter(s => s.active_job).length || 0);
const readyCount = computed(() => data.value?.shots.filter(s => s.selected_image).length || 0);
function draft(shot) {
  if (!drafts.value[shot.shot_id]) drafts.value[shot.shot_id] = { ...DEFAULTS, duration: shot.duration || 3 };
  return drafts.value[shot.shot_id];
}
function setSize(shot, event) {
  const [width, height] = event.target.value.split('x').map(Number);
  drafts.value[shot.shot_id].width = width;
  drafts.value[shot.shot_id].height = height;
}
function payload(shot) {
  const d = draft(shot);
  return {
    motion_prompt: d.motion_prompt, negative_prompt: d.negative_prompt,
    seed: d.seed === '' ? null : Number(d.seed), width: d.width, height: d.height,
    duration: Number(d.duration), fps: d.fps, steps: d.steps,
  };
}
async function load(silent = false) {
  if (!props.episodeId) { data.value = null; return; }
  if (!silent) loading.value = true;
  try {
    data.value = await api.episodeVideos(props.episodeId);
    for (const shot of data.value.shots) {
      draft(shot);
      if (shot.videos.length && !selectedVideos.value[shot.shot_id]) selectedVideos.value[shot.shot_id] = shot.videos[0].asset_id;
    }
    error.value = '';
  } catch (e) { error.value = e.message; emit('error', e.message); }
  finally { loading.value = false; }
}
async function generate(shot) {
  busy.value = true; error.value = ''; notice.value = '';
  try {
    await api.generateVideo(shot.shot_id, payload(shot));
    notice.value = `镜头 ${shot.shot_index} 已加入视频队列。`;
    editorId.value = '';
    await load(true);
  } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function generateAll() {
  busy.value = true; error.value = ''; notice.value = '';
  try {
    const first = data.value?.shots[0];
    const params = first ? payload(first) : { ...DEFAULTS, seed: null };
    const result = await api.generateAllVideos(props.episodeId, { ...params, duration: null });
    notice.value = `已排队 ${result.created.length} 个视频任务，跳过 ${result.skipped.length} 个镜头。`;
    await load(true);
  } catch (e) { error.value = e.message; }
  finally { busy.value = false; }
}
async function cancel(shot) {
  busyId.value = shot.active_job.id;
  try { await api.cancelJob(busyId.value); await load(true); }
  catch (e) { error.value = e.message; }
  finally { busyId.value = ''; }
}
function currentVideo(shot) {
  return shot.videos.find(v => v.asset_id === selectedVideos.value[shot.shot_id]) || shot.videos[0];
}
watch(() => props.episodeId, () => { data.value = null; load(); });
onMounted(() => { load(); timer = setInterval(() => { if (activeCount.value) load(true); }, 2000); });
onBeforeUnmount(() => clearInterval(timer));
</script>

<template>
  <section class="video-production">
    <div class="video-heading">
      <div><span>LTX-VIDEO · 2B</span><h3>让定稿分镜动起来</h3><p>以定稿图为首帧生成 MP4。提示词、图片和参数随任务保存，可修改后重新生成。</p></div>
      <button class="btn primary" :disabled="busy || !readyCount || !!activeCount" @click="generateAll">整集排队生成</button>
    </div>
    <div class="video-summary"><span><strong>{{ readyCount }}</strong> / {{ data?.shots.length || 0 }} 个镜头已定稿</span><span>默认 512×288 · 8 Steps · 按各镜头剧本时长生成</span><span v-if="activeCount" class="active">{{ activeCount }} 个视频任务进行中</span></div>
    <p v-if="error" class="error">{{ error }}</p><p v-if="notice" class="video-notice">{{ notice }}</p>
    <div v-if="loading && !data" class="video-empty">正在读取定稿分镜…</div>
    <div v-else-if="data" class="video-list">
      <article v-for="shot in data.shots" :key="shot.shot_id" class="video-shot">
        <div class="shot-source">
          <img v-if="shot.selected_image" :src="api.assetFileUrl(shot.selected_image.asset_id)" :alt="`镜头 ${shot.shot_index} 定稿图`" />
          <div v-else class="missing-image">尚未定稿</div>
          <span>镜头 {{ shot.shot_index }}</span>
        </div>
        <div class="shot-video-main">
          <p>{{ shot.description || '无镜头描述' }}</p>
          <div v-if="shot.active_job" class="video-progress">
            <div><span>{{ shot.active_job.progress_message }}</span><strong>{{ shot.active_job.progress }}%</strong></div>
            <div class="track" role="progressbar" :aria-valuenow="shot.active_job.progress" aria-valuemin="0" aria-valuemax="100"><i :style="{ width: `${shot.active_job.progress}%` }"></i></div>
          </div>
          <template v-else-if="shot.videos.length">
            <video :src="api.assetFileUrl(currentVideo(shot).asset_id)" controls playsinline preload="metadata"></video>
            <div class="video-meta">
              <select v-if="shot.videos.length > 1" v-model="selectedVideos[shot.shot_id]" aria-label="选择视频版本"><option v-for="(video, index) in shot.videos" :key="video.id" :value="video.asset_id">版本 {{ shot.videos.length - index }} · Seed {{ video.seed }}</option></select>
              <span>{{ currentVideo(shot).width }}×{{ currentVideo(shot).height }} · {{ currentVideo(shot).duration || currentVideo(shot).frames / currentVideo(shot).fps }} 秒 · {{ currentVideo(shot).frames }} 帧 · {{ currentVideo(shot).fps }} FPS</span>
              <a :href="api.assetFileUrl(currentVideo(shot).asset_id)" download>下载 MP4</a>
            </div>
          </template>
          <p v-else class="video-placeholder">{{ shot.selected_image ? '还没有视频，设置运动提示词后开始生成。' : '请回到上一步选择最终图片。' }}</p>
          <div v-if="editorId === shot.shot_id" class="motion-editor">
            <label>Motion Prompt<textarea v-model="drafts[shot.shot_id].motion_prompt" rows="3"></textarea></label>
            <label>Negative Prompt<textarea v-model="drafts[shot.shot_id].negative_prompt" rows="2"></textarea></label>
            <div class="video-params">
              <label>Seed<input v-model="drafts[shot.shot_id].seed" placeholder="随机" /></label>
              <label>分辨率<select v-model="drafts[shot.shot_id].size" @change="setSize(shot, $event)"><option value="512x512">512×512</option><option value="512x288">512×288 横版</option></select></label>
              <label>时长（秒）<input v-model="drafts[shot.shot_id].duration" type="number" min="1" max="12" step="0.5" /></label>
              <label>FPS<select v-model="drafts[shot.shot_id].fps"><option :value="8">8</option><option :value="12">12</option></select></label>
              <label>Steps<select v-model="drafts[shot.shot_id].steps"><option :value="8">8</option><option :value="12">12</option><option :value="16">16</option></select></label>
            </div>
          </div>
          <div class="video-actions">
            <button class="btn secondary" :disabled="!shot.selected_image || busy || !!shot.active_job" @click="editorId = editorId === shot.shot_id ? '' : shot.shot_id; draft(shot)">{{ editorId === shot.shot_id ? '收起参数' : 'Motion / 参数' }}</button>
            <button v-if="!shot.active_job" class="btn primary" :disabled="!shot.selected_image || busy" @click="generate(shot)">{{ shot.videos.length ? '重新生成视频' : '生成视频' }}</button>
            <button v-else class="btn danger" :disabled="busyId === shot.active_job.id" @click="cancel(shot)">{{ busyId === shot.active_job.id ? '正在停止…' : '停止生成' }}</button>
          </div>
        </div>
      </article>
    </div>
  </section>
</template>

<style scoped>
.video-production{margin-bottom:22px}.video-heading{display:flex;justify-content:space-between;align-items:center;gap:20px;background:var(--surface);border:1px solid var(--border);border-radius:13px 13px 0 0;padding:22px}.video-heading>div>span{font-size:10px;letter-spacing:1.2px;color:var(--accent);font-weight:700}.video-heading h3{font-size:20px;margin:5px 0 6px}.video-heading p{font-size:12px;color:var(--text-secondary);margin:0;line-height:1.6}.video-summary{display:flex;gap:20px;align-items:center;padding:11px 22px;background:var(--accent-soft);color:var(--text-secondary);font-size:11px;border:1px solid #dfe3fa;border-top:0}.video-summary strong{color:var(--accent)}.video-summary .active{margin-left:auto;color:var(--accent)}.video-notice{padding:10px 14px;background:#edf8f2;color:#236a47;border-radius:8px;font-size:12px}.video-list{display:flex;flex-direction:column;gap:12px;margin-top:14px}.video-shot{display:grid;grid-template-columns:210px minmax(0,1fr);gap:18px;padding:16px;background:var(--surface);border:1px solid var(--border);border-radius:12px}.shot-source{position:relative;align-self:start}.shot-source img,.missing-image{display:block;width:100%;aspect-ratio:16/10;object-fit:cover;background:#eef1f5;border-radius:8px}.shot-source>span{position:absolute;left:8px;top:8px;background:rgba(24,29,42,.82);color:#fff;padding:3px 8px;border-radius:5px;font-size:10px}.missing-image{display:grid;place-items:center;color:var(--text-tertiary);font-size:12px}.shot-video-main>p:first-child{font-size:12px;color:var(--text-secondary);margin:0 0 10px;line-height:1.6}.shot-video-main video{display:block;width:100%;max-height:330px;background:#151923;border-radius:8px}.video-meta{display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:7px;color:var(--text-secondary);font-size:10px}.video-meta select{max-width:190px;min-height:30px;font-size:10px}.video-meta a{margin-left:auto;color:var(--accent);font-size:11px}.video-placeholder{color:var(--text-tertiary);font-size:12px}.video-actions{display:flex;justify-content:flex-end;gap:8px;margin-top:12px}.video-actions .btn{font-size:11px;padding:8px 12px}.btn.danger{background:#fff0ef;color:#a23b35;border:1px solid #f0d0cc}.video-progress>div:first-child{display:flex;justify-content:space-between;font-size:11px;color:var(--text-secondary);margin-bottom:7px}.video-progress strong{color:var(--accent)}.track{height:6px;border-radius:99px;background:#e7eaf0;overflow:hidden}.track i{display:block;height:100%;background:var(--accent);transition:width .2s}.motion-editor{padding:12px;background:var(--page);border-radius:9px}.motion-editor>label{display:block;font-size:11px;color:var(--text-secondary);margin-bottom:10px}.motion-editor textarea{width:100%;margin-top:5px;font-size:12px;line-height:1.5}.video-params{display:grid;grid-template-columns:repeat(3,1fr);gap:9px}.video-params label{font-size:10px;color:var(--text-secondary)}.video-params input,.video-params select{width:100%;margin-top:4px;min-height:34px;font-size:11px}.video-empty{padding:40px;text-align:center;color:var(--text-secondary)}
@media(max-width:700px){.video-heading{align-items:flex-start;flex-direction:column}.video-heading .btn{width:100%}.video-summary{flex-wrap:wrap;gap:8px 14px}.video-summary .active{margin-left:0}.video-shot{grid-template-columns:1fr}.shot-source{max-width:320px}.video-params{grid-template-columns:repeat(2,1fr)}.video-meta a{margin-left:0}}
</style>
