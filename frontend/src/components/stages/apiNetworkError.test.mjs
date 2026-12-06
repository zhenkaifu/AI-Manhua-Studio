// 前端网络错误文案契约测试（node --test，无浏览器依赖）。
//
// 锁定的真实故障：用户看到「无法连接到后端 Failed to fetch。请确认后端服务已启动。」
// 而后端其实返回 200。根因是 CORS 白名单漏了 Vite 顺延端口（后端侧已修，
// 见 backend/tests/test_cors_origins.py）；前端这边的问题是把浏览器的
// `TypeError: Failed to fetch` 原样抛给用户，还拼上「请确认后端服务已启动」，
// 把「被 CORS 拦下」误报成「后端没启动」，排查方向完全错误。
//
// 本文件保证：
//   1. 网络层失败（含 CORS）必须转成带真实目标地址的中文提示；
//   2. 该提示必须被标记 isNetworkError，界面不再重复追加误导性后缀；
//   3. HTTP 业务错误（后端返回 detail）不得被改写成「连不上后端」。

import assert from "node:assert/strict";
import test from "node:test";

import { api } from "../../services/api.js";

/** 临时替换全局 fetch，返回一个 always-throw 的桩，并给出还原函数。 */
function stubFetch(impl) {
  const original = globalThis.fetch;
  globalThis.fetch = impl;
  return () => {
    globalThis.fetch = original;
  };
}

test("网络层失败（模拟 CORS 拦截）转成带目标地址的中文提示", async () => {
  // 浏览器在 CORS 被拒时，fetch 抛的正是 TypeError: Failed to fetch
  const restore = stubFetch(async () => {
    throw new TypeError("Failed to fetch");
  });
  try {
    await assert.rejects(
      () => api.listProjects(),
      (err) => {
        assert.ok(err instanceof Error);
        assert.ok(
          err.message.includes("无法连接到后端"),
          `提示应说明连不上后端，实际：${err.message}`
        );
        // 必须带出真正请求的地址，用户才能自查端口 / 代理
        assert.ok(
          /https?:\/\/[^\s：]+:\d+/.test(err.message),
          `提示必须包含后端目标地址，实际：${err.message}`
        );
        // 不能把浏览器原文直接甩给用户
        assert.ok(
          !err.message.includes("Failed to fetch"),
          "不应把浏览器原始英文错误透出给用户"
        );
        return true;
      }
    );
  } finally {
    restore();
  }
});

test("网络层失败被标记 isNetworkError，界面不会再追加误导性后缀", async () => {
  const restore = stubFetch(async () => {
    throw new TypeError("Failed to fetch");
  });
  try {
    const err = await api.listProjects().then(
      () => null,
      (e) => e
    );
    assert.ok(err, "应当抛错");
    assert.equal(err.isNetworkError, true);
  } finally {
    restore();
  }
});

test("HTTP 业务错误保留后端 detail，且不得被标记为网络错误", async () => {
  const restore = stubFetch(async () => ({
    ok: false,
    statusText: "Bad Request",
    async json() {
      return { detail: "项目不存在" };
    },
  }));
  try {
    const err = await api.listProjects().then(
      () => null,
      (e) => e
    );
    assert.ok(err, "应当抛错");
    // 后端的中文 detail 必须原样透出，不能被改写成「连不上后端」
    assert.equal(err.message, "项目不存在");
    assert.ok(!err.isNetworkError, "业务错误不应被误标为网络错误");
  } finally {
    restore();
  }
});

test("HTTP 非 JSON 错误体时回退到 statusText，不抛解析异常", async () => {
  const restore = stubFetch(async () => ({
    ok: false,
    statusText: "Internal Server Error",
    async json() {
      throw new SyntaxError("Unexpected token");
    },
  }));
  try {
    const err = await api.listProjects().then(
      () => null,
      (e) => e
    );
    assert.ok(err, "应当抛错");
    assert.equal(err.message, "Internal Server Error");
    assert.ok(!err.isNetworkError);
  } finally {
    restore();
  }
});

test("三个 fetch 入口都走统一包装：/generate 与 voice-preview 同样转中文提示", async () => {
  const restore = stubFetch(async () => {
    throw new TypeError("Failed to fetch");
  });
  try {
    for (const call of [
      () => api.generate("小说原文"),
      () => api.previewVoice("shot_1", {}),
    ]) {
      await assert.rejects(call, (err) => {
        assert.ok(
          err.message.includes("无法连接到后端"),
          `该入口未接入统一网络错误包装：${err.message}`
        );
        assert.equal(err.isNetworkError, true);
        return true;
      });
    }
  } finally {
    restore();
  }
});

test("resolveMediaUrl 仍按后端根地址补全，未因 BASE 改造而退化", () => {
  // 回归保护：BASE 从常量改成带环境变量回退的表达式后，
  // 媒体地址拼接必须仍产出「后端根 + 根相对路径」。
  const url = api.resolveMediaUrl("/api/v1/episode-exports/x/file");
  assert.match(url, /^https?:\/\/[^\s]+\/api\/v1\/episode-exports\/x\/file$/);
  // 绝对地址原样返回
  assert.equal(
    api.resolveMediaUrl("https://cdn.example.com/a.mp4"),
    "https://cdn.example.com/a.mp4"
  );
  assert.equal(api.resolveMediaUrl(""), "");
});
