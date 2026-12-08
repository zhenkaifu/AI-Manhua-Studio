import json
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree

from fastapi import APIRouter, Body, Depends, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.database.connection import get_db
from app.database.models import Episode, Shot
from app.services import episode_service, production_service, project_service, workflow_service

router = APIRouter(tags=["production-workflow"])


class NovelTextRequest(BaseModel):
    name: str = "未命名小说"
    text: str


class ResumeRequest(BaseModel):
    stage: int
    episode_id: str | None = None


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
    def handle_data(self, data):
        if data.strip():
            self.parts.append(data.strip())


def read_novel_upload(file: UploadFile) -> str:
    suffix = Path(file.filename or "").suffix.lower()
    data = file.file.read()
    if len(data) > 30 * 1024 * 1024:
        raise ValueError("文档不能超过 30 MB")
    if suffix in (".txt", ".md"):
        for encoding in ("utf-8-sig", "gb18030", "utf-16"):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise ValueError("TXT / Markdown 编码无法识别")
    if suffix == ".docx":
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as archive:
            root = ElementTree.fromstring(archive.read("word/document.xml"))
        return "\n".join(node.text or "" for node in root.iter() if node.tag.endswith("}t"))
    if suffix == ".epub":
        parts = []
        with zipfile.ZipFile(__import__("io").BytesIO(data)) as archive:
            for name in archive.namelist():
                if name.lower().endswith((".xhtml", ".html", ".htm")):
                    parser = _HTMLText()
                    parser.feed(archive.read(name).decode("utf-8", errors="ignore"))
                    parts.extend(parser.parts)
        return "\n\n".join(parts)
    if suffix == ".pdf":
        from pypdf import PdfReader
        reader = PdfReader(__import__("io").BytesIO(data))
        return "\n\n".join(page.extract_text() or "" for page in reader.pages)
    raise ValueError("仅支持 TXT、Markdown、DOCX、EPUB、PDF")


@router.get("/dashboard")
def dashboard(db: Session = Depends(get_db)):
    return workflow_service.dashboard(db)


@router.get("/projects/{project_id}/workflow")
def get_workflow(project_id: str, db: Session = Depends(get_db)):
    return workflow_service.project_workflow(db, project_id)


@router.post("/projects/{project_id}/resume")
def resume_project(project_id: str, data: ResumeRequest, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, data.stage)
    project = workflow_service.get_project(db, project_id)
    project.current_stage = data.stage
    project.last_active_episode_id = data.episode_id
    db.commit()
    return workflow_service.project_workflow(db, project_id)


@router.get("/projects/{project_id}/workflow/{stage}")
def get_stage(project_id: str, stage: int, episode_id: str | None = None, db: Session = Depends(get_db)):
    global_state = workflow_service.get_state(db, project_id, stage)
    result = workflow_service.state_out(global_state, workflow_service.is_unlocked(db, project_id, stage))
    if episode_id:
        episode_state = workflow_service.get_state(db, project_id, stage, episode_id)
        result["episode_state"] = workflow_service.state_out(episode_state, result["unlocked"])
    return result


@router.put("/projects/{project_id}/workflow/{stage}")
def save_stage(project_id: str, stage: int, content: dict = Body(...), episode_id: str | None = None, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, stage)
    if stage == 2:
        production_service.sync_plan_episodes(db, project_id, content)
    if stage == 4 and isinstance(content.get("scenes"), list):
        content["total_duration"] = sum(max(0, int(scene.get("duration_seconds", 0) or 0)) for scene in content["scenes"])
    return workflow_service.save_content(db, project_id, stage, content, episode_id)


@router.post("/projects/{project_id}/workflow/{stage}/reject")
def reject_stage(project_id: str, stage: int, episode_id: str | None = None, note: str | None = Body(None), db: Session = Depends(get_db)):
    return workflow_service.reject(db, project_id, stage, episode_id, note)


@router.post("/projects/{project_id}/workflow/{stage}/approve")
def approve_stage(project_id: str, stage: int, episode_id: str | None = None, note: str | None = Body(None), db: Session = Depends(get_db)):
    production_service.validate_approval(db, project_id, stage, episode_id)
    return workflow_service.approve(db, project_id, stage, episode_id, note)


@router.get("/production-states/{state_id}/revisions")
def get_revisions(state_id: str, db: Session = Depends(get_db)):
    return workflow_service.revisions(db, state_id)


@router.post("/projects/{project_id}/story-bible/import")
async def import_story_bible_file(project_id: str, file: UploadFile, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, 1)
    try:
        text = read_novel_upload(file)
    except Exception as exc:
        from fastapi import HTTPException
        raise HTTPException(422, str(exc))
    return await production_service.structure_story_document(
        db, project_id, file.filename or "设定文档", text,
    )


@router.post("/projects/{project_id}/episode-plan/import")
async def import_episode_plan_file(project_id: str, file: UploadFile, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, 2)
    try:
        text = read_novel_upload(file)
    except Exception as exc:
        from fastapi import HTTPException
        raise HTTPException(422, str(exc))
    return await production_service.import_major_events_document(
        db, project_id, file.filename or "大事件文档", text,
    )


@router.post("/projects/{project_id}/novel")
def import_novel_text(project_id: str, data: NovelTextRequest, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, 3)
    novel = production_service.parse_novel(data.text, data.name)
    project = project_service.get_project(db, project_id)
    project.novel_name = data.name
    db.commit()
    return workflow_service.save_content(db, project_id, 3, {"novel": novel}, note="导入小说")


@router.post("/projects/{project_id}/novel/import")
async def import_novel_file(project_id: str, file: UploadFile, db: Session = Depends(get_db)):
    workflow_service.require_unlocked(db, project_id, 3)
    try:
        text = read_novel_upload(file)
    except Exception as exc:
        from fastapi import HTTPException
        raise HTTPException(422, str(exc))
    name = Path(file.filename or "未命名小说").stem
    novel = production_service.parse_novel(text, name)
    project = project_service.get_project(db, project_id)
    project.novel_name = name
    db.commit()
    return workflow_service.save_content(db, project_id, 3, {"novel": novel}, note="上传小说文件")


@router.post("/projects/{project_id}/workflow/{stage}/generate")
async def generate_stage(project_id: str, stage: int, episode_id: str | None = None, db: Session = Depends(get_db)):
    if stage == 1:
        return await production_service.analyze_story(db, project_id)
    if stage == 2:
        return await production_service.generate_episode_plan(db, project_id)
    if stage == 4:
        if not episode_id:
            from fastapi import HTTPException
            raise HTTPException(400, "请选择剧集")
        return await production_service.generate_script(db, project_id, episode_id)
    if stage == 6:
        if not episode_id:
            from fastapi import HTTPException
            raise HTTPException(400, "请选择剧集")
        return await production_service.generate_storyboard(db, project_id, episode_id)
    from fastapi import HTTPException
    raise HTTPException(400, "该阶段没有 AI 生成操作")


class AiReviseRequest(BaseModel):
    instruction: str
    scope: str = "plan"  # plan | event | episode
    target_id: str | None = None


@router.post("/projects/{project_id}/workflow/2/ai-revise")
async def ai_revise_plan(project_id: str, data: AiReviseRequest, db: Session = Depends(get_db)):
    return await production_service.ai_revise_plan(
        db, project_id, data.instruction, data.scope, data.target_id
    )


@router.post("/projects/{project_id}/workflow/{stage}/review")
async def review_stage(project_id: str, stage: int, episode_id: str | None = None, db: Session = Depends(get_db)):
    if stage in (4, 6):
        return await production_service.review_content(db, project_id, stage, episode_id)
    if stage == 5:
        return production_service.asset_quality(db, project_id)
    if stage == 6:
        return production_service.storyboard_quality(db, episode_id)
    from fastapi import HTTPException
    raise HTTPException(400, "该阶段没有 AI 审阅操作")


@router.post("/projects/{project_id}/assets/extract-from-scripts")
async def extract_assets_from_scripts(project_id: str, db: Session = Depends(get_db)):
    return await production_service.extract_assets_from_scripts(db, project_id)


class GenerateMissingRequest(BaseModel):
    episode_id: str | None = None
    target_ids: list[str] | None = None
    model_name: str | None = None


@router.get("/projects/{project_id}/assets/missing-report")
def missing_report(project_id: str, episode_id: str | None = None, db: Session = Depends(get_db)):
    return production_service.missing_asset_report(db, project_id, episode_id)


@router.post("/projects/{project_id}/assets/generate-missing")
def generate_missing_assets(project_id: str, data: GenerateMissingRequest | None = None, db: Session = Depends(get_db)):
    payload = data or GenerateMissingRequest()
    return production_service.generate_missing_asset_images(
        db, project_id, episode_id=payload.episode_id, target_ids=payload.target_ids,
        model_name=payload.model_name,
    )


@router.get("/episodes/{episode_id}/storyboard-quality")
def storyboard_quality(episode_id: str, db: Session = Depends(get_db)):
    return production_service.storyboard_quality(db, episode_id)


@router.put("/shots/{shot_id}/production")
def update_shot(shot_id: str, values: dict = Body(...), db: Session = Depends(get_db)):
    """单镜原地更新。

    T18：白名单补上 ``lines`` / ``sfx``。此前只有分镜**导入**入口能落这两列，
    前端为了改一行台词被迫调 ``POST /projects/{pid}/episodes/import``——那个
    接口每次都新建一整集（新 Episode + 全新 Shot id），旧 id 立即失效，库内
    还会堆垃圾剧集。这里原地写同一个 Shot，id 不变、不产生任何新记录。

    ``lines`` 缺失（None）表示「本次不改音频行」，与 ``[]``（显式清空）必须
    区分开：否则只改时长/画面的保存会把已有台词行清空。
    """
    shot = episode_service.get_shot(db, shot_id)
    allowed = {
        "shot_index", "duration", "scene", "camera", "action", "dialogue",
        "visual_prompt", "custom_prompt", "custom_negative_prompt",
    }
    for key, value in values.items():
        if key in allowed:
            setattr(shot, key, value)
    if "characters" in values:
        shot.characters_json = json.dumps(values["characters"], ensure_ascii=False)

    audio_lines = None
    lines_touched = "lines" in values
    # 注意「字段存在」与 truthiness 是两件事：``lines: []`` 必须走**清空**分支，
    # 绝不能落进下面的归一化——``normalize_audio_lines([])`` 会按旧剧本兼容口径
    # 从 ``dialogue`` 回填一行，等于用户点了清空、台词又原样回来。
    # （本轮修复的真实缺陷：旧写法 ``values.get("lines") is not None`` 对 ``[]``
    # 恒为真，清空分支是死代码。）
    if lines_touched and values.get("lines") == []:
        # 只动音频行本身，绝不越权改展示字段。落库写空字符串而不是 ``[]``：
        #   1. 启动迁移的兼容回填只处理 ``NULL`` / ``[]`` 的老数据；``''`` 是作者
        #      亲手清空后留下的显式状态，必须区分，否则重启会把清空动作静默回滚；
        #   2. 读接口把「NULL / 空字符串 / []」统一归一化为 ``[]``（见
        #      episode_service._load_json_list），对外契约不变。
        shot.audio_lines_json = ""
    elif lines_touched and values.get("lines") is not None:
        # 归一化与导入路径**同一个函数**：非法 type / 空 text / 行内 voice /
        # 超限 → 中文 422，两条写入路径不可能漂移。
        # 旧镜头只给 dialogue 时按原口径包装成一行（那是「没传行」的兼容口径）。
        audio_lines = episode_service.normalize_audio_lines(
            values.get("lines"), dialogue=shot.dialogue
        )
        shot.audio_lines_json = json.dumps(audio_lines, ensure_ascii=False)
    # 显式 ``lines: null`` 与缺字段同义：本接口不替调用方做「清空」决定。
    # ``shot.dialogue`` 是展示用原文，只由上方 allowed 白名单里的显式传值决定，
    # 这里绝不顺手置 None——否则「清空台词行」会连带抹掉作者原文，并迫使前端
    # 每次保存都回传 dialogue 才能保住它（隐性契约）。
    sfx_tags = None
    if values.get("sfx") is not None or values.get("sfx_tags") is not None:
        raw_tags = values.get("sfx") if values.get("sfx") is not None else values.get("sfx_tags")
        sfx_tags = episode_service.normalize_sfx_tags(raw_tags)
        shot.sfx_tags_json = json.dumps(sfx_tags, ensure_ascii=False)
    if audio_lines and "dialogue" not in values:
        # dialogue 是下游的展示/派生字段：调用方显式给了 dialogue 就用它的原值
        # （与导入路径一致，不做冒号改写）；否则由**对白行**重新派生。
        #
        # 这里必须无条件重算：作者把镜头改成「只剩旁白」时，派生结果是 ``None``，
        # 旧实现只在 ``derived`` 为真时才赋值，于是过期的旧对白永远留在展示字段
        # 里（配音/字幕/导出都按 dialogue 判「有没有台词」，等于凭空多出一句）。
        # 与导入路径 episode_service.import_episode 的 ``derive_dialogue`` 口径一致。
        # 显式清空 ``lines: []`` 不走这里：那条路径只清音频行、不动作者原文。
        shot.dialogue = episode_service.derive_dialogue(audio_lines)
    shot.production_outdated = True
    db.commit()
    # 重新取一次：commit 之后归还给调用方/测试的 session 可能仍握着旧对象，
    # 直接复用会让读回的 lines「看起来没保存」。expire_all 后重新加载，保证
    # 接口返回的就是库里的真实值（前端据此刷新，不靠猜）。
    db.expire_all()
    return episode_service.get_shot_out(db, shot_id)


@router.post("/shots/{shot_id}/duplicate")
def duplicate_shot(shot_id: str, db: Session = Depends(get_db)):
    source = episode_service.get_shot(db, shot_id)
    shots = db.query(Shot).filter(Shot.episode_id == source.episode_id).order_by(Shot.shot_index).all()
    for shot in reversed(shots):
        if shot.shot_index > source.shot_index:
            shot.shot_index += 1
    copy = Shot(
        episode_id=source.episode_id, shot_index=source.shot_index + 1,
        duration=source.duration, scene=source.scene, camera=source.camera,
        characters_json=source.characters_json, action=source.action,
        dialogue=source.dialogue, visual_prompt=source.visual_prompt,
        production_outdated=True,
    )
    db.add(copy)
    db.commit()
    return episode_service.get_shot_out(db, copy.id)


@router.put("/episodes/{episode_id}/shots/reorder")
def reorder_shots(episode_id: str, shot_ids: list[str] = Body(...), db: Session = Depends(get_db)):
    shots = db.query(Shot).filter(Shot.episode_id == episode_id).all()
    by_id = {s.id: s for s in shots}
    if set(shot_ids) != set(by_id):
        from fastapi import HTTPException
        raise HTTPException(400, "镜头排序列表不完整")
    for index, shot_id in enumerate(shot_ids, 1):
        by_id[shot_id].shot_index = index
        by_id[shot_id].production_outdated = True
    db.commit()
    return episode_service.get_episode_detail(db, episode_id)


@router.get("/episodes/{episode_id}/readiness")
def readiness(episode_id: str, db: Session = Depends(get_db)):
    return production_service.package_validation(db, episode_id)


@router.get("/episodes/{episode_id}/production-package")
def production_package(episode_id: str, db: Session = Depends(get_db)):
    return production_service.build_production_package(db, episode_id)


@router.get("/episodes/{episode_id}/production-package/download")
def download_production_package(episode_id: str, db: Session = Depends(get_db)):
    """下载制作包：路径经存储抽象解析，越界 400 / 缺失 404（不冒 500 堆栈）。"""
    production_service.build_production_package(db, episode_id)
    path = production_service.resolve_production_package_path(episode_id)
    return FileResponse(path, media_type="application/json", filename=f"production_{episode_id}.json")
