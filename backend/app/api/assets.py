"""项目素材（参考图 / 背景音乐 BGM）HTTP 接口。

分层约束（AGENTS.md §2.2）：本层只做参数校验、调用 ``app.services``，
把已知异常翻译成可操作中文 ``HTTPException``；不写 SQL、不拼 ffmpeg 参数。

音频素材的用途是「整集导出的背景音乐」：上传后登记为 ``Asset``，
导出接口通过 ``bgm_asset_id`` 引用，因此这里必须返回稳定的 ``id``。
"""

from fastapi import APIRouter, Depends, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.schemas.asset import AssetOut
from app.schemas.audio_asset import AudioAssetOut
from app.services import asset_service, project_service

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
