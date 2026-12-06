"""「小说直出」全自动编排器（Autopilot）HTTP 接口。

路由清单（统一挂载在 ``settings.api_prefix`` = ``/api/v1`` 下）：

    ``POST /autopilot/start``                        从小说正文启动全自动编排
    ``POST /autopilot/upload``                       上传小说文档（TXT/MD/DOCX/EPUB/PDF）启动编排
    ``GET  /autopilot/runs``                         列出全自动运行记录（支持 project_id / status / limit）
    ``GET  /autopilot/runs/{run_id}``                查询单条运行详情与 10 步进度
    ``POST /autopilot/runs/{run_id}/cancel``         取消进行中的编排与关联子任务
    ``POST /autopilot/runs/{run_id}/resume``         从断点恢复失败或取消的编排
    ``POST /projects/{project_id}/autopilot/next-episode`` 对已有项目启动下一集编排

分层约束：本层只做入参校验、文件解码与调用 ``autopilot_service``，
不在路由层直接写 SQL 或操作后台队列。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from app.api.production import read_novel_upload
from app.database.connection import get_db
from app.services import autopilot_service

router = APIRouter(tags=["autopilot"])


class AutopilotStartRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    novel_text: str = Field(
        ...,
        validation_alias=AliasChoices("novel_text", "text", "novel"),
        description="完整小说正文（绝不截断）",
    )
    project_name: str | None = Field(default=None, description="新建项目名称（留空则沿用小说名）")
    novel_name: str | None = Field(default=None, description="小说标题")
    project_id: str | None = Field(default=None, description="可选：复用已有项目 ID")
    episode_id: str | None = Field(default=None, description="可选：指定目标剧集 ID")
    visual_style: str | None = Field(default=None, description="新建项目视觉风格")
    profile_id: str | None = Field(
        default=None,
        description="算力/模型 Profile 档位名；留空使用当前系统默认档位",
    )


class AutopilotNextEpisodeRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    episode_id: str | None = Field(default=None, description="可选：显式指定下一集 Episode ID")
    novel_text: str | None = Field(
        default=None,
        validation_alias=AliasChoices("novel_text", "text", "novel"),
        description="可选：当已规划剧集都已导出时，追加的新章节小说正文",
    )
    profile_id: str | None = Field(
        default=None,
        description="可选：覆盖本次运行的 Profile 档位；留空沿用项目上次档位",
    )


@router.post("/autopilot/start")
def start_autopilot(
    data: AutopilotStartRequest,
    db: Session = Depends(get_db),
) -> dict:
    """从粘贴的小说正文启动一条「小说直出」全自动编排运行。"""
    return autopilot_service.start_run(
        db,
        novel_text=data.novel_text,
        project_name=data.project_name,
        novel_name=data.novel_name,
        project_id=data.project_id,
        episode_id=data.episode_id,
        visual_style=data.visual_style,
        profile_id=data.profile_id,
    )


@router.post("/autopilot/upload")
async def upload_and_start_autopilot(
    file: UploadFile = File(..., description="小说文件（TXT / Markdown / DOCX / EPUB / PDF）"),
    project_name: str | None = Form(default=None),
    novel_name: str | None = Form(default=None),
    project_id: str | None = Form(default=None),
    episode_id: str | None = Form(default=None),
    visual_style: str | None = Form(default=None),
    profile_id: str | None = Form(default=None),
    db: Session = Depends(get_db),
) -> dict:
    """上传小说文档并直接启动「小说直出」全自动编排。"""
    try:
        text = read_novel_upload(file)
    except Exception as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    resolved_novel_name = (
        (novel_name or "").strip()
        or Path(file.filename or "未命名小说").stem
        or "未命名小说"
    )
    return autopilot_service.start_run(
        db,
        novel_text=text,
        project_name=project_name or resolved_novel_name,
        novel_name=resolved_novel_name,
        project_id=project_id or None,
        episode_id=episode_id or None,
        visual_style=visual_style or None,
        profile_id=profile_id or None,
    )


@router.get("/autopilot/runs")
def list_autopilot_runs(
    project_id: str | None = Query(default=None, description="按项目 ID 筛选"),
    status: str | None = Query(default=None, description="按运行状态筛选"),
    limit: int = Query(default=50, ge=1, le=200, description="返回条数上限"),
    db: Session = Depends(get_db),
) -> dict:
    """按创建时间倒序列出全自动编排运行记录。"""
    return autopilot_service.list_runs(
        db,
        project_id=project_id,
        status=status,
        limit=limit,
    )


@router.get("/autopilot/runs/{run_id}")
def get_autopilot_run(
    run_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """获取单条全自动编排运行的实时状态、10 步明细与冻结 Profile 快照。"""
    return autopilot_service.get_run_out(db, run_id)


@router.post("/autopilot/runs/{run_id}/cancel")
def cancel_autopilot_run(
    run_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """取消进行中的全自动编排，同时取消独立 Task 与关联子生成任务。"""
    return autopilot_service.cancel_run(db, run_id)


@router.post("/autopilot/runs/{run_id}/resume")
def resume_autopilot_run(
    run_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """从断点恢复失败或已取消的全自动编排（已完成步骤直接跳过）。"""
    return autopilot_service.resume_run(db, run_id)


@router.post("/projects/{project_id}/autopilot/next-episode")
def start_next_episode_autopilot(
    project_id: str,
    data: AutopilotNextEpisodeRequest | None = None,
    db: Session = Depends(get_db),
) -> dict:
    """对已有项目启动下一集全自动编排，复用项目级 Story Bible 与剧集规划。"""
    payload = data or AutopilotNextEpisodeRequest()
    return autopilot_service.start_next_episode(
        db,
        project_id,
        episode_id=payload.episode_id,
        novel_text=payload.novel_text,
        profile_id=payload.profile_id,
    )


__all__ = ["router"]
