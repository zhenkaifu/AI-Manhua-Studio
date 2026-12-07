"""项目素材（参考图 / 背景音乐 BGM）HTTP 接口。

分层约束（AGENTS.md §2.2）：本层只做参数校验、调用 ``app.services``，
把已知异常翻译成可操作中文 ``HTTPException``；不写 SQL、不拼 ffmpeg 参数。

音频素材的用途是「整集导出的背景音乐」：上传后登记为 ``Asset``，
导出接口通过 ``bgm_asset_id`` 引用，因此这里必须返回稳定的 ``id``。
"""

from fastapi import APIRouter, Depends, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.schemas.asset import AssetOut
from app.schemas.audio_asset import AudioAssetOut, SfxAssetOut
from app.services import asset_service, project_service, sfx_service
from app.services.episode_service import get_episode, get_shot

router = APIRouter(tags=["assets"])


@router.get("/projects/{project_id}/assets", response_model=list[AssetOut])
def list_assets(project_id: str, db: Session = Depends(get_db)):
    return asset_service.list_assets(db, project_id)


@router.get(
    "/projects/{project_id}/audio-assets", response_model=list[AudioAssetOut]
)
def list_audio_assets(project_id: str, db: Session = Depends(get_db)):
    """项目内可用作 BGM 的音频素材（交付面板下拉框的数据源）。"""
    project_service.get_project(db, project_id)
    return asset_service.list_audio_assets(db, project_id)


@router.post(
    "/projects/{project_id}/audio-assets", response_model=AudioAssetOut
)
async def upload_audio_asset(
    project_id: str, file: UploadFile, db: Session = Depends(get_db)
):
    """上传 BGM 音频素材：落盘到 ``data/projects/<id>/audio`` 并登记为 Asset。

    只接受常见音频容器（MP3 / WAV / OGG / FLAC / AAC / M4A）且不超过配置
    上限；文件名由服务端生成，路径被强制限制在项目媒体目录内（禁止穿越）。
    """
    project_service.get_project(db, project_id)
    return await asset_service.save_audio_upload(db, project_id, file)


@router.get(
    "/projects/{project_id}/sfx-assets", response_model=list[SfxAssetOut]
)
def list_sfx_assets(project_id: str, db: Session = Depends(get_db)):
    """项目音效库列表：``asset_type="sfx"`` 的音频素材（含解析出的标签）。"""
    project_service.get_project(db, project_id)
    return asset_service.list_sfx_assets(db, project_id)


@router.post(
    "/projects/{project_id}/sfx-assets", response_model=SfxAssetOut
)
async def upload_sfx_asset(
    project_id: str,
    file: UploadFile,
    tags: str = Form(""),
    db: Session = Depends(get_db),
):
    """上传音效素材：复用音频上传通道，登记 ``asset_type="sfx"``。

    ``tags`` 是逗号 / 空白分隔的小写英文短标签（如 ``rain, door``），
    供镜头 ``sfx_tags`` 命中；非法标签在落盘前给中文 422。音效与 BGM
    落盘在同一目录（``data/projects/<id>/audio``），但语义按
    ``asset_type`` 严格区分。
    """
    project_service.get_project(db, project_id)
    return await asset_service.save_sfx_upload(db, project_id, file, tags=tags)


@router.get("/shots/{shot_id}/sfx-resolution")
def shot_sfx_resolution(
    shot_id: str,
    project_id: str | None = Query(default=None),
    db: Session = Depends(get_db),
):
    """只读解析：该镜头的 ``sfx_tags`` 在音效库里的命中结果。

    每个标签给出 ``resolved`` / ``missing`` / ``file_missing`` /
    ``not_audio`` 状态与可操作中文提示；空音效库时所有标签显式
    ``missing`` 而不是报错。不创建任务、不改任何记录。

    归属校验：
    * 先经 ``get_shot`` → ``get_episode`` → ``get_project`` 确认分镜、剧集
      与所属项目均存在（缺失返回中文 404）；
    * 调用方传入可选查询参数 ``project_id`` 时，额外校验该分镜确实归属
      该指定项目，防止按 ID 枚举跨项目镜头（不匹配返回 404）；不传时
      保持原有单参数路由调用兼容。
    """
    shot = get_shot(db, shot_id)
    episode = get_episode(db, shot.episode_id)
    if project_id is not None:
        project_service.get_project(db, project_id)
        if episode.project_id != project_id:
            raise HTTPException(status_code=404, detail="该分镜不属于指定项目")
    else:
        project_service.get_project(db, episode.project_id)
    return sfx_service.resolve_shot_sfx(db, shot)


@router.get("/assets/{asset_id}", response_model=AssetOut)
def get_asset(asset_id: str, db: Session = Depends(get_db)):
    a = asset_service.get_asset(db, asset_id)
    return asset_service._serialize(a)


@router.get("/assets/{asset_id}/file")
def get_asset_file(asset_id: str, db: Session = Depends(get_db)):
    path, mime = asset_service.get_asset_file(db, asset_id)
    return FileResponse(path, media_type=mime)


@router.delete("/assets/{asset_id}")
def delete_asset(asset_id: str, db: Session = Depends(get_db)):
    return asset_service.delete_asset(db, asset_id)
