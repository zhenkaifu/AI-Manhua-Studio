from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.database.models import (
    ApprovalRecord, Asset, AutopilotRun, Character, Episode, EpisodeExport,
    Extraction, GenerationJob, ProductionRevision, ProductionState, Project,
    Prop, Scene, Shot,
)
from app.schemas.project import ProjectCreate, ProjectUpdate
from app.services import shot_cleanup


def list_projects(db: Session) -> list[Project]:
    return db.query(Project).order_by(Project.created_at).all()


def get_project(db: Session, project_id: str) -> Project:
    p = db.get(Project, project_id)
    if not p:
        raise HTTPException(status_code=404, detail="项目不存在")
    return p


def create_project(db: Session, data: ProjectCreate) -> Project:
    p = Project(
        name=data.name,
        description=data.description,
        visual_style=data.visual_style,
    )
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


def update_project(db: Session, project_id: str, data: ProjectUpdate) -> Project:
    p = get_project(db, project_id)
    for key, value in data.model_dump(exclude_unset=True).items():
        setattr(p, key, value)
    db.commit()
    db.refresh(p)
    return p


def delete_project(db: Session, project_id: str) -> dict:
    """确认删除后清理项目域数据，不影响其他项目。

    删除顺序严格遵守外键依赖（SQLite 已开启 ``PRAGMA foreign_keys=ON``）：

        autopilot_runs → episode_exports → 镜头子版本表 → shots
        → generation_jobs → episodes → 其余项目域数据 → projects

    历史 bug：早期实现只删 ``shot_images`` / ``shot_entity_links``，后来新增的
    ``shot_voices``、``shot_videos``、``episode_exports``、``autopilot_runs``
    仍然指向 ``generation_jobs`` / ``episodes``，导致删项目时抛
    ``(sqlite3.IntegrityError) FOREIGN KEY constraint failed``。
    镜头子版本表统一交给 :mod:`app.services.shot_cleanup`，避免此处再次漏删。
    """
    p = get_project(db, project_id)
    episode_ids = [r[0] for r in db.query(Episode.id).filter(Episode.project_id == project_id).all()]
    state_ids = [r[0] for r in db.query(ProductionState.id).filter(ProductionState.project_id == project_id).all()]
    if state_ids:
        db.query(ProductionRevision).filter(ProductionRevision.state_id.in_(state_ids)).delete(synchronize_session=False)
    db.query(ApprovalRecord).filter(ApprovalRecord.project_id == project_id).delete(synchronize_session=False)
    db.query(ProductionState).filter(ProductionState.project_id == project_id).delete(synchronize_session=False)

    # 1. 自托管运行记录 → 成片版本：两者都指向 episodes / generation_jobs，
    #    且 autopilot_runs.export_id 还指向 episode_exports，必须自内向外删。
    db.query(AutopilotRun).filter(AutopilotRun.project_id == project_id).delete(synchronize_session=False)
    db.query(EpisodeExport).filter(EpisodeExport.project_id == project_id).delete(synchronize_session=False)

    if episode_ids:
        shot_ids = [r[0] for r in db.query(Shot.id).filter(Shot.episode_id.in_(episode_ids)).all()]
        if shot_ids:
            # 2. 镜头版本表（含 shot_voices / shot_videos）先删，再删 shots。
            shot_cleanup.purge_shot_dependents(db, shot_ids)
            db.query(Shot).filter(Shot.id.in_(shot_ids)).delete(synchronize_session=False)

    # 3. 清空本项目全部生成任务。必须早于 episodes —— 整集导出任务的
    #    ``shot_id`` 为 NULL，不会被上面的镜头级清理带走，但它仍然引用
    #    ``episodes.id``，留在后面会拦住 DELETE FROM episodes。
    #    此时指向 generation_jobs 的 episode_exports / shot_* 都已被删除。
    db.query(GenerationJob).filter(GenerationJob.project_id == project_id).delete(synchronize_session=False)

    if episode_ids:
        db.query(Episode).filter(Episode.id.in_(episode_ids)).delete(synchronize_session=False)

    db.query(Extraction).filter(Extraction.project_id == project_id).delete(synchronize_session=False)
    db.query(Character).filter(Character.project_id == project_id).update({"reference_asset_id": None})
    db.query(Scene).filter(Scene.project_id == project_id).update({"reference_asset_id": None})
    db.query(Prop).filter(Prop.project_id == project_id).update({"reference_asset_id": None})
    db.query(Prop).filter(Prop.project_id == project_id).delete(synchronize_session=False)
    db.query(Character).filter(Character.project_id == project_id).delete(synchronize_session=False)
    db.query(Scene).filter(Scene.project_id == project_id).delete(synchronize_session=False)
    db.query(Asset).filter(Asset.project_id == project_id).delete(synchronize_session=False)
    db.delete(p)
    db.commit()
    return {"deleted": project_id}
