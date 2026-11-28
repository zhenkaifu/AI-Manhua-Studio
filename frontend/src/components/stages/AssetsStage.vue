<script setup>
import { computed, onBeforeUnmount, onMounted, ref } from 'vue';
import { api } from '../../services/api';
import CharactersView from '../../views/CharactersView.vue';
import ScenesView from '../../views/ScenesView.vue';
import SvgIcon from '../SvgIcon.vue';
import ImageModelSelector from '../ImageModelSelector.vue';
import { selectedImageModel } from '../../composables/imageModel';
const props = defineProps({ projectId: String, state: Object });
const emit = defineEmits(['refresh', 'error']);
const STYLE_OPTIONS = [
  { value: 'Chinese 2.5D Donghua', label: '2.5D 国漫', hint: '立体细腻，电影感光影' },
  { value: 'Chinese 2D Anime', label: '2D 国漫', hint: '手绘线稿，赛璐璐上色' },
  { value: 'Cinematic Fantasy Animation', label: '电影感幻想动画', hint: '厚重氛围，戏剧性照明' },
  { value: 'Modern Manhua Flat Color', label: '现代平涂漫画', hint: '清晰轮廓，平涂色块' },
  { value: 'Chinese Ink Wash', label: '东方水墨', hint: '水墨笔触，矿物色彩' },
];
const tab = ref('characters'); const checking = ref(false); const extracting = ref(false); const generating = ref(false); const quality = ref(null); const notice = ref(''); const propsList = ref([]); const jobs = ref([]); const busyId = ref('');
const report = ref(null); const reportLoading = ref(false); const scopeEpisode = ref(''); const selected = ref(new Set());
const KIND_LABELS = { character: '角色', scene: '核心场景', prop: '关键道具' };
const project = ref(null); const visualStyle = ref('Chinese 2.5D Donghua'); const savingStyle = ref(false);
let timer = null;
const deferredBackgrounds = computed(() => props.state?.content?.last_extraction?.deferred_backgrounds || []);
const activeStyle = computed(() => STYLE_OPTIONS.find(s => s.value === visualStyle.value) || STYLE_OPTIONS[0]);
const missingGroups = computed(() => {
  if (!report.value) return [];
  const groups = {};
  for (const item of report.value.missing) (groups[item.kind] ||= []).push(item);
  return Object.entries(groups).map(([kind, items]) => ({ kind, label: KIND_LABELS[kind] || kind, items }));
});
const readySummary = computed(() => {
  if (!report.value) return '';
  const parts = Object.entries(KIND_LABELS).map(([kind, label]) => {
    const c = report.value.counts[kind] || { ready: 0, total: 0 };
    return `${label} ${c.ready}/${c.total}`;
  });
  return parts.join(' · ');
});
async function loadProps() { try { const [propData, jobData] = await Promise.all([api.listProps(props.projectId), api.listJobs(props.projectId)]); propsList.value = propData; jobs.value = jobData.filter(j => j.target_type === 'prop'); } catch {} }
function jobFor(id) { return jobs.value.find(j => j.target_id === id && ['pending', 'running'].includes(j.status)); }
async function saveStyle() { savingStyle.value = true; try { project.value = await api.updateProject(props.projectId, { visual_style: visualStyle.value }); notice.value = `项目视觉风格已统一为「${activeStyle.value.label}」，之后新建的角色、场景、道具和分镜图片都会使用它。`; } catch(e) { emit('error', e.message); } finally { savingStyle.value = false; } }
async function check() { checking.value = true; try { quality.value = await api.reviewStage(props.projectId, 5); } catch(e) { emit('error', e.message); } finally { checking.value = false; } }
async function extract() { extracting.value = true; notice.value = ''; try { const result = await api.extractAssetsFromScripts(props.projectId); const created = result.content.last_extraction.created; const deferred = result.content.last_extraction.deferred_backgrounds?.length || 0; notice.value = `新增 ${created.characters} 个角色、${created.scenes} 个核心场景、${created.props} 个关键道具；${deferred} 类临时背景留给分镜生成。已有档案未覆盖。`; emit('refresh'); } catch(e) { emit('error', e.message); } finally { extracting.value = false; } }
async function generateMissing() { report.value = null; scopeEpisode.value = ''; await loadReport(); }
async function loadReport() {
  reportLoading.value = true;
  try {
    report.value = await api.missingAssetReport(props.projectId, scopeEpisode.value || null);
    selected.value = new Set(report.value.missing.map(item => item.id));
  } catch (e) { emit('error', e.message); report.value = null; }
  finally { reportLoading.value = false; }
}
function toggleSelect(id) { const next = new Set(selected.value); if (next.has(id)) next.delete(id); else next.add(id); selected.value = next; }
function selectAll(flag) { selected.value = flag && report.value ? new Set(report.value.missing.map(item => item.id)) : new Set(); }
function episodeLabel(item) {
  if (!item.episodes?.length) return '未匹配到已审批剧本（可能为手动添加）';
  return item.episodes.map(u => `第 ${u.episode_number} 集《${u.episode_title}》`).join('、');
}
async function confirmGenerate() {
  if (!selected.value.size) return;
  generating.value = true;
  try {
    const result = await api.generateMissingAssets(props.projectId, { episode_id: scopeEpisode.value || undefined, target_ids: [...selected.value], model_name: selectedImageModel.value });
    notice.value = result.message; report.value = null; await loadProps();
  } catch (e) { emit('error', e.message); }
  finally { generating.value = false; }
}
async function addProp() { try { await api.createProp(props.projectId, { name: '新道具', description: '', narrative_significance: '', visual_prompt: '' }); tab.value = 'props'; await loadProps(); } catch(e) { emit('error', e.message); } }
async function updateProp(prop) { try { await api.updateProp(prop.id, { name: prop.name, description: prop.description, narrative_significance: prop.narrative_significance, visual_prompt: prop.visual_prompt }); } catch(e) { emit('error', e.message); } }
async function removeProp(prop) { if (!window.confirm(`删除道具「${prop.name}」？已生成图片仍保留在资产库。`)) return; await api.deleteProp(prop.id); await loadProps(); }
async function generateProp(prop) { busyId.value = prop.id; try { await api.generateProp(prop.id, { model_name: selectedImageModel.value }); notice.value = `「${prop.name}」已按项目风格加入图片生成队列。`; await loadProps(); } catch(e) { emit('error', e.message); } finally { busyId.value = ''; } }
async function cancelJob(job) { busyId.value = job.id; try { await api.cancelJob(job.id); notice.value = `已停止「${job.target_name || '图片'}」生成任务。`; await loadProps(); } catch(e) { emit('error', e.message); } finally { busyId.value = ''; } }
async function save() { return await api.saveStage(props.projectId, 5, { ...props.state.content }); }
onMounted(async () => { loadProps(); try { project.value = await api.listProjects().then(rows => rows.find(p => p.id === props.projectId)); if (project.value) visualStyle.value = project.value.visual_style; } catch {} timer = setInterval(loadProps, 2500); });
onBeforeUnmount(() => clearInterval(timer));
defineExpose({ save });
</script>

<template>
  <div class="assets-stage">
    <section class="style-panel">
      <div class="style-copy"><span class="section-label">PROJECT LOOK</span><strong>项目统一视觉风格</strong><p>所有角色、场景、道具与分镜共用同一风格。修改只影响之后新生成的图片，不会覆盖已有参考图。</p></div>
      <div class="style-controls"><div class="style-control"><label><span>当前风格</span><select v-model="visualStyle" @change="saveStyle" :disabled="savingStyle"><option v-for="style in STYLE_OPTIONS" :key="style.value" :value="style.value">{{ style.label }}</option></select></label><span>{{ savingStyle ? '正在保存…' : activeStyle.hint }}</span></div><ImageModelSelector /></div>
    </section>
    <div class="script-assets-actions"><div><strong>只建立需要统一的关键资产</strong><span>AI 会保留主要角色、核心场景和关键道具；一次性背景直接写入分镜画面，不额外生成参考图。生成图片前会先列出缺失清单和所属集，由你确认后再进队列。</span></div><div><button class="btn secondary" :disabled="extracting || generating || reportLoading" @click="extract"><SvgIcon name="spark" :size="16" />{{ extracting ? '正在分析重要度…' : '从已审批剧本提取资产' }}</button><button class="btn primary" :disabled="generating || extracting || reportLoading" @click="generateMissing"><SvgIcon name="image" :size="16" />{{ reportLoading ? '正在盘点资产…' : generating ? '正在加入队列…' : '生成关键资产缺失图片' }}</button></div></div>
    <div v-if="notice" class="notice-strip">{{ notice }}<button @click="notice = ''">×</button></div>
    <section v-if="report" class="missing-panel">
      <div class="missing-head"><div><strong>缺失参考图清单</strong><span>已有参考图：{{ readySummary }} · 本范围缺失 {{ report.missing_total }} 项{{ report.scripts_approved ? `（基于 ${report.scripts_approved} 集已审批剧本匹配归属）` : '' }}</span></div><div class="missing-head-controls"><select v-model="scopeEpisode" @change="loadReport"><option value="">全部已审批剧集</option><option v-for="ep in report.episode_breakdown" :key="ep.episode_id" :value="ep.episode_id">第 {{ ep.episode_number }} 集{{ ep.episode_title ? `《${ep.episode_title}》` : '' }}（缺 {{ ep.missing_count }} 项）</option></select><button class="icon-close" @click="report = null">×</button></div></div>
      <div v-if="report.episode_breakdown.length" class="episode-summary"><span class="summary-label">各集还缺：</span><span v-for="ep in report.episode_breakdown" :key="ep.episode_id" class="episode-chip">第 {{ ep.episode_number }} 集 · 缺 {{ ep.missing_count }} 项</span></div>
      <p v-if="!report.missing.length" class="muted missing-empty">这个范围内没有待生成的缺失参考图。</p>
      <div v-else class="missing-groups"><div v-for="group in missingGroups" :key="group.kind" class="missing-group"><strong>{{ group.label }}（{{ group.items.length }}）</strong><label v-for="item in group.items" :key="item.id" class="missing-row"><input type="checkbox" :checked="selected.has(item.id)" @change="toggleSelect(item.id)" /><span class="missing-name">{{ item.name }}</span><small>{{ episodeLabel(item) }}</small></label></div></div>
      <div class="missing-actions"><div><button class="text-btn" @click="selectAll(true)">全选</button><button class="text-btn" @click="selectAll(false)">清空</button></div><div><button class="btn secondary small" @click="report = null">取消</button><button class="btn primary small" :disabled="!selected.size || generating" @click="confirmGenerate">{{ generating ? '正在加入队列…' : `生成所选 ${selected.size} 张参考图` }}</button></div></div>
    </section>
    <section v-if="deferredBackgrounds.length" class="deferred-panel"><div><strong>留给分镜的临时背景</strong><span>无需独立参考图，生成对应分镜时直接描述即可。</span></div><div class="deferred-list"><span v-for="item in deferredBackgrounds" :key="item.name" :title="item.reason">{{ item.name }}</span></div></section>
    <div class="assets-toolbar"><div class="segmented"><button :class="{ active: tab === 'characters' }" @click="tab = 'characters'">角色资产</button><button :class="{ active: tab === 'scenes' }" @click="tab = 'scenes'">核心场景</button><button :class="{ active: tab === 'props' }" @click="tab = 'props'">关键道具</button></div><button class="btn secondary small" :disabled="checking" @click="check"><SvgIcon name="spark" :size="15" />{{ checking ? '检查中…' : '资产完整性检查' }}</button></div>
    <div v-if="quality" class="quality-strip" :class="{ good: !quality.issues.length }"><strong>{{ quality.summary }}</strong><span v-for="(issue, i) in quality.issues" :key="i">{{ issue.issue }} · {{ issue.suggestion }}</span><button @click="quality = null">×</button></div>
    <div class="embedded-assets"><CharactersView v-if="tab === 'characters'" :project-id="projectId" :show-model-selector="false" /><ScenesView v-else-if="tab === 'scenes'" :project-id="projectId" :show-model-selector="false" /><section v-else class="props-panel"><div class="props-heading"><div><h2>关键道具</h2><p>只保留影响剧情、反复出现或具有独特外观的物件。</p></div><button class="btn secondary small" @click="addProp"><SvgIcon name="plus" :size="15" />添加道具</button></div><p v-if="!propsList.length" class="muted">还没有道具。可从已审批剧本提取，也可以手动添加。</p><div class="prop-grid"><article v-for="prop in propsList" :key="prop.id" class="prop-card"><div class="prop-image"><img v-if="prop.reference_asset_id" :src="api.assetFileUrl(prop.reference_asset_id)" :alt="prop.name" /><SvgIcon v-else name="image" :size="28" /><span v-if="jobFor(prop.id)">{{ jobFor(prop.id).progress }}% · {{ jobFor(prop.id).progress_message }}</span></div><div class="prop-fields"><div class="prop-name"><input v-model="prop.name" @change="updateProp(prop)" /><button @click="removeProp(prop)"><SvgIcon name="trash" :size="15" /></button></div><textarea v-model="prop.description" placeholder="外观、材质、尺寸与细节" @change="updateProp(prop)"></textarea><textarea v-model="prop.narrative_significance" placeholder="剧情作用" @change="updateProp(prop)"></textarea><textarea v-model="prop.visual_prompt" placeholder="英文视觉 Prompt（生成时使用）" @change="updateProp(prop)"></textarea><button v-if="jobFor(prop.id)" class="btn danger-outline small" :disabled="busyId === jobFor(prop.id).id" @click="cancelJob(jobFor(prop.id))">{{ busyId === jobFor(prop.id).id ? '正在停止…' : '停止生成' }}</button><button v-else class="btn secondary small" :disabled="busyId === prop.id" @click="generateProp(prop)"><SvgIcon name="image" :size="14" />{{ prop.reference_asset_id ? '按当前风格重新生成' : '生成道具图片' }}</button></div></article></div></section></div>
    <p class="asset-note">参考图用于锁定跨镜头一致性；临时背景无需提前生成。所有新图片自动使用项目风格，排队和生成中的任务都可以在右侧生成队列停止。</p>
  </div>
</template>

<style scoped>
.style-panel{display:flex;align-items:center;justify-content:space-between;gap:24px;background:#f5f7fb;border:1px solid var(--border);border-radius:12px;padding:18px 20px;margin-bottom:14px}.style-copy{max-width:640px}.section-label{display:block;font-size:10px;letter-spacing:1.5px;color:var(--accent);font-weight:700;margin-bottom:5px}.style-copy strong{font-size:15px}.style-copy p{font-size:12px;line-height:1.65;color:var(--text-secondary);margin:5px 0 0}.style-controls{display:flex;align-items:flex-end;gap:18px;min-width:min(620px,55%)}.style-control{min-width:210px;flex:1}.style-control label>span{display:block;font-size:11px;color:var(--text-secondary);margin-bottom:5px}.style-control select{width:100%;background:var(--surface)}.style-control>span{display:block;font-size:11px;color:var(--text-secondary);margin-top:6px}.style-controls :deep(.model-control){flex:1}.script-assets-actions{display:flex;align-items:center;justify-content:space-between;gap:14px;background:var(--surface);border:1px solid var(--border);border-radius:11px;padding:15px 17px;margin-bottom:14px}.script-assets-actions strong{display:block;font-size:13px}.script-assets-actions span{display:block;font-size:11px;color:var(--text-secondary);margin-top:4px}.script-assets-actions>div:last-child{display:flex;gap:8px}.notice-strip{display:flex;justify-content:space-between;background:#edf8f2;color:#226543;border:1px solid #c8e7d6;padding:11px 13px;border-radius:8px;font-size:12px;margin-bottom:14px}.notice-strip button{background:transparent;color:inherit}
.missing-panel{background:var(--surface);border:1px solid var(--accent);border-radius:12px;padding:16px 18px;margin-bottom:14px}.missing-head{display:flex;align-items:flex-start;justify-content:space-between;gap:14px}.missing-head strong{display:block;font-size:13px}.missing-head span{display:block;font-size:11px;color:var(--text-secondary);margin-top:4px;line-height:1.6}.missing-head-controls{display:flex;align-items:center;gap:8px}.missing-head-controls select{max-width:250px;background:var(--page)}.icon-close{background:transparent;color:var(--text-tertiary);font-size:16px;line-height:1}.episode-summary{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-top:12px;padding-top:12px;border-top:1px dashed var(--border)}.summary-label{font-size:11px;color:var(--text-secondary)}.episode-chip{padding:4px 9px;background:#fff7e8;border:1px solid #eed9ac;color:#7c5312;border-radius:5px;font-size:11px}.missing-empty{margin:14px 0 4px;font-size:12px}.missing-groups{display:flex;flex-direction:column;gap:12px;margin-top:14px}.missing-group>strong{display:block;font-size:12px;margin-bottom:6px}.missing-row{display:flex;align-items:center;gap:9px;padding:7px 9px;border:1px solid var(--border);border-radius:7px;margin-bottom:5px;font-size:12px;cursor:pointer}.missing-row:hover{background:#fafbfc}.missing-row input{flex:none;margin:0}.missing-name{flex:none;font-weight:600}.missing-row small{color:var(--text-secondary);font-size:11px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.missing-actions{display:flex;align-items:center;justify-content:space-between;margin-top:14px;padding-top:12px;border-top:1px dashed var(--border)}.missing-actions>div{display:flex;align-items:center;gap:10px}.text-btn{background:transparent;color:var(--text-secondary);padding:5px;font-size:12px}.deferred-panel{display:flex;align-items:flex-start;justify-content:space-between;gap:18px;padding:13px 16px;border:1px dashed var(--border-strong);border-radius:10px;margin-bottom:14px}.deferred-panel strong,.deferred-panel span{display:block;font-size:12px}.deferred-panel>div>span{color:var(--text-secondary);font-size:11px;margin-top:4px}.deferred-list{display:flex;flex-wrap:wrap;justify-content:flex-end;gap:6px}.deferred-list span{padding:4px 8px;background:var(--page);border-radius:5px;color:var(--text-secondary)}.assets-toolbar{display:flex;justify-content:space-between;align-items:center;margin-bottom:14px}.segmented{display:flex;background:#e9edf2;border-radius:9px;padding:3px}.segmented button{background:transparent;color:var(--text-secondary);padding:8px 15px;font-size:13px}.segmented button.active{background:var(--surface);color:var(--text);box-shadow:0 1px 3px rgba(20,30,50,.08)}.quality-strip{position:relative;display:flex;flex-direction:column;gap:4px;background:#fff7e8;border:1px solid #eed9ac;color:#7c5312;border-radius:9px;padding:12px 35px 12px 14px;margin-bottom:14px;font-size:12px}.quality-strip.good{background:#edf8f2;border-color:#c8e7d6;color:#226543}.quality-strip button{position:absolute;right:10px;top:8px;background:transparent;color:inherit}.embedded-assets :deep(h2){font-size:19px;margin:0}.embedded-assets :deep(.view-heading>p){display:none}.embedded-assets :deep(.grid){grid-template-columns:repeat(auto-fill,minmax(225px,1fr))}.asset-note{font-size:12px;line-height:1.7;color:var(--text-secondary);background:var(--surface);border:1px solid var(--border);padding:12px 14px;border-radius:9px;margin-top:18px}.props-panel{background:var(--surface);border:1px solid var(--border);border-radius:11px;padding:20px}.props-heading{display:flex;justify-content:space-between}.props-heading p{color:var(--text-secondary);font-size:13px}.prop-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(250px,1fr));gap:12px}.prop-card{border:1px solid var(--border);border-radius:10px;overflow:hidden}.prop-image{height:180px;background:var(--page);display:grid;place-items:center;color:var(--text-tertiary);position:relative}.prop-image img{width:100%;height:100%;object-fit:cover}.prop-image span{position:absolute;bottom:0;left:0;right:0;background:rgba(20,25,35,.75);color:white;padding:7px;font-size:10px}.prop-fields{padding:12px}.prop-name{display:flex;gap:5px}.prop-name input{width:100%;font-weight:650}.prop-name button{background:transparent;color:var(--text-tertiary)}.prop-fields textarea{width:100%;min-height:60px;margin-top:7px;font-size:11px}.prop-fields .btn{width:100%;margin-top:8px}.danger-outline{color:#b44343;border-color:#e1bcbc;background:#fff}.danger-outline:hover{background:#fff3f3}@media(max-width:800px){.script-assets-actions,.style-panel{align-items:flex-start;flex-direction:column}.script-assets-actions>div:last-child{flex-wrap:wrap}.style-controls{width:100%;min-width:0;align-items:stretch;flex-direction:column;gap:12px}.style-control{width:100%}.style-controls :deep(.model-control){width:100%}.deferred-panel{flex-direction:column}.deferred-list{justify-content:flex-start}}@media(max-width:700px){.assets-toolbar{align-items:flex-start;gap:10px}.segmented button{padding:7px 9px;font-size:11px}}
</style>
