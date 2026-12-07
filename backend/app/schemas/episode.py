from datetime import datetime

from pydantic import BaseModel, field_validator


#: 允许的音频行类型：对白 / 旁白（角色内心独白也归入 narration）。
AUDIO_LINE_TYPES = ("dialogue", "narration")


class AudioLineIn(BaseModel):
    """逐镜结构化音频行（T14）。

    * ``type="dialogue"``：对白，必须带 ``character``（说话人名）。
    * ``type="narration"``：旁白；``character`` 为 ``None`` 表示纯旁白，
      非空表示该角色的内心独白。

    结构上的强约束（type 非法、text 为空等）统一由
    :func:`app.services.episode_service.normalize_audio_lines` 做归一化/拒绝，
    以便在落库前给出统一的中文 422 错误；这里只描述字段，避免两处口径漂移。
    """

    type: str = "dialogue"
    character: str | None = None
    text: str = ""


class ShotIn(BaseModel):
    """与 Phase 1 剧本 JSON 中的镜头结构一致。"""

    id: int
    duration: int
    scene: str = ""
    camera: str = ""
    characters: list[str] = []
    action: str = ""
    dialogue: str = ""
    # T14：结构化音频行与音效标签（均可选；缺省时按 dialogue 兼容包装）。
    # 这里声明为「结构化音频行字典列表」：落库前的严格校验统一收敛在
    # ``episode_service.normalize_audio_lines``（给出中文 422），避免 schema 与
    # 服务层两套口径。已构造的 :class:`AudioLineIn` 会被归一成 dict。
    lines: list[dict] | None = None
    sfx: list[str] | None = None
    visual_prompt: str = ""

    @field_validator("lines", mode="before")
    @classmethod
    def _coerce_audio_lines(cls, value):
        """只做形状归一（Pydantic 行对象 → dict），语义校验交给服务层纯函数。"""
        if value is None:
            return None
        if isinstance(value, AudioLineIn):
            return [value.model_dump()]
        if isinstance(value, (list, tuple)):
            return [
                item.model_dump() if isinstance(item, AudioLineIn) else item
                for item in value
            ]
        return value


class EpisodeImport(BaseModel):
    episode: int = 1
    title: str
    summary: str = ""
    shots: list[ShotIn]
    source_novel: str | None = None


class EpisodeGenerateRequest(BaseModel):
    novel: str


class ShotOut(BaseModel):
    id: str
    episode_id: str
    shot_index: int
    duration: int
    scene: str | None
    camera: str | None
    characters: list[str]
    action: str | None
    dialogue: str | None
    # T14：结构化音频行与音效标签。``dialogue`` 仍是派生展示字段（只含对白行），
    # 旁白/内心独白只出现在 ``lines`` 里，两者互不污染。
    lines: list[AudioLineIn] = []
    sfx_tags: list[str] = []
    visual_prompt: str | None


class EpisodeOut(BaseModel):
    id: str
    project_id: str
    episode_number: int
    title: str
    summary: str | None
    shot_count: int
    total_duration: int
    # 新建/导入剧集时直接回传落库后的分镜（含真实 shot id），
    # 调用方无需再补一次 GET /episodes/{id} 才能拿到镜头 ID。
    # 列表接口不查分镜，故默认空列表，保持向后兼容。
    shots: list[ShotOut] = []
    created_at: datetime


class EntityLinkOut(BaseModel):
    id: str
    shot_id: str
    entity_type: str
    entity_id: str | None
    entity_name: str | None  # 关联到的角色/场景当前名字
    reference_asset_id: str | None
    mention_text: str
    match_method: str
    confidence: float | None
    status: str


class ShotLinksUpdate(BaseModel):
    """手动整体替换一个分镜的关联（保留 mention_text）。"""

    links: list[dict]  # [{entity_type, entity_id|null, mention_text, status}]


class ResolveRequest(BaseModel):
    mention_text: str
    entity_type: str  # character / scene
    action: str  # link / create / ignore
    entity_id: str | None = None  # action=link 时必填
    name: str | None = None  # action=create 时使用，默认用 mention_text
