"""配音时长同步相关的响应模型（Pydantic v2）。

为什么要显式建模而不直接返回 ``dict``：
    「配音时长 ↔ 镜头时长」是前端要展示、要触发的关键数据。字段名与语义
    一旦漂移（例如 ``delta`` 的正负含义被误解），创作者就会按错误方向改剧本。
    这里把三个数字的含义写死在 schema 的 ``description`` 里：

        * ``voice_duration``          —— ffprobe 实测的音频时长（秒）；
        * ``suggested_duration``      —— 实测时长 + 尾部停顿（浮点秒）；
        * ``suggested_shot_duration`` —— 取整后的建议镜头时长（真正会写入的值）；
        * ``duration_delta``          —— ``suggested_shot_duration - shot_duration``，
          **正数表示镜头需要拉长**（台词比剧本长），负数表示镜头有余量。

所有字段都可能为 ``None``：ffprobe 不可用时绝不猜测时长，前端应显示
「时长未知」并给出可操作提示。
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ShotVoiceTiming(BaseModel):
    """单个镜头的配音时长与镜头时长对齐情况。"""

    shot_id: str = Field(..., description="分镜 ID")
    shot_index: int = Field(..., description="分镜在同一集中的序号")
    shot_duration: int = Field(..., description="当前剧本里的镜头时长（秒）")
    voice_id: str | None = Field(default=None, description="参与计算的配音版本 ID")
    voice_version: int | None = Field(default=None, description="配音版本号")
    voice_duration: float | None = Field(
        default=None, description="ffprobe 实测配音时长（秒）；探测失败为 null"
    )
    suggested_duration: float | None = Field(
        default=None, description="建议镜头时长 = 配音时长 + 尾部停顿（秒，浮点）"
    )
    suggested_shot_duration: int | None = Field(
        default=None,
        description="取整后的建议镜头时长，即同步按钮会写入 Shot.duration 的值",
    )
    duration_delta: float | None = Field(
        default=None,
        description="suggested_shot_duration - shot_duration；正数表示镜头需要拉长",
    )
    needs_sync: bool = Field(
        default=False, description="当前镜头时长与建议整数时长是否不一致"
    )
    voice_is_selected: bool = Field(
        default=False, description="参与计算的版本是否为人工选定稿"
    )
    voice_fell_back: bool = Field(
        default=False, description="是否因未选定稿而回退到最新版本"
    )


class ShotVoiceTimingOut(ShotVoiceTiming):
    """单镜头时长总览接口的完整响应。"""

    episode_id: str = Field(..., description="所属剧集 ID")
    dialogue: str | None = Field(default=None, description="台词原文（完整保留）")
    speaker: str | None = Field(default=None, description="台词说话人")
    voice_tail_padding: float = Field(
        ..., description="建议时长里预留的尾部停顿（秒）"
    )
    timing_tolerance: float = Field(..., description="判定「已同步」的容差（秒）")
    notice: str | None = Field(
        default=None, description="缺配音/缺时长等可操作的中文提示"
    )


class EpisodeVoiceTimingOut(BaseModel):
    """整集时长总览：逐镜明细 + 汇总，供时长同步工作台一次渲染。"""

    episode_id: str
    title: str | None = None
    timing_tolerance: float
    voice_tail_padding: float
    voiced_count: int = Field(..., description="已有实测配音时长的镜头数")
    needs_sync_count: int = Field(..., description="建议同步镜头时长的镜头数")
    suggested_total_duration: float = Field(
        ...,
        description=(
            "仅统计「已有实测配音」镜头的建议时长之和（秒）；"
            "与 shot_total_duration 同口径，便于逐镜对照"
        ),
    )
    shot_total_duration: int = Field(
        ...,
        description=(
            "仅统计「已有实测配音」镜头的当前剧本时长之和（秒）；"
            "**不是**整集总时长，前端不得当作成片时长展示"
        ),
    )
    episode_total_duration: int = Field(
        ...,
        description=(
            "整集全部镜头的剧本时长之和（秒），即当前剧本的成片总时长口径；"
            "没有配音的镜头也计入"
        ),
    )
    shots: list[ShotVoiceTiming]


class DurationSyncResult(ShotVoiceTiming):
    """单镜头时长同步的结果（``dry_run=true`` 时只预览不落库）。"""

    previous_duration: int = Field(..., description="同步前的镜头时长")
    new_duration: int | None = Field(default=None, description="同步后的镜头时长")
    applied: bool = Field(..., description="是否真的写入了数据库")
    dry_run: bool = Field(..., description="是否为预览模式")
    skipped_reason: str | None = Field(
        default=None, description="未写入的原因（缺配音、已一致等）"
    )
    marked_outdated: bool | None = Field(
        default=None,
        description="已有图片/视频产物时置为 true，提示下游需要复核",
    )
    timing: ShotVoiceTiming | None = Field(
        default=None, description="写入后重新计算的时长对齐情况"
    )


class EpisodeDurationSyncOut(BaseModel):
    """整集时长同步结果：逐镜明细 + 成功/跳过清单。"""

    episode_id: str
    dry_run: bool
    shots: list[DurationSyncResult]
    applied_shot_ids: list[str]
    skipped_shot_ids: list[str]
    applied_count: int
    skipped_count: int


__all__ = [
    "DurationSyncResult",
    "EpisodeDurationSyncOut",
    "EpisodeVoiceTimingOut",
    "ShotVoiceTiming",
    "ShotVoiceTimingOut",
]
