"""项目内素材（参考图 / 背景音乐等）的落盘、登记与读取。

分层约束（AGENTS.md §2.2）：
    * 本层不拼 HTTP 响应，只做「校验 → 落盘 → 写 ``Asset`` → 返回 dict」；
      异常统一抛可操作的中文 ``HTTPException``，由 ``app/api/`` 原样透出；
    * 所有路径必须经 :func:`app.core.paths.data_dir` / :func:`projects_dir`
      取值（**不得** ``import DATA_DIR``），否则测试目录隔离会失效；
    * **文件读写一律经存储抽象**（:func:`app.core.paths.get_storage`）：本模块
      是全项目唯一把字节写进磁盘的地方之一，未来换对象存储只替换后端实现，
      API 与库里的 ``file_path`` 语义（相对 ``data/`` 的 key）保持不变；
    * 文件名一律由服务端生成（``uuid`` + 白名单扩展名），**绝不**使用用户
      原始文件名，并且落盘前用 :func:`safe_media_path` 强制把目标限制在
      ``data/`` 之内，杜绝 ``../`` 目录穿越把文件写到项目外。
"""

import json
import re
import struct
import uuid
from pathlib import Path

from fastapi import HTTPException, UploadFile
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.paths import (
    SCOPE_MEDIA,
    TraversalPathError,
    data_dir,
    get_storage,
    join_under,
    projects_dir,
)
from app.database.models import Asset, Character, GenerationJob, Prop, Scene

#: 图片 MIME → 落盘扩展名（白名单，未知类型直接拒绝而不是猜后缀）。
EXT_BY_MIME = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/webp": ".webp",
}

#: 音频 MIME → 落盘扩展名。``audio/mp4`` 按 m4a 处理，FFmpeg 可直接解码。
AUDIO_EXT_BY_MIME = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/wave": ".wav",
    "audio/ogg": ".ogg",
    "audio/flac": ".flac",
    "audio/x-flac": ".flac",
    "audio/aac": ".aac",
    "audio/mp4": ".m4a",
    "audio/m4a": ".m4a",
    "audio/x-m4a": ".m4a",
}

#: 背景音乐类素材的 ``Asset.asset_type`` 取值，供整集导出下拉选择。
BGM_ASSET_TYPE = "bgm"

#: 音效（SFX）素材的 ``Asset.asset_type`` 取值（T16）。音效与 BGM 共用音频
#: 上传通道，但语义不同：BGM 是整集铺底音乐（按 id 引用），音效按**标签**
#: 被镜头 ``sfx_tags`` 命中（见 ``app.services.sfx_service``）。
SFX_ASSET_TYPE = "sfx"

#: 音效标签 token：与 ``episode_service.normalize_sfx_tags`` 同一口径
#:（小写英文短标签，字母开头，字母数字下划线，最长 32 字符）。
_SFX_TAG_TOKEN_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

#: 音频素材的默认子目录（``data/projects/<project_id>/audio``）。
AUDIO_SUBDIR = "audio"


def media_storage():
    """当前生效的媒体存储后端（``data/`` 作用域）。

    单独包一层是为了让 ``app.services.*`` 不必关心作用域常量，同时给未来
    「按项目路由到不同后端」留出唯一改动点。
    """
    return get_storage(SCOPE_MEDIA)


def media_path(*parts: str) -> Path:
    """把分段相对路径解析成媒体根目录下的真实位置（含越界校验）。"""
    return media_storage().path(*parts)


def media_relative(path: Path | str) -> str:
    """真实路径 → 库里保存的相对 key（``projects/...``），不含存储细节。"""
    return media_storage().relative(path)


# ------------------------------------------------------------------ 路径安全


def safe_media_path(root: Path, *parts: str) -> Path:
    """把 ``parts`` 拼到 ``root`` 下，并保证结果仍在 ``root`` 之内。

    为什么必须有这一层：
        ``subdir`` / ``project_id`` 会来自路由参数与内部拼装，一旦其中出现
        ``..``、绝对路径或软链接，就会把文件写到 ``data/`` 之外（甚至覆盖
        源码）。这里逐段校验并 ``resolve()`` 归一化后比对前缀，越界直接
        返回可操作的中文错误，而不是「先写出去再补救」。
    """
    try:
        return join_under(root, *parts)
    except TraversalPathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None


def resolve_asset_file(asset: Asset | None, *, require_exists: bool = True) -> Path | None:
    """把 ``Asset.file_path``（相对 ``data/``）解析成真实文件路径。

    * 相对路径必须是 ``data/`` 之内（防目录穿越 / 绝对路径注入）；
    * ``require_exists=True`` 时文件不存在返回 ``None``（调用方给中文提示），
      绝不去猜测、也绝不改写库里的记录；
    * 存在性判断同样经存储抽象，迁到对象存储后这里自动变成「对象是否存在」。
    """
    if asset is None or not asset.file_path:
        return None
    try:
        path = join_under(data_dir(), str(asset.file_path))
    except TraversalPathError as exc:
        raise HTTPException(
            status_code=400, detail=f"资产文件路径无效：{exc}"
        ) from None
    if require_exists and not media_storage().exists(path):
        return None
    return path


def is_audio_asset(asset: Asset | None) -> bool:
    """该资产是否为音频（BGM）素材。

    双重判定：``asset_type`` 是我们自己写入的语义标记，``mime_type`` 是
    Provider 实测的容器类型。任一为音频即认为可用，避免历史数据因
    ``asset_type`` 缺失被误判成图片。
    """
    if asset is None:
        return False
    if (asset.asset_type or "").strip().lower() == BGM_ASSET_TYPE:
        return True
    return (asset.mime_type or "").lower().startswith("audio/")


# ------------------------------------------------------------------ 序列化


def _serialize(a: Asset) -> dict:
    return {
        "id": a.id,
        "project_id": a.project_id,
        "asset_type": a.asset_type,
        "file_path": a.file_path,
        "mime_type": a.mime_type,
        "width": a.width,
        "height": a.height,
        "generation_model": a.generation_model,
        "prompt": a.prompt,
        "created_at": a.created_at,
    }


def _audio_out(a: Asset) -> dict:
    """音频素材的对外结构：在通用字段上补 ``file_size``（读不到就不给）。"""
    data = _serialize(a)
    try:
        path = resolve_asset_file(a, require_exists=False)
    except HTTPException:
        path = None
    data["file_size"] = media_storage().size(path) if path is not None else None
    data["is_audio"] = is_audio_asset(a)
    return data


def parse_sfx_tags(raw: object) -> list[str]:
    """把音效标签归一化为小写英文短标签数组（去重、保序）。

    接受逗号 / 空白分隔的字符串，或字符串数组（上传表单与内部调用两种形态）。
    口径与 ``episode_service.normalize_sfx_tags`` 一致：非法标签给中文 422，
    **绝不**静默丢弃——标签是镜头 ``sfx_tags`` 的命中依据，写错等于这个音效
    永远匹配不上任何镜头。
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        tokens: list = [t for t in re.split(r"[,，\s]+", raw) if t]
    elif isinstance(raw, (list, tuple)):
        tokens = list(raw)
    else:
        raise HTTPException(status_code=422, detail="音效标签必须是字符串或数组")
    tags: list[str] = []
    for index, token in enumerate(tokens, start=1):
        if not isinstance(token, str):
            raise HTTPException(
                status_code=422, detail=f"第 {index} 个音效标签必须是字符串"
            )
        value = token.strip().lower()
        if not value:
            continue
        if not _SFX_TAG_TOKEN_RE.match(value):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"第 {index} 个音效标签「{token}」非法，"
                    "只能是小写英文短标签（如 rain、door、footstep）"
                ),
            )
        if value not in tags:
            tags.append(value)
    return tags


def sfx_tags_of(asset: Asset | None) -> list[str]:
    """读出音效素材登记的标签列表。

    音效标签存放在 ``Asset.prompt`` 列（逗号分隔，写入时已经过
    :func:`parse_sfx_tags` 校验）。读取端对损坏内容按空标签兜底——解析不到
    标签的素材不会被任何镜头命中，会在解析结果里显式 ``missing``，
    不会静默假装命中。
    """
    if asset is None or not asset.prompt:
        return []
    try:
        return parse_sfx_tags(asset.prompt)
    except HTTPException:
        return []


def _sfx_out(a: Asset) -> dict:
    """音效素材的对外结构：音频字段之外补 ``tags``（解析出的标签列表）。"""
    data = _audio_out(a)
    data["tags"] = sfx_tags_of(a)
    return data


def _image_size(data: bytes, mime: str) -> tuple[int | None, int | None]:
    """从文件头读取宽高，不依赖第三方图库。"""
    try:
        if mime == "image/png" and data[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack(">II", data[16:24])
            return w, h
        if mime == "image/jpeg":
            i = 2
            while i < len(data) - 9:
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                if marker in (0xC0, 0xC1, 0xC2):
                    h, w = struct.unpack(">HH", data[i + 5 : i + 9])
                    return w, h
                length = struct.unpack(">H", data[i + 2 : i + 4])[0]
                i += 2 + length
    except Exception:
        pass
    return None, None


def _clean_mime(value: str | None) -> str:
    """去掉 ``; charset=...`` 之类的参数并小写，便于白名单比对。"""
    return (value or "").split(";", 1)[0].strip().lower()


def _store_upload(project_id: str, subdir: str, data: bytes, ext: str) -> tuple[str, Path]:
    """把字节写进 ``data/projects/<project_id>/<subdir>/``，返回 ``(相对 key, 真实路径)``。

    写盘只走存储抽象：``storage.path`` 负责越界校验并建父目录，
    ``storage.write_bytes`` 负责落盘。相对 key 的形态与重构前完全一致，
    库里的 ``Asset.file_path`` 语义不变。
    """
    storage = media_storage()
    rel_path = Path("projects") / project_id / subdir / f"{uuid.uuid4().hex[:12]}{ext}"
    target = storage.path(str(rel_path))
    storage.write_bytes(target, data)
    return str(rel_path), target


# ------------------------------------------------------------------ 上传落盘


async def save_upload(
    db: Session,
    project_id: str,
    file: UploadFile,
    asset_type: str,
    subdir: str,
) -> dict:
    """校验并保存上传图片，返回资产 dict。"""
    mime = _clean_mime(file.content_type)
    if mime not in settings.allowed_image_types:
        raise HTTPException(status_code=400, detail="仅支持 PNG / JPEG / WebP 图片")

    data = await file.read()
    if len(data) > settings.max_upload_bytes:
        raise HTTPException(status_code=400, detail="图片不能超过 10 MB")
    if not data:
        raise HTTPException(status_code=400, detail="上传的图片是空文件，请重新选择")

    ext = EXT_BY_MIME[mime]
    # 不使用用户原始文件名，生成安全的唯一名称；路径被强制限制在 projects/ 内
    rel_path, _ = _store_upload(project_id, subdir, data, ext)

    w, h = _image_size(data, mime)

    asset = Asset(
        project_id=project_id,
        asset_type=asset_type,
        file_path=str(rel_path),
        mime_type=mime,
        width=w,
        height=h,
    )
    db.add(asset)
    db.commit()
    db.refresh(asset)
    return _serialize(asset)


async def save_audio_upload(
    db: Session,
    project_id: str,
    file: UploadFile,
    *,
    subdir: str = AUDIO_SUBDIR,
    asset_type: str = BGM_ASSET_TYPE,
    prompt: str | None = None,
) -> dict:
    """保存项目内音频素材（BGM / SFX），登记为 ``Asset`` 后返回。

    校验顺序：类型白名单 → 大小上限 → 非空 → 路径安全 → 落盘 → 单次事务入库。
    任何一步失败都抛可操作的中文错误；若数据库提交失败则自动回滚并删除
    已落盘文件，**绝不**留下半截记录或孤儿文件。
    """
    mime = _clean_mime(file.content_type)
    if mime not in settings.allowed_audio_types:
        raise HTTPException(
            status_code=400,
            detail="仅支持 MP3 / WAV / OGG / FLAC / AAC / M4A 音频素材",
        )

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="上传的音频是空文件，请重新选择")
    if len(data) > settings.max_audio_upload_bytes:
        limit_mb = settings.max_audio_upload_bytes // (1024 * 1024)
        raise HTTPException(status_code=400, detail=f"音频不能超过 {limit_mb} MB")

    ext = AUDIO_EXT_BY_MIME[mime]
    # 用户原始文件名一律丢弃：只保留服务端生成的唯一名称与白名单后缀。
    rel_path, target = _store_upload(project_id, subdir, data, ext)

    asset = Asset(
        project_id=project_id,
        asset_type=asset_type,
        file_path=str(rel_path),
        mime_type=mime,
        width=None,
        height=None,
        prompt=prompt,
    )
    db.add(asset)
    try:
        db.commit()
        db.refresh(asset)
    except Exception:
        db.rollback()
        storage = media_storage()
        try:
            if storage.exists(target):
                storage.delete(target)
        except Exception:
            pass
        raise
    return _audio_out(asset)


async def save_sfx_upload(
    db: Session,
    project_id: str,
    file: UploadFile,
    *,
    tags: object = None,
    subdir: str = AUDIO_SUBDIR,
) -> dict:
    """保存音效（SFX）素材：复用音频上传通道，登记 ``asset_type="sfx"``。

    与 BGM 上传共用同一套校验（类型白名单 / 大小 / 非空 / 路径安全 / 落盘），
    把归一化后的 ``tags`` 作为 ``prompt`` 透传给 :func:`save_audio_upload`，
    在单次事务内一次性写入 ``Asset``。标签非法时在落盘**之前**给中文 422，
    数据库提交失败时自动回滚并清理已落盘文件，绝不留下无标签孤儿素材。
    """
    parsed_tags = parse_sfx_tags(tags)
    prompt = ",".join(parsed_tags) if parsed_tags else None
    result = await save_audio_upload(
        db,
        project_id,
        file,
        subdir=subdir,
        asset_type=SFX_ASSET_TYPE,
        prompt=prompt,
    )
    asset = db.get(Asset, result["id"])
    return _sfx_out(asset) if asset is not None else {**result, "tags": parsed_tags}


# ------------------------------------------------------------------ 查询


def list_assets(db: Session, project_id: str) -> list[dict]:
    rows = (
        db.query(Asset)
        .filter(Asset.project_id == project_id)
        .order_by(Asset.created_at.desc())
        .all()
    )
    return [_serialize(a) for a in rows]


def list_audio_assets(db: Session, project_id: str) -> list[dict]:
    """项目内可用作 BGM 的音频素材（新上传的在前）。

    排除 ``shot_voice``：分镜配音是逐台词的短音频，混进 BGM 下拉框只会
    让人误把台词当背景音乐。这是**过滤**而不是隐藏错误：配音在面板里
    仍然可见。
    """
    rows = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.mime_type.like("audio/%"),
            Asset.asset_type != "shot_voice",
            # 音效（sfx）虽然也是音频，但语义是按标签被镜头引用的素材，
            # 混进 BGM 下拉框只会让人误把雨声当背景音乐。
            Asset.asset_type != SFX_ASSET_TYPE,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .all()
    )
    return [_audio_out(a) for a in rows]


def list_sfx_assets(db: Session, project_id: str) -> list[dict]:
    """项目内登记的音效（SFX）素材（新上传的在前）。

    只列 ``asset_type="sfx"`` 的记录；BGM 与逐句配音都不属于音效库。
    """
    rows = (
        db.query(Asset)
        .filter(
            Asset.project_id == project_id,
            Asset.asset_type == SFX_ASSET_TYPE,
        )
        .order_by(Asset.created_at.desc(), Asset.id.desc())
        .all()
    )
    return [_sfx_out(a) for a in rows]


def get_asset(db: Session, asset_id: str) -> Asset:
    a = db.get(Asset, asset_id)
    if not a:
        raise HTTPException(status_code=404, detail="资产不存在")
    return a


def get_asset_file(db: Session, asset_id: str) -> tuple[Path, str]:
    a = get_asset(db, asset_id)
    path = resolve_asset_file(a)
    if path is None:
        detail = (
            "音频文件已丢失（可能被手动移动或删除），请重新上传背景音乐"
            if is_audio_asset(a)
            else "图片文件已丢失"
        )
        raise HTTPException(status_code=404, detail=detail)
    return path, a.mime_type


def _active_export_jobs_using(
    db: Session, project_id: str, asset_id: str
) -> list[GenerationJob]:
    """仍在使用该音频素材的「排队中 / 运行中」整集导出任务。

    任务在创建时就把 BGM 的相对路径冻结进快照，此时把素材删掉会让正在跑
    的合成拿到「文件不存在」。因此删除前必须挡住，并告诉用户先停止任务。
    """
    jobs = (
        db.query(GenerationJob)
        .filter(
            GenerationJob.project_id == project_id,
            GenerationJob.target_type == "export",
            GenerationJob.status.in_(["pending", "running"]),
        )
        .all()
    )
    using: list[GenerationJob] = []
    for job in jobs:
        try:
            config = json.loads(job.reference_override or "{}")
        except Exception:  # pragma: no cover - 快照损坏时不该阻塞删除判断
            continue
        if isinstance(config, dict) and config.get("bgm_asset_id") == asset_id:
            using.append(job)
    return using


def delete_asset(db: Session, asset_id: str) -> dict:
    a = get_asset(db, asset_id)
    if is_audio_asset(a):
        busy = _active_export_jobs_using(db, a.project_id, asset_id)
        if busy:
            raise HTTPException(
                status_code=409,
                detail=(
                    "该背景音乐正被进行中的整集导出任务使用，"
                    "请先停止或等待合成完成后再删除"
                ),
            )
    # 先解除角色、场景与道具的引用，避免悬空外键
    db.query(Character).filter(Character.reference_asset_id == asset_id).update(
        {"reference_asset_id": None}
    )
    db.query(Scene).filter(Scene.reference_asset_id == asset_id).update(
        {"reference_asset_id": None}
    )
    db.query(Prop).filter(Prop.reference_asset_id == asset_id).update(
        {"reference_asset_id": None}
    )
    path = resolve_asset_file(a, require_exists=False)
    storage = media_storage()
    db.delete(a)
    db.commit()
    # 库记录先删、文件后删：即使文件删除失败，也不会留下指向不存在记录的资产。
    if path is not None and storage.exists(path):
        storage.delete(path)
    return {"deleted": asset_id}


def link_reference(db: Session, entity: str, entity_id: str, asset_id: str) -> dict:
    """把资产设为角色或场景的参考图。"""
    asset = get_asset(db, asset_id)
    if entity == "character":
        obj = db.get(Character, entity_id)
        if not obj:
            raise HTTPException(status_code=404, detail="角色不存在")
    else:
        obj = db.get(Scene, entity_id)
        if not obj:
            raise HTTPException(status_code=404, detail="场景不存在")
    obj.reference_asset_id = asset.id
    db.commit()
    return {"linked": asset_id, "to": entity_id}


__all__ = [
    "AUDIO_EXT_BY_MIME",
    "AUDIO_SUBDIR",
    "BGM_ASSET_TYPE",
    "EXT_BY_MIME",
    "SFX_ASSET_TYPE",
    "delete_asset",
    "get_asset",
    "get_asset_file",
    "is_audio_asset",
    "link_reference",
    "list_assets",
    "list_audio_assets",
    "list_sfx_assets",
    "media_path",
    "media_relative",
    "media_storage",
    "parse_sfx_tags",
    "resolve_asset_file",
    "safe_media_path",
    "save_audio_upload",
    "save_sfx_upload",
    "save_upload",
    "sfx_tags_of",
]
