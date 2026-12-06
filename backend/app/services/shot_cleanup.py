"""镜头级联清理：按外键依赖顺序删除，避免 SQLite ``FOREIGN KEY constraint failed``。

为什么需要这个模块
------------------
``shots`` 与 ``generation_jobs`` 是两张被"版本表"广泛引用的父表：

    * ``shot_images``      → ``shot_id`` / ``generation_job_id``
    * ``shot_videos``      → ``shot_id`` / ``generation_job_id``
    * ``shot_voices``      → ``shot_id`` / ``generation_job_id``（P1 配音版本表）
    * ``shot_entity_links``→ ``shot_id``
    * ``episode_exports``  → ``generation_job_id``（只指向整集导出任务）

SQLite 在 ``PRAGMA foreign_keys=ON``（见 :mod:`app.database.connection`）下
会真的执行外键约束，因此删除顺序必须是"先删子表、再删父表"。

历史 bug：重新生成分镜时删除被淘汰的镜头，删除列表是在 ``shot_voices``
出现之前写死的，于是 ``DELETE FROM generation_jobs WHERE shot_id IN (...)``
撞上仍然存在的 ``shot_voices.generation_job_id``，整次分镜生成被回滚并报
``(sqlite3.IntegrityError) FOREIGN KEY constraint failed``。

设计约束
--------
1. **单一入口**：新增任何挂在 ``shots`` / ``generation_jobs`` 上的版本表，
   只需要改本模块的 ``_SHOT_SCOPED_TABLES``，所有删除路径自动跟上，
   不会再有"某条删除路径忘了新表"的漏删 bug。
2. **绝不顺带删除交付物**：``episode_exports`` 是"只增不改"的成片版本记录。
   整集导出任务的 ``shot_id`` 恒为 ``NULL``，因此本模块按 ``shot_id`` /
   ``target_id`` 精确匹配镜头任务时不会命中导出任务；即使某天出现非法引用，
   也宁可让外键报错（显式失败）而不是静默删掉用户已交付的成片记录。
"""

from __future__ import annotations

from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.database.models import (
    GenerationJob,
    ShotEntityLink,
    ShotImage,
    ShotVideo,
    ShotVoice,
)

#: 直接挂在 ``shots(id)`` 上的子表，**顺序即依赖顺序**。
#:
#: 三者都还带 ``generation_job_id`` 外键，所以必须在删除
#: ``generation_jobs`` 之前先删掉这些行，否则父表删除会被外键拦下。
_SHOT_SCOPED_TABLES = (ShotVoice, ShotVideo, ShotImage, ShotEntityLink)


def _unique(ids: list[str] | tuple[str, ...] | None) -> list[str]:
    """去重且丢弃空值，顺手保持稳定顺序（便于断言与日志）。"""
    if not ids:
        return []
    return [value for value in dict.fromkeys(ids) if value]


def purge_shot_dependents(db: Session, shot_ids: list[str] | tuple[str, ...]) -> dict[str, int]:
    """删除一批镜头的全部子记录及其生成任务，返回 ``表名 -> 删除行数``。

    调用方**不得**在同一个事务里先删 ``shots`` / ``generation_jobs``；
    正确用法是：先调用本函数，再删父表行。全程不 commit，事务边界留给调用方。
    """
    ids = _unique(shot_ids)
    if not ids:
        return {}

    removed: dict[str, int] = {}
    for model in _SHOT_SCOPED_TABLES:
        removed[model.__tablename__] = (
            db.query(model)
            .filter(model.shot_id.in_(ids))
            .delete(synchronize_session=False)
        )

    # 兼容历史数据：早期迁移只补了 target_id，个别行的 shot_id 可能为空，
    # 因此两个字段都匹配（id 前缀是 shot_，不会误伤角色/场景/导出任务）。
    job_filter = or_(GenerationJob.shot_id.in_(ids), GenerationJob.target_id.in_(ids))
    removed[GenerationJob.__tablename__] = (
        db.query(GenerationJob).filter(job_filter).delete(synchronize_session=False)
    )
    return removed


def purge_episode_shots(db: Session, episode_ids: list[str] | tuple[str, ...]) -> dict[str, int]:
    """删除一批剧集下所有镜头的子记录与生成任务（父表由调用方随后删除）。"""
    from app.database.models import Shot

    ids = _unique(episode_ids)
    if not ids:
        return {}
    shot_ids = [
        row[0]
        for row in db.query(Shot.id).filter(Shot.episode_id.in_(ids)).all()
    ]
    return purge_shot_dependents(db, shot_ids)
