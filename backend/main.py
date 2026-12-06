import json
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ValidationError

from ai import generate_episode
from schemas import Episode
from app.api import (
    assets,
    autopilot,
    characters,
    episode_export,
    episodes,
    extraction,
    image_generation,
    preflight,
    production,
    projects,
    props,
    scenes,
    shots,
    video_generation,
    voice_generation,
)
from app.core.config import settings
from app.workers import generation_worker


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.database.migrations import (
        migrate_autopilot_runs,
        migrate_character_default_voice,
        migrate_episode_export,
        migrate_generation_progress,
        migrate_production_system,
        migrate_prompt_editing,
        migrate_shot_image_versions,
        migrate_story_first_workflow,
        migrate_voice_generation,
    )
    result = migrate_shot_image_versions()
    if result["columns_added"] or result["versions_backfilled"]:
        print(f"[migrations] shot_images 版本管理迁移完成: {result}")
    result65 = migrate_prompt_editing()
    if result65["columns_added"]:
        print(f"[migrations] Prompt 编辑迁移完成: {result65}")
    progress_result = migrate_generation_progress()
    if progress_result["columns_added"]:
        print(f"[migrations] 生成进度迁移完成: {progress_result}")
    production_result = migrate_production_system()
    if production_result["columns_added"]:
        print(f"[migrations] 制作工作流迁移完成: {production_result}")
    story_first_result = migrate_story_first_workflow()
    if not story_first_result["already_applied"]:
        print(f"[migrations] Story Bible 优先流程迁移完成: {story_first_result}")
    voice_result = migrate_voice_generation()
    if voice_result["table_created"]:
        print(f"[migrations] 镜头配音表迁移完成: {voice_result}")
    export_result = migrate_episode_export()
    if export_result["table_created"]:
        print(f"[migrations] 整集导出表迁移完成: {export_result}")
    voice_default_result = migrate_character_default_voice()
    if voice_default_result["columns_added"]:
        print(f"[migrations] 角色默认音色迁移完成: {voice_default_result}")
    autopilot_result = migrate_autopilot_runs()
    if not autopilot_result["already_applied"]:
        print(f"[migrations] 全自动编排表迁移完成: {autopilot_result}")
    generation_worker.start()
    try:
        yield
    finally:
        await generation_worker.stop()


app = FastAPI(
    title="AI Manhua Studio",
    version="0.3.0",
    lifespan=lifespan,
)

# CORS 白名单统一由 ``settings`` 提供，不再在此硬编码端口：
#   * 前端 Vite 在 5173 被占用时会自动顺延到 5174/5175…，硬编码 5173 会让
#     浏览器因缺少 ``Access-Control-Allow-Origin`` 直接拦下响应，前端只能
#     看到 ``TypeError: Failed to fetch`` 与「无法连接到后端服务」这句误报。
#   * 默认 ``cors_allow_origin_regex`` 放行本机回环地址上的任意端口，
#     云端部署可用 ``CORS_ALLOW_ORIGINS`` / ``CORS_ALLOW_ORIGIN_REGEX`` 覆盖。
app.add_middleware(
    CORSMiddleware,
    allow_origins=list(settings.cors_allow_origins),
    allow_origin_regex=settings.cors_allow_origin_regex or None,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

OUTPUT_DIR = Path(__file__).parent.parent / "output"
OUTPUT_DIR.mkdir(exist_ok=True)

# Phase 2：角色与场景资产系统 API
for router in (
    projects.router,
    characters.router,
    scenes.router,
    props.router,
    assets.router,
    extraction.router,
    episodes.router,
    shots.router,
    image_generation.router,
    video_generation.router,
    voice_generation.router,
    episode_export.router,
    production.router,
    # 「小说直出」全自动编排器（Autopilot）：独立 asyncio Task 通道 + 断点续跑
    autopilot.router,
    # 启动前环境体检（Preflight Doctor）与算力/模型 Profile 清单：
    # 只读诊断接口，不写库、不改配置，供启动页与设置页共用。
    preflight.router,
):
    app.include_router(router, prefix=settings.api_prefix)


class NovelRequest(BaseModel):
    novel: str


@app.get("/")
def home():
    return {"message": "AI Manhua Studio is running"}


@app.post("/generate")
async def generate(request: NovelRequest):
    if not request.novel.strip():
        raise HTTPException(status_code=400, detail="Novel cannot be empty")

    try:
        raw = await generate_episode(request.novel)
    except json.JSONDecodeError:
        raise HTTPException(
            status_code=502,
            detail="AI 返回的内容不是合法 JSON，请重试",
        )
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"调用配置的 AI 模型失败：{e}")

    try:
        episode = Episode(**raw)
    except ValidationError as e:
        raise HTTPException(
            status_code=422,
            detail=f"AI 输出不符合剧本数据结构：{e.errors()}",
        )

    total_duration = sum(shot.duration for shot in episode.shots)

    file_id = uuid.uuid4().hex[:8]
    out_path = OUTPUT_DIR / f"episode_{episode.episode:03d}_{file_id}.json"
    out_path.write_text(
        json.dumps(episode.model_dump(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    return {
        "episode": episode.model_dump(),
        "shots": len(episode.shots),
        "duration": total_duration,
        "file": str(out_path),
    }


if __name__ == "__main__":
    uvicorn.run("main:app", host="127.0.0.1", port=8000, reload=True)
