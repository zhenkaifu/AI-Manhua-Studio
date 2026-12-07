"""音频素材（整集导出 BGM）的对外结构。"""

from pydantic import BaseModel

from app.schemas.asset import AssetOut


class AudioAssetOut(AssetOut):
    """在通用 ``AssetOut`` 之上补音频特有字段。

    * ``file_size``：真实文件大小（读不到时为 ``None``，绝不编造）；
    * ``is_audio``：服务端判定结果，前端据此过滤下拉项。
    """

    file_size: int | None = None
    is_audio: bool = True


class SfxAssetOut(AudioAssetOut):
    """音效（SFX）素材的对外结构。

    * ``tags``：服务端解析出的标签列表，镜头 ``sfx_tags`` 就是按这些
      标签在音效库里做命中匹配（见 ``app.services.sfx_service``）。
    """

    tags: list[str] = []
