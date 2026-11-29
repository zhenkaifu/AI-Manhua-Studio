"""角色档案服务层。

T2 新增「角色默认音色」（``default_voice``）：
    * 持久化在 ``characters.default_voice``（``String(100)``，可空）；
    * 分镜配音未显式指定 ``voice`` 时，配音服务按
      「显式指定 → 角色默认音色 → backend/.env 全局默认」逐级回退，
      回退结果仍会被冻结进 ``GenerationJob`` 快照，排队期间改档案不影响已提交任务；
    * 本模块只做档案校验与存取，不碰 TTS 协议（那属于 ``app/providers/``）。
"""

import json

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.database.models import Character
from app.schemas.character import CharacterCreate, CharacterUpdate, normalize_voice_name


def _serialize(c: Character) -> dict:
    return {
        "id": c.id,
        "project_id": c.project_id,
        "name": c.name,
        "aliases": json.loads(c.aliases or "[]"),
        "age_description": c.age_description,
        "appearance": c.appearance,
        "hairstyle": c.hairstyle,
        "clothing": c.clothing,
        "personality": c.personality,
        "voice_style": c.voice_style,
        # 角色默认音色：分镜配音未显式指定 voice 时的回退来源（可读写）
        "default_voice": c.default_voice,
        "visual_prompt": c.visual_prompt,
        "negative_prompt": c.negative_prompt,
        "reference_asset_id": c.reference_asset_id,
        "status": c.status,
        "created_at": c.created_at,
        "updated_at": c.updated_at,
    }


def _checked_voice(value: str | None) -> str | None:
    """校验角色默认音色，非法格式翻成可操作的中文 400。

    为什么不在 pydantic schema 里做：那样非法输入会返回嵌套的 422 错误列表，
    与项目其它写接口的「中文 400 + 可读原因」体验不一致；且空字符串需要被
    规范化成 ``None``（表示跟随全局默认）而不是一个空音色。
    """
    try:
        return normalize_voice_name(value)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def list_characters(db: Session, project_id: str) -> list[dict]:
    rows = (
        db.query(Character)
        .filter(Character.project_id == project_id)
        .order_by(Character.created_at)
        .all()
    )
    return [_serialize(c) for c in rows]


def get_character(db: Session, character_id: str) -> Character:
    c = db.get(Character, character_id)
    if not c:
        raise HTTPException(status_code=404, detail="角色不存在")
    return c


def get_character_out(db: Session, character_id: str) -> dict:
    return _serialize(get_character(db, character_id))


def default_voice_of(db: Session, character_id: str | None) -> str | None:
    """读取角色默认音色；角色不存在或未设置时返回 ``None``（绝不猜测）。

    单独抽成函数供配音服务复用，避免为了一个字段跨层调用 ``app/api/``。
    """
    if not character_id:
        return None
    row = db.get(Character, character_id)
    if not row:
        return None
    return (row.default_voice or "").strip() or None


def create_character(db: Session, project_id: str, data: CharacterCreate) -> dict:
    c = Character(
        project_id=project_id,
        name=data.name,
        aliases=json.dumps(data.aliases, ensure_ascii=False),
        age_description=data.age_description,
        appearance=data.appearance,
        hairstyle=data.hairstyle,
        clothing=data.clothing,
        personality=data.personality,
        voice_style=data.voice_style,
        default_voice=_checked_voice(data.default_voice),
        visual_prompt=data.visual_prompt,
        negative_prompt=data.negative_prompt,
        status=data.status,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    return _serialize(c)


def update_character(db: Session, character_id: str, data: CharacterUpdate) -> dict:
    c = get_character(db, character_id)
    patch = data.model_dump(exclude_unset=True)
    if "aliases" in patch:
        patch["aliases"] = json.dumps(patch["aliases"], ensure_ascii=False)
    if "default_voice" in patch:
        # 显式传空字符串 => 清空为「跟随全局默认」，而不是存一个空音色
        patch["default_voice"] = _checked_voice(patch["default_voice"])
    for key, value in patch.items():
        setattr(c, key, value)
    db.commit()
    db.refresh(c)
    return _serialize(c)


def delete_character(db: Session, character_id: str) -> dict:
    c = get_character(db, character_id)
    # 不删除引用图片本身，只解除关联，避免其他内容失去资产
    c.reference_asset_id = None
    db.delete(c)
    db.commit()
    return {"deleted": character_id}
