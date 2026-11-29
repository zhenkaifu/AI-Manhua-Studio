"""角色相关的 Pydantic 模型。

T2 新增 ``default_voice``（角色默认 Edge-TTS 音色）：
    * 该字段属于「角色档案」，可读写、可持久化，空值表示跟随
      ``backend/.env`` 的全局默认音色；
    * 具体音色**不在代码里写死**：合法清单由 ``/voice-voices`` 接口提供；
    * 格式校验放在 service 层（:func:`normalize_voice_name`），这样非法输入
      返回的是可操作的中文 400，而不是嵌套的 pydantic 422 错误列表。
"""

from datetime import datetime

from pydantic import BaseModel, Field

#: 角色默认音色的最大长度，与 ``characters.default_voice`` 列宽保持一致。
VOICE_NAME_MAX_LENGTH = 100


def normalize_voice_name(value: str | None) -> str | None:
    """规范化角色默认音色：空字符串 → ``None``（表示跟随全局默认）。

    非法形态抛 ``ValueError``（中文原因），由 service 转成 400，
    **绝不静默替换成某个具体音色**——否则作者会以为自己设定的声音生效了，
    实际听到的却是别人的声音。

    这里只校验「形态」，不校验「是否存在于 Edge-TTS 清单」：真实清单在网络
    侧，离线时无法确认；写死白名单会让自定义/新增音色无法使用。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) > VOICE_NAME_MAX_LENGTH:
        raise ValueError(
            f"音色名过长（最多 {VOICE_NAME_MAX_LENGTH} 字符），"
            "应形如 zh-CN-YunxiNeural"
        )
    if not all(ch.isalnum() or ch in "-_." for ch in text):
        raise ValueError(
            f"音色名格式无效（收到：{value!r}），应形如 zh-CN-YunxiNeural"
        )
    if text.count("-") < 2:
        raise ValueError(
            f"音色名格式无效（收到：{value!r}），"
            "Edge-TTS 音色应形如 zh-CN-YunxiNeural（语种-地区-音色）"
        )
    return text


class CharacterBase(BaseModel):
    name: str = Field(..., description="角色名")
    aliases: list[str] = []
    age_description: str | None = None
    appearance: str | None = None
    hairstyle: str | None = None
    clothing: str | None = None
    personality: str | None = None
    voice_style: str | None = Field(
        default=None, description="自由文本的声音风格描述，供 Prompt/人工参考"
    )
    default_voice: str | None = Field(
        default=None,
        description=(
            "该角色配音默认使用的 Edge-TTS 音色 ShortName（如 zh-CN-YunxiNeural）；"
            "留空表示跟随 backend/.env 的全局默认音色"
        ),
    )
    visual_prompt: str | None = None
    negative_prompt: str | None = None
    status: str = "draft"


class CharacterCreate(CharacterBase):
    pass


class CharacterUpdate(BaseModel):
    name: str | None = None
    aliases: list[str] | None = None
    age_description: str | None = None
    appearance: str | None = None
    hairstyle: str | None = None
    clothing: str | None = None
    personality: str | None = None
    voice_style: str | None = None
    default_voice: str | None = None
    visual_prompt: str | None = None
    negative_prompt: str | None = None
    status: str | None = None


class CharacterOut(CharacterBase):
    id: str
    project_id: str
    reference_asset_id: str | None
    created_at: datetime
    updated_at: datetime

    model_config = {"from_attributes": True}


__all__ = [
    "VOICE_NAME_MAX_LENGTH",
    "CharacterBase",
    "CharacterCreate",
    "CharacterOut",
    "CharacterUpdate",
    "normalize_voice_name",
]
