/**
 * 轻量哈希路由（不引入 vue-router，保持现有零路由依赖的打包体积）。
 *
 * 为什么需要它：
 *   工作台原来的「当前阶段」只存在组件内存与 localStorage 里，刷新后会退回
 *   项目默认阶段，链接也无法分享。这里定义**唯一**的 URL 形态：
 *
 *     #/projects/{projectId}/step/{1-5}[/stage/{1-8}]
 *
 *   * step   = README 的 5 步核心工作流（导航层级，用户视角）；
 *   * stage  = 后端真实的 8 个 ProductionState 阶段（数据层级，缺省用该步主入口）。
 *
 *   路由只做「字符串 ↔ 状态对象」的纯函数转换 + 一个订阅器，
 *   由 App.vue 真正挂载（不是配置存在但没接线）。
 */

import { WORKFLOW_STEPS, stepOfStage } from '../workflow/stages.js';

const HASH_RE = /^#\/projects\/([^/]+)(?:\/step\/(\d+))?(?:\/stage\/(\d+))?\/?$/;

/** 把路由状态拼成 hash（app 内部统一入口，避免各处手写字符串）。 */
export function buildHash(projectId, stage = null) {
  if (!projectId) return '#/';
  const safeStage = Number(stage);
  const step = Number.isFinite(safeStage) ? stepOfStage(safeStage) : WORKFLOW_STEPS[0];
  const inStep = Number.isFinite(safeStage) && step.stages.some(item => item.id === safeStage);
  // stage 等于本步主入口时可以省略，URL 更短且更稳定。
  return inStep && safeStage !== step.primary
    ? `#/projects/${projectId}/step/${step.step}/stage/${safeStage}`
    : `#/projects/${projectId}/step/${step.step}`;
}

/**
 * 解析 hash。
 * @returns {{projectId: string, step: number|null, stage: number|null}|null} 无法识别时返回 null。
 */
export function parseHash(hash) {
  const matched = HASH_RE.exec(String(hash || ''));
  if (!matched) return null;
  const [, projectId, step, stage] = matched;
  const parsedStep = step ? Number(step) : null;
  const parsedStage = stage ? Number(stage) : null;
  if (parsedStep !== null && !WORKFLOW_STEPS.some(item => item.step === parsedStep)) return null;
  if (parsedStage !== null && !(parsedStage >= 1 && parsedStage <= 8)) return null;
  const fallbackStage = WORKFLOW_STEPS.find(item => item.step === parsedStep)?.primary ?? null;
  return { projectId, step: parsedStep, stage: parsedStage ?? fallbackStage };
}

/** 只替换 hash，不触发整页跳转（保持 SPA 行为）。 */
export function pushRoute(projectId, stage = null) {
  const next = buildHash(projectId, stage);
  if (window.location.hash !== next) window.location.hash = next;
  return next;
}

/**
 * 订阅 hash 变化（含浏览器前进 / 后退）。
 * @param {(route: object|null) => void} handler
 * @returns {() => void} 取消订阅
 */
export function subscribeRoute(handler) {
  const notify = () => handler(parseHash(window.location.hash));
  window.addEventListener('hashchange', notify);
  window.addEventListener('popstate', notify);
  return () => {
    window.removeEventListener('hashchange', notify);
    window.removeEventListener('popstate', notify);
  };
}
