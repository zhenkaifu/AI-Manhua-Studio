import json
import re
import uuid
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.core.paths import SCOPE_OUTPUT, TraversalPathError, get_storage
from app.database.models import Episode, Shot
from app.schemas.episode import AUDIO_LINE_TYPES, EpisodeImport

# 注意：``get_storage(SCOPE_OUTPUT)`` 必须在使用时调用，不能在模块加载期取成
# 常量——否则测试无法把剧本 JSON 重定向到 tmp_path，会污染作者真实 output/。
# 业务层也不再自己拼接 ``output_dir()``：落盘与解析都交给存储抽象，迁到对象
# 存储（S3/OSS）时只换后端实现，这里一行都不用改。

#: 剧本 JSON 在 ``SCOPE_OUTPUT`` 里的相对 key 前缀（历史文件为 ``episode_*.json``）。
SCRIPT_JSON_SUBDIR = "scripts"


#: 音效标签：小写英文短标签，只允许字母开头、字母数字与下划线。
_SFX_TAG_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
#: 每镜音效标签上限（Prompt 约定 0~3 个，落库时同样不收更多）。
MAX_SFX_TAGS = 3
#: 每镜音频行上限。超过即 422 **显式拒绝**（绝不静默截断台词），
#: 并把该数字下发给前端（`GET /shots/{id}/voices` 的 ``max_audio_lines``），
#: 避免前端再写死一份数字后与后端漂移（历史上音效上限就漂移成 6 vs 3）。
MAX_AUDIO_LINES = 12


def normalize_audio_lines(
    raw_lines: object, *, dialogue: str | None = None
) -> list[dict]:
    """把任意来源的音频行归一化成 ``[{"type","character","text"}]``。

    纯函数，不碰数据库、不改入参，落库与迁移回填共用同一口径：

    * ``raw_lines`` 为空（``None`` / 空列表）时：若给了 ``dialogue`` 字符串，
      按历史上「角色名：台词」的口径包装成**一条** dialogue 行（旧剧本兼容，
      行为与改造前完全一致）；没有说话人等可拆内容时退化为 ``character=None``。
    * ``type`` 只接受 ``dialogue`` / ``narration``（大小写与首尾空格会归一化），
      其它值一律拒绝——绝不静默改成 dialogue 或丢弃。
    * ``text`` 必须是字符串且去空白后非空；非字符串或空串一律拒绝。
    * ``dialogue`` 必须带 ``character``（说话人名），缺失即拒绝；``narration``
      的 ``character`` 保留可选（空串归一化为 ``None`` 表示纯旁白）。
    * 行内 ``voice``（该行单独指定的音色）**必须原样保留**：它是作者在面板里
      做的逐行决定，被丢弃就等于「保存后面板选的行音色立刻回滚」。空串 /
      非字符串视为「没指定」，不写该键，字段形状与旧数据保持一致。
    * 行数超过 :data:`MAX_AUDIO_LINES` 显式 422，文案里带上限数字。

    全部错误都以中文 ``HTTPException(422)`` 抛出，方便 API 直接透传。
    """
    if raw_lines is None or (isinstance(raw_lines, (list, tuple)) and not raw_lines):
        text_value = (dialogue or "").strip()
        if not text_value:
            return []
        # 延迟导入：voice_generation_service 反向依赖本模块的 get_shot，
        # 模块级导入会形成循环（与 episode_export_service 的做法一致）。
        from app.services.voice_generation_service import split_speaker

        speaker, line = split_speaker(text_value)
        return [{"type": "dialogue", "character": speaker, "text": line}]

    if not isinstance(raw_lines, (list, tuple)):
        raise HTTPException(status_code=422, detail="音频行 lines 必须是数组")

    if len(raw_lines) > MAX_AUDIO_LINES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"单个镜头最多 {MAX_AUDIO_LINES} 条音频行，"
                f"当前给了 {len(raw_lines)} 条"
            ),
        )

    normalized: list[dict] = []
    for index, item in enumerate(raw_lines, start=1):
        if not isinstance(item, dict):
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 条音频行格式非法：每行必须是对象",
            )
        line_type = item.get("type")
        if not isinstance(line_type, str) or not line_type.strip():
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 条音频行缺少 type，只能是 dialogue 或 narration",
            )
        line_type = line_type.strip().lower()
        if line_type not in AUDIO_LINE_TYPES:
            raise HTTPException(
                status_code=422,
                detail=(
                    f"第 {index} 条音频行的 type「{item.get('type')}」非法，"
                    "只能是 dialogue 或 narration"
                ),
            )

        text_value = item.get("text")
        if not isinstance(text_value, str) or not text_value.strip():
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 条音频行（{line_type}）的 text 必须是非空字符串",
            )
        text_value = text_value.strip()

        character = item.get("character")
        if character is not None and not isinstance(character, str):
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 条音频行的 character 必须是字符串或 null",
            )
        character = (character or "").strip() or None

        if line_type == "dialogue" and character is None:
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 条对白（dialogue）缺少 character 说话人",
            )
        row = {"type": line_type, "character": character, "text": text_value}
        # 行内音色原样保留（见 docstring）；非字符串或空白视为未指定。
        line_voice = item.get("voice")
        if isinstance(line_voice, str) and line_voice.strip():
            row["voice"] = line_voice.strip()
        normalized.append(row)
    return normalized


def derive_dialogue(lines: list[dict]) -> str | None:
    """从结构化音频行派生 ``Shot.dialogue``（**只收对白行**）。

    旁白 / 内心独白（``type="narration"``）绝不进入该字段：下游配音、字幕与
    导出都按 ``dialogue`` 判断「有没有台词」，把旁白混进来会直接改变旧行为。
    多条对白按「角色：台词」用 ``；`` 拼接，无对白返回 ``None``（与历史空值一致）。
    """
    parts: list[str] = []
    for line in lines:
        if line.get("type") != "dialogue":
            continue
        character = line.get("character")
        text = line.get("text") or ""
        parts.append(f"{character}：{text}" if character else text)
    return "；".join(p for p in parts if p) or None


def normalize_sfx_tags(raw_tags: object) -> list[str]:
    """把音效标签归一化为小写英文短标签数组（去重、保序、最多 3 个）。

    * 非字符串项直接拒绝（不猜它的含义）；
    * 大小写与首尾空白归一化，``door`` / ``Door`` 视为同一标签；
    * 不符合「小写英文短标签」格式（如 ``敲门声``）拒绝并给中文 422，
      而不是悄悄丢掉——音效是产物的一部分，不能静默蒸发。
    """
    if raw_tags is None:
        return []
    if not isinstance(raw_tags, (list, tuple)):
        raise HTTPException(status_code=422, detail="音效标签 sfx 必须是数组")
    tags: list[str] = []
    for index, tag in enumerate(raw_tags, start=1):
        if not isinstance(tag, str):
            raise HTTPException(
                status_code=422,
                detail=f"第 {index} 个音效标签必须是字符串",
            )
        value = tag.strip().lower()
        if not value:
            continue
        if not _SFX_TAG_RE.match(value):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"第 {index} 个音效标签「{tag}」非法，"
                    "只能是小写英文短标签（如 rain、door、footstep）"
                ),
            )
        if value in tags:
            continue
        tags.append(value)
    if len(tags) > MAX_SFX_TAGS:
        raise HTTPException(
            status_code=422,
            detail=f"音效标签最多 {MAX_SFX_TAGS} 个，当前给了 {len(tags)} 个",
        )
    return tags


def _load_json_list(raw: str | None) -> list:
    """把库里的 JSON 文本列解析成数组；任何异常都退化为空数组。

    只用于**读**路径：历史库该列可能为 NULL，或早期手工写入过脏内容。
    读接口不能因此 500，落库路径则严格校验（见 normalize_audio_lines）。
    """
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def _shot_out(s: Shot) -> dict:
    return {
        "id": s.id,
        "episode_id": s.episode_id,
        "shot_index": s.shot_index,
        "duration": s.duration,
        "scene": s.scene,
        "camera": s.camera,
        "characters": json.loads(s.characters_json or "[]"),
        "action": s.action,
        "dialogue": s.dialogue,
        # T14：结构化音频行 / 音效标签，读取端解析失败时按空数组兜底
        # （历史库列可能为 NULL），绝不让脏 JSON 把整集接口打成 500。
        "lines": _load_json_list(s.audio_lines_json),
        "sfx_tags": _load_json_list(s.sfx_tags_json),
        "visual_prompt": s.visual_prompt,
        "custom_prompt": s.custom_prompt,
        "custom_negative_prompt": s.custom_negative_prompt,
        "production_outdated": s.production_outdated,
    }


def _episode_out(db: Session, e: Episode, *, include_shots: bool = False) -> dict:
    """剧集摘要。

    ``include_shots=True`` 时附带按 ``shot_index`` 排序的分镜明细，供
    「新建/导入剧集」这类立刻要操作镜头的入口直接使用；列表接口不查分镜，
    保持原有的轻量返回（``shots`` 为空列表）。
    """
    shots = (
        db.query(Shot)
        .filter(Shot.episode_id == e.id)
        .order_by(Shot.shot_index)
        .all()
    )
    return {
        "id": e.id,
        "project_id": e.project_id,
        "episode_number": e.episode_number,
        "title": e.title,
        "summary": e.summary,
        "plan": json.loads(e.plan_json or "{}"),
        "shot_count": len(shots),
        "total_duration": sum(s.duration for s in shots),
        "shots": [_shot_out(s) for s in shots] if include_shots else [],
        "created_at": e.created_at,
    }


def list_episodes(db: Session, project_id: str) -> list[dict]:
    rows = (
        db.query(Episode)
        .filter(Episode.project_id == project_id)
        .order_by(Episode.created_at)
        .all()
    )
    return [_episode_out(db, e) for e in rows]


def get_episode(db: Session, episode_id: str) -> Episode:
    e = db.get(Episode, episode_id)
    if not e:
        raise HTTPException(status_code=404, detail="剧集不存在")
    return e


def get_episode_detail(db: Session, episode_id: str) -> dict:
    e = get_episode(db, episode_id)
    return _episode_out(db, e, include_shots=True)


def save_episode(
    db: Session,
    project_id: str,
    data: EpisodeImport,
    json_payload: dict | None = None,
) -> dict:
    """把一集剧本（含分镜）写入数据库，同时保留 Phase 1 的 JSON 文件。"""
    e = Episode(
        project_id=project_id,
        episode_number=data.episode,
        title=data.title,
        summary=data.summary,
        source_novel=(data.source_novel or "")[:500] or None,
    )
    db.add(e)
    db.flush()

    for shot in data.shots:
        # T14：先归一化结构化音频行（非法 type / 空 text / 非字符串项 → 中文 422），
        # 再由**对白行**派生 dialogue；旧剧本只给 dialogue 字符串时，
        # normalize_audio_lines 会按原口径包装成一条 dialogue 行，行为不变。
        audio_lines = normalize_audio_lines(shot.lines, dialogue=shot.dialogue)
        dialogue = derive_dialogue(audio_lines)
        legacy_dialogue = (shot.dialogue or "").strip()
        derived_from_dialogue_only = not shot.lines
        if derived_from_dialogue_only and legacy_dialogue:
            # 旧路径（只有 dialogue 字符串）必须与改造前**逐字一致**：结构化
            # audio_lines 只是把原文拆成行，展示字段仍保留作者原文（例如原文用
            # "林清: 台词" 半角冒号时，派生会重排成全角，这里不做改写）。
            dialogue = legacy_dialogue
        elif dialogue is None and legacy_dialogue:
            # 兜底：lines 里的对白因故未能派生（例如全是旁白）而作者显式给了
            # dialogue 时，仍保留作者原文，避免静默丢台词。
            dialogue = legacy_dialogue
        sfx_tags = normalize_sfx_tags(shot.sfx)
        db.add(
            Shot(
                episode_id=e.id,
                shot_index=shot.id,
                duration=shot.duration,
                scene=shot.scene,
                camera=shot.camera,
                characters_json=json.dumps(shot.characters, ensure_ascii=False),
                action=shot.action,
                dialogue=dialogue,
                audio_lines_json=json.dumps(audio_lines, ensure_ascii=False),
                sfx_tags_json=json.dumps(sfx_tags, ensure_ascii=False),
                visual_prompt=shot.visual_prompt,
            )
        )

    # 保留原始 JSON 文件（Phase 1 的既有行为）：落盘只走存储抽象，
    # 库里只存相对 key，避免把「本地磁盘绝对路径」写进业务数据。
    file_id = uuid.uuid4().hex[:8]
    rel_key = f"{SCRIPT_JSON_SUBDIR}/episode_{data.episode:03d}_{file_id}.json"
    payload = json_payload if json_payload is not None else data.model_dump()
    get_storage(SCOPE_OUTPUT).write_text(
        rel_key, json.dumps(payload, ensure_ascii=False, indent=2)
    )
    e.json_path = rel_key

    db.commit()
    db.refresh(e)
    # 回传落库后的分镜（含真实 shot id），调用方可立即据此配音/生图。
    return _episode_out(db, e, include_shots=True)


def _locate_legacy_json(storage, absolute: Path) -> Path:
    """历史绝对路径 → 当前输出根内的真实路径（越界则抛 :class:`TraversalPathError`）。

    规则：**只认落在当前输出根之内的绝对路径**。若作者换过机器 / 挪过
    ``output`` 目录，则按文件名在当前输出根（含 ``scripts/`` 子目录）里再找一次，
    找到就用新的位置——既救活历史数据，又绝不允许 ``json_path`` 变成读取
    ``output/`` 之外任意文件的把手。
    """
    root = Path(storage.root).expanduser().resolve()
    resolved = absolute.expanduser().resolve()
    if resolved == root or root in resolved.parents:
        return resolved
    for candidate in (root / resolved.name, root / SCRIPT_JSON_SUBDIR / resolved.name):
        if candidate.is_file():
            return candidate
    raise TraversalPathError("剧本 JSON 路径超出输出根目录，已拒绝该请求")


def resolve_episode_json_path(episode: Episode) -> Path | None:
    """把 ``Episode.json_path`` 解析成真实文件路径，兼容历史绝对路径记录。

    为什么要单独一个函数：
        * 本轮起新写入的是 ``scripts/episode_001_ab12cd34.json`` 这样的**相对 key**
          （存储抽象说了算，迁对象存储后仍可用），业务层不再拼 ``output_dir()``；
        * 库里还留着早期版本的**绝对路径**（``<项目根>/output/episode_*.json``），
          作者的历史项目必须还能打开，不能因为换了存储抽象就把老数据判死。

    返回与异常契约（供 API 直接透传，绝不让异常堆栈冒成 500）：
        * 文件存在 → 真实 ``Path``；
        * ``json_path`` 为空 → ``None``（调用方按「本集没有剧本快照」处理）；
        * 路径越界（``..`` / 根外绝对路径）→ 中文 ``HTTPException(400)``；
        * 记录存在但文件已丢失 → 中文 ``HTTPException(404)``。
    """
    raw = (episode.json_path or "").strip()
    if not raw:
        return None
    storage = get_storage(SCOPE_OUTPUT)
    key = Path(raw).as_posix()
    try:
        if Path(key).is_absolute():
            path = _locate_legacy_json(storage, Path(key))
        else:
            path = storage.path(key)
    except TraversalPathError as exc:
        raise HTTPException(
            status_code=400, detail=f"剧本 JSON 路径无效：{exc}"
        ) from None
    if not storage.exists(path):
        raise HTTPException(
            status_code=404, detail="剧本 JSON 文件已丢失，请重新生成或重新导入该集"
        )
    return path


def get_shot(db: Session, shot_id: str) -> Shot:
    s = db.get(Shot, shot_id)
    if not s:
        raise HTTPException(status_code=404, detail="分镜不存在")
    return s


def get_shot_out(db: Session, shot_id: str) -> dict:
    return _shot_out(get_shot(db, shot_id))
