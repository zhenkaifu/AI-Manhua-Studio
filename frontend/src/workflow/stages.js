/**
 * 5 步核心工作流注册表（对齐 README「精简后的 5 步核心工作流」）。
 *
 * 为什么单独抽一个模块：
 *   1. WorkspaceView 的侧边导航、阶段标题、路由都读同一份数据，
 *      避免「导航说 5 步、标题还写 8 阶段」这类文案漂移；
 *   2. 后端仍按 8 个 ProductionState 阶段存数据（stage 1–8），
 *      这里只做「5 步展示分组」，**不改动任何 API 契约**，
 *      所以已有的 8 个阶段组件、路由、审批接口全部零回归；
 *   3. 每一步都写明「本步要交付什么」与「可选的附加阶段」，
 *      让创作者知道哪些是必经关卡、哪些只是可选动作。
 */

// 第 3 步（分镜与配音）内部是两个先后有序的子步骤，文案直接由子步骤定义派生，
// 避免「注册表说配音先行、工作台说先做镜头」这类文案漂移。该模块是零 I/O 纯函数，
// 在这里 import 不会带入任何运行时副作用。
import { STORYBOARD_TABS } from '../components/stages/storyboardWorkspace.js';

/** 后端真实阶段（stage 1–8）→ 展示信息。id 必须与 backend workflow_service.STAGES 一致。 */
export const API_STAGES = [
  { id: 1, name: '故事设定', short: 'Story Bible', icon: 'edit' },
  { id: 2, name: '剧集规划', short: '拆分剧集', icon: 'queue' },
  { id: 3, name: '小说章节', short: '原著管理', icon: 'book' },
  { id: 4, name: '剧本制作', short: '小说改编', icon: 'edit' },
  { id: 5, name: '资产管理', short: '统一视觉', icon: 'users' },
  { id: 6, name: '分镜制作', short: '镜头语言', icon: 'grid' },
  { id: 7, name: '图像生成与审核', short: '生成定稿', icon: 'image' },
  { id: 8, name: '视频制作就绪', short: '动态漫剧', icon: 'check' },
];

/**
 * README 的 5 步核心工作流。
 *
 * `primary` 是本步的主入口（点击步骤直接进入），
 * `stages` 是本步覆盖的全部后端阶段（可展开选择）。
 * `optional: true` 的阶段在 UI 上标「可选」，代表 README 中
 * 「支持快速直达，不强制多道前置审批卡死」的那些附加动作。
 */
export const WORKFLOW_STEPS = [
  {
    step: 1,
    key: 'story',
    name: '故事与剧本',
    short: '设定 → 剧本',
    icon: 'book',
    primary: 1,
    description: '上传小说或故事设定，AI 拆解分集大纲与保留原文细节的剧本。支持快速直达，不强制多道前置审批。',
    deliverable: '可直接修改的故事设定 + 分集规划 + 剧集剧本',
    stages: [
      { id: 1, optional: false, hint: '故事设定：一步就能开始，AI 提取创作索引为选填' },
      { id: 2, optional: false, hint: '剧集规划：拆主线、冲突、高光与结尾' },
      { id: 3, optional: true, hint: '小说章节：可选，用于按原著章节生成剧本' },
      { id: 4, optional: false, hint: '剧本制作：按集独立保存与审批' },
    ],
  },
  {
    step: 2,
    key: 'assets',
    name: '关键资产',
    short: '角色 · 场景',
    icon: 'users',
    primary: 5,
    description: '提取需要跨镜头统一的主角与核心场景参考图；一次性小配角与普通背景直接留给分镜生成。',
    deliverable: '主角 / 核心场景的参考图与视觉设定',
    stages: [{ id: 5, optional: false, hint: '资产管理：本步完全放开，可随时补充或返工' }],
  },
  {
    step: 3,
    key: 'storyboard',
    name: '分镜与配音',
    short: '先分镜镜头 · 后配音',
    icon: 'grid',
    primary: 6,
    // 本步内部是**先后有序**的两个子步骤。文案必须体现顺序：没有镜头就没有
    // 台词，配音工作台只会是空的。这里只改文案，key / name / primary /
    // stages[0].id 与后端 stage 6 的映射一律不动（门槛与路由零回归）。
    description:
      `先制作分镜镜头与台词（场景、景别、时长、出场角色、对白），再进行角色配音` +
      `并同步关联配音时长到每个镜头；两步顺序即 ${STORYBOARD_TABS.map(t => t.label).join(' → ')}。`,
    deliverable: '可编辑的分镜镜头与台词 + 逐镜定稿配音与对齐后的镜头时长',
    stages: [
      {
        id: 6,
        optional: false,
        hint:
          `分镜制作：${STORYBOARD_TABS[0].label}（${STORYBOARD_TABS[0].short}）→ ` +
          `${STORYBOARD_TABS[1].label}（${STORYBOARD_TABS[1].short}）`,
      },
    ],
  },
  {
    step: 4,
    key: 'visuals',
    name: '画面定稿与视频生成',
    short: '出图 · 生视频',
    icon: 'image',
    primary: 7,
    description: '调用云端 GPU 生成多候选图并人工选定稿，再把定稿图送入图生视频生成动态 MP4。',
    deliverable: '每镜定稿图 + 镜头视频',
    stages: [{ id: 7, optional: false, hint: '图像生成与审核：逐镜头人工选定稿' }],
  },
  {
    step: 5,
    key: 'delivery',
    name: '一键合成与导出',
    short: 'FFmpeg 成片',
    icon: 'check',
    primary: 8,
    description: '通过 FFmpeg 自动拼接镜头视频、配音音轨、字幕与背景音乐，导出整集完整 MP4。',
    deliverable: '完整单集 MP4 + JSON 制作包',
    stages: [{ id: 8, optional: false, hint: '视频制作就绪：真实 FFmpeg 进度与版本化成片' }],
  },
];

/** 后端 stage id → 所在展示步骤。 */
export function stepOfStage(stage) {
  return WORKFLOW_STEPS.find(step => step.stages.some(item => item.id === Number(stage))) || WORKFLOW_STEPS[0];
}

/** 后端 stage id → API 阶段元信息。 */
export function stageMeta(stage) {
  return API_STAGES.find(item => item.id === Number(stage)) || API_STAGES[0];
}

/** 步骤内的顺序号（如「本步 2 / 4」），用于阶段标题。 */
export function stagePositionInStep(stage) {
  const step = stepOfStage(stage);
  const index = step.stages.findIndex(item => item.id === Number(stage));
  return { index: index < 0 ? 1 : index + 1, total: step.stages.length };
}

/** 总阶段数，用于「STAGE x / y」标题（8 个后端阶段保持不变）。 */
export const TOTAL_API_STAGES = API_STAGES.length;

/** 后端门槛策略的主版本号；低于此版本说明后端未升级，UI 要提示。 */
export const REQUIRED_GATE_POLICY_VERSION = 'v2_content_prerequisites';
