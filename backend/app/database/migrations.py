"""数据库迁移集合。所有迁移幂等：可重复执行，失败事务回滚。"""

import json

from sqlalchemy import text

from app.database.connection import engine

# ---------- Sprint 6 Task 6.1：shot_images 版本管理 ----------

NEW_COLUMNS = {
    "version": "ALTER TABLE shot_images ADD COLUMN version INTEGER",
    "character_reference_asset_ids": (
        "ALTER TABLE shot_images ADD COLUMN character_reference_asset_ids "
        "TEXT NOT NULL DEFAULT '[]'"
    ),
    "scene_reference_asset_ids": (
        "ALTER TABLE shot_images ADD COLUMN scene_reference_asset_ids "
        "TEXT NOT NULL DEFAULT '[]'"
    ),
}


def migrate_shot_image_versions() -> dict:
    """执行迁移，返回统计信息。重复调用安全。"""
    with engine.begin() as conn:  # 事务：任何异常都会回滚
        existing = {
            r[1] for r in conn.execute(text("PRAGMA table_info(shot_images)"))
        }
        added = []
        for col, ddl in NEW_COLUMNS.items():
            if col not in existing:
                conn.execute(text(ddl))
                added.append(col)

        # 回填 version：按 created_at + id（稳定次级排序）在每个 shot 内顺序编号
        rows = conn.execute(
            text(
                "SELECT id, shot_id FROM shot_images WHERE version IS NULL "
                "ORDER BY shot_id, created_at, id"
            )
        ).all()
        next_version: dict[str, int] = {}
        for row_id, shot_id in rows:
            if shot_id not in next_version:
                cur = conn.execute(
                    text(
                        "SELECT MAX(version) FROM shot_images "
                        "WHERE shot_id = :sid AND version IS NOT NULL"
                    ),
                    {"sid": shot_id},
                ).scalar()
                next_version[shot_id] = (cur or 0) + 1
            conn.execute(
                text("UPDATE shot_images SET version = :v WHERE id = :rid"),
                {"v": next_version[shot_id], "rid": row_id},
            )
            next_version[shot_id] += 1

        # 校验：版本号必须在每个 shot 内唯一，否则回滚
        dups = conn.execute(
            text(
                "SELECT shot_id, version, COUNT(*) AS c FROM shot_images "
                "WHERE version IS NOT NULL "
                "GROUP BY shot_id, version HAVING c > 1"
            )
        ).all()
        if dups:
            raise RuntimeError(f"版本号重复，迁移回滚: {dups[:3]}")

        conn.execute(
            text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_shot_images_shot_version "
                "ON shot_images(shot_id, version)"
            )
        )

    return {"columns_added": added, "versions_backfilled": len(rows)}


# ---------- Sprint 6.5：Prompt 编辑与重新生成 ----------

S65_COLUMNS = {
    "shots": {
        "custom_prompt": "ALTER TABLE shots ADD COLUMN custom_prompt TEXT",
        "custom_negative_prompt": (
            "ALTER TABLE shots ADD COLUMN custom_negative_prompt TEXT"
        ),
    },
    "generation_jobs": {
        "reference_override": (
            "ALTER TABLE generation_jobs ADD COLUMN reference_override TEXT"
        ),
    },
}


def migrate_prompt_editing() -> dict:
    """Sprint 6.5 迁移：shots 加自定义 Prompt 列，generation_jobs 加参考图覆盖列。幂等。"""
    added = []
    with engine.begin() as conn:
        for table, cols in S65_COLUMNS.items():
            existing = {
                r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))
            }
            for col, ddl in cols.items():
                if col not in existing:
                    conn.execute(text(ddl))
                    added.append(f"{table}.{col}")
    return {"columns_added": added}


# ---------- 生成队列：真实进度 + 角色/场景任务 ----------

PROGRESS_COLUMNS = {
    "target_type": (
        "ALTER TABLE generation_jobs ADD COLUMN target_type VARCHAR(20) "
        "NOT NULL DEFAULT 'shot'"
    ),
    "target_id": "ALTER TABLE generation_jobs ADD COLUMN target_id VARCHAR(64)",
    "progress": (
        "ALTER TABLE generation_jobs ADD COLUMN progress INTEGER NOT NULL DEFAULT 0"
    ),
    "progress_message": (
        "ALTER TABLE generation_jobs ADD COLUMN progress_message VARCHAR(255)"
    ),
    "current_variation": (
        "ALTER TABLE generation_jobs ADD COLUMN current_variation INTEGER NOT NULL DEFAULT 0"
    ),
    "result_asset_id": (
        "ALTER TABLE generation_jobs ADD COLUMN result_asset_id VARCHAR(64)"
    ),
    "generation_model": (
        "ALTER TABLE generation_jobs ADD COLUMN generation_model VARCHAR(500) "
        "NOT NULL DEFAULT 'unet:z_image_turbo_bf16.safetensors'"
    ),
}


def migrate_generation_progress() -> dict:
    """为现有数据库幂等添加通用任务与进度字段，并保留全部历史任务。"""
    added = []
    with engine.begin() as conn:
        info = conn.execute(text("PRAGMA table_info(generation_jobs)")).all()
        existing = {r[1] for r in info}
        for col, ddl in PROGRESS_COLUMNS.items():
            if col not in existing:
                conn.execute(text(ddl))
                added.append(col)
        conn.execute(
            text(
                "UPDATE generation_jobs SET target_id = shot_id "
                "WHERE target_type = 'shot' AND target_id IS NULL"
            )
        )
        conn.execute(
            text(
                "UPDATE generation_jobs SET progress = 100 "
                "WHERE status = 'completed' AND progress < 100"
            )
        )
        needs_nullable_rebuild = any(
            r[1] in ("episode_id", "shot_id") and r[3] for r in info
        )

    rebuilt = False
    if needs_nullable_rebuild:
        # SQLite 不能直接 DROP NOT NULL。新建表→复制→替换，原表和索引可完整恢复。
        columns = [
            "id", "project_id", "episode_id", "shot_id", "provider", "status",
            "prompt", "negative_prompt", "generation_model", "workflow_name", "variations", "seed",
            "width", "height", "steps", "attempts", "error_message", "created_at",
            "completed_at", "upscale", "reference_override", "target_type",
            "target_id", "progress", "progress_message", "current_variation",
            "result_asset_id",
        ]
        raw = engine.raw_connection()
        try:
            raw.execute("PRAGMA foreign_keys=OFF")
            raw.execute("BEGIN")
            raw.execute("""
                CREATE TABLE generation_jobs_new (
                    id VARCHAR(64) NOT NULL PRIMARY KEY,
                    project_id VARCHAR(64) NOT NULL,
                    episode_id VARCHAR(64),
                    shot_id VARCHAR(64),
                    provider VARCHAR(20) NOT NULL,
                    status VARCHAR(20) NOT NULL,
                    prompt TEXT NOT NULL,
                    negative_prompt TEXT,
                    generation_model VARCHAR(500) NOT NULL DEFAULT 'unet:z_image_turbo_bf16.safetensors',
                    workflow_name VARCHAR(50) NOT NULL,
                    variations INTEGER NOT NULL,
                    seed INTEGER NOT NULL,
                    width INTEGER NOT NULL,
                    height INTEGER NOT NULL,
                    steps INTEGER NOT NULL,
                    attempts INTEGER NOT NULL,
                    error_message TEXT,
                    created_at DATETIME NOT NULL,
                    completed_at DATETIME,
                    upscale INTEGER DEFAULT 2,
                    reference_override TEXT,
                    target_type VARCHAR(20) NOT NULL DEFAULT 'shot',
                    target_id VARCHAR(64),
                    progress INTEGER NOT NULL DEFAULT 0,
                    progress_message VARCHAR(255),
                    current_variation INTEGER NOT NULL DEFAULT 0,
                    result_asset_id VARCHAR(64),
                    FOREIGN KEY(project_id) REFERENCES projects(id),
                    FOREIGN KEY(episode_id) REFERENCES episodes(id),
                    FOREIGN KEY(shot_id) REFERENCES shots(id),
                    FOREIGN KEY(result_asset_id) REFERENCES assets(id)
                )
            """)
            column_sql = ", ".join(columns)
            raw.execute(
                f"INSERT INTO generation_jobs_new ({column_sql}) "
                f"SELECT {column_sql} FROM generation_jobs"
            )
            raw.execute("DROP TABLE generation_jobs")
            raw.execute("ALTER TABLE generation_jobs_new RENAME TO generation_jobs")
            for name, column in (
                ("project_id", "project_id"), ("episode_id", "episode_id"),
                ("shot_id", "shot_id"), ("target_type", "target_type"),
                ("target_id", "target_id"),
            ):
                raw.execute(
                    f"CREATE INDEX ix_generation_jobs_{name} "
                    f"ON generation_jobs({column})"
                )
            raw.commit()
            rebuilt = True
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.execute("PRAGMA foreign_keys=ON")
            raw.close()
    else:
        with engine.begin() as conn:
            for name in ("target_type", "target_id"):
                conn.execute(text(
                    f"CREATE INDEX IF NOT EXISTS ix_generation_jobs_{name} "
                    f"ON generation_jobs({name})"
                ))
    return {"columns_added": added, "table_rebuilt": rebuilt}


# ---------- Production Management System ----------

def migrate_production_system() -> dict:
    """添加项目恢复、剧集规划与阶段状态表；不修改既有图片和业务记录。"""
    from app.database.connection import Base
    from app.database.models import ApprovalRecord, ProductionRevision, ProductionState, Prop, ShotVideo

    added = []
    columns = {
        "projects": {
            "novel_name": "ALTER TABLE projects ADD COLUMN novel_name VARCHAR(255)",
            "current_stage": (
                "ALTER TABLE projects ADD COLUMN current_stage INTEGER NOT NULL DEFAULT 1"
            ),
            "last_active_episode_id": (
                "ALTER TABLE projects ADD COLUMN last_active_episode_id VARCHAR(64)"
            ),
        },
        "episodes": {
            "plan_json": "ALTER TABLE episodes ADD COLUMN plan_json TEXT",
        },
        "shots": {
            "production_outdated": (
                "ALTER TABLE shots ADD COLUMN production_outdated BOOLEAN NOT NULL DEFAULT 0"
            ),
        },
    }
    with engine.begin() as conn:
        for table, definitions in columns.items():
            existing = {r[1] for r in conn.execute(text(f"PRAGMA table_info({table})"))}
            for name, ddl in definitions.items():
                if name not in existing:
                    conn.execute(text(ddl))
                    added.append(f"{table}.{name}")
    Base.metadata.create_all(
        engine, tables=[ProductionState.__table__, ProductionRevision.__table__, ApprovalRecord.__table__, Prop.__table__, ShotVideo.__table__]
    )
    # 旧版本道具保存在阶段 JSON 中；首次升级时复制为可持续生成图片的资产档案。
    import json
    import uuid
    with engine.begin() as conn:
        rows = conn.execute(text(
            "SELECT DISTINCT project_id, content_json FROM production_states "
            "WHERE stage = 5 AND episode_id IS NULL"
        )).all()
        for project_id, content_json in rows:
            exists = conn.execute(text("SELECT 1 FROM props WHERE project_id = :pid LIMIT 1"), {"pid": project_id}).first()
            if exists:
                continue
            try:
                props = (json.loads(content_json or "{}").get("props") or [])
            except json.JSONDecodeError:
                props = []
            from datetime import datetime, timezone
            now = datetime.now(timezone.utc)
            for item in props:
                conn.execute(text(
                    "INSERT INTO props (id, project_id, name, description, narrative_significance, "
                    "visual_prompt, reference_asset_id, status, created_at, updated_at) "
                    "VALUES (:id, :pid, :name, :description, :significance, '', NULL, 'draft', :now, :now)"
                ), {"id": f"prop_{uuid.uuid4().hex[:12]}", "pid": project_id, "name": item.get("name", "未命名道具"), "description": item.get("description"), "significance": item.get("narrative_significance"), "now": now})
    return {"columns_added": added}


def migrate_story_first_workflow() -> dict:
    """一次性把七阶段数据映射为 Story Bible 优先的八阶段流程。"""
    import json
    import uuid
    from datetime import datetime, timezone

    migration_name = "story_first_workflow_v1"
    moved_states = 0
    moved_approvals = 0
    created_chapter_states = 0
    with engine.begin() as conn:
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "name VARCHAR(100) PRIMARY KEY, applied_at DATETIME NOT NULL)"
        ))
        if conn.execute(
            text("SELECT 1 FROM schema_migrations WHERE name = :name"),
            {"name": migration_name},
        ).first():
            return {"already_applied": True}

        for old_stage in range(7, 2, -1):
            result = conn.execute(
                text("UPDATE production_states SET stage = :new WHERE stage = :old"),
                {"old": old_stage, "new": old_stage + 1},
            )
            moved_states += result.rowcount
            result = conn.execute(
                text("UPDATE approval_records SET stage = :new WHERE stage = :old"),
                {"old": old_stage, "new": old_stage + 1},
            )
            moved_approvals += result.rowcount

        rows = conn.execute(text(
            "SELECT id, project_id, content_json, status, version, outdated, "
            "approved_at, created_at, updated_at FROM production_states "
            "WHERE stage = 1 AND episode_id IS NULL"
        )).all()
        now = datetime.now(timezone.utc)
        for row in rows:
            try:
                data = json.loads(row.content_json or "{}")
            except json.JSONDecodeError:
                data = {}
            novel = data.pop("novel", None)
            data.pop("analysis_truncated", None)
            conn.execute(
                text("UPDATE production_states SET content_json = :content WHERE id = :id"),
                {"id": row.id, "content": json.dumps(data, ensure_ascii=False)},
            )
            if novel:
                conn.execute(text(
                    "INSERT INTO production_states (id, project_id, episode_id, stage, "
                    "status, content_json, version, outdated, approved_at, created_at, updated_at) "
                    "VALUES (:id, :project_id, NULL, 3, :status, :content, :version, "
                    ":outdated, :approved_at, :created_at, :updated_at)"
                ), {
                    "id": f"state_{uuid.uuid4().hex[:12]}",
                    "project_id": row.project_id,
                    "status": row.status,
                    "content": json.dumps({"novel": novel}, ensure_ascii=False),
                    "version": row.version,
                    "outdated": row.outdated,
                    "approved_at": row.approved_at,
                    "created_at": row.created_at,
                    "updated_at": row.updated_at,
                })
                created_chapter_states += 1

        conn.execute(text(
            "UPDATE projects SET current_stage = current_stage + 1 WHERE current_stage >= 3"
        ))
        conn.execute(
            text("INSERT INTO schema_migrations (name, applied_at) VALUES (:name, :now)"),
            {"name": migration_name, "now": now},
        )
    return {
        "already_applied": False,
        "states_shifted": moved_states,
        "approvals_shifted": moved_approvals,
        "chapter_states_created": created_chapter_states,
    }


# ---------- P1：镜头配音（Edge-TTS）版本表 ----------

def migrate_voice_generation() -> dict:
    """新增 ``shot_voices`` 表与唯一索引，幂等。

    配音遵循「只增不改」：每次重新生成都插入新版本，人工选定的历史版本
    不会被覆盖。旧库升级只建表，不改动任何既有图片、视频或剧本记录。
    """
    from app.database.connection import Base
    from app.database.models import ShotVoice

    created = False
    with engine.begin() as conn:
        existing = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
        created = "shot_voices" not in existing
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS shot_voices ("
            "id VARCHAR(64) NOT NULL PRIMARY KEY, "
            "shot_id VARCHAR(64) NOT NULL, "
            "asset_id VARCHAR(64) NOT NULL, "
            "generation_job_id VARCHAR(64) NOT NULL, "
            "version INTEGER, "
            "text TEXT NOT NULL DEFAULT '', "
            "voice VARCHAR(100) NOT NULL DEFAULT '', "
            "provider VARCHAR(30) NOT NULL DEFAULT 'edge-tts', "
            "rate VARCHAR(20) NOT NULL DEFAULT '+0%', "
            "pitch VARCHAR(20) NOT NULL DEFAULT '+0Hz', "
            "volume VARCHAR(20) NOT NULL DEFAULT '+0%', "
            "duration FLOAT, "
            "is_selected BOOLEAN NOT NULL DEFAULT 0, "
            "created_at DATETIME NOT NULL, "
            "FOREIGN KEY(shot_id) REFERENCES shots(id), "
            "FOREIGN KEY(asset_id) REFERENCES assets(id), "
            "FOREIGN KEY(generation_job_id) REFERENCES generation_jobs(id))"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_shot_voices_shot_id ON shot_voices(shot_id)"
        ))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_shot_voices_shot_version "
            "ON shot_voices(shot_id, version)"
        ))
        # 历史库中若存在同一镜头多个「选中」版本，只保留最新一条选中，
        # 避免后续 select 逻辑出现歧义（不会删除任何音频记录）。
        conn.execute(text(
            "UPDATE shot_voices SET is_selected = 0 WHERE is_selected = 1 AND id NOT IN ("
            "SELECT id FROM ("
            "SELECT id, ROW_NUMBER() OVER (PARTITION BY shot_id ORDER BY created_at DESC, id DESC) AS rn "
            "FROM shot_voices WHERE is_selected = 1) WHERE rn = 1)"
        ))
    # 保证 ORM 模型与该表定义一致（新增列只在新建库时生效，旧库由上面的 DDL 兼容）
    Base.metadata.create_all(engine, tables=[ShotVoice.__table__])
    return {"table_created": created}


# ---------- T2：角色默认音色（Edge-TTS） ----------

def migrate_character_default_voice() -> dict:
    """为 ``characters`` 加 ``default_voice`` 列，幂等且不破坏已有数据。

    安全策略：
        * 只做 ``ALTER TABLE ... ADD COLUMN``：SQLite 的加列是元数据操作，
          既有行不会被重写，``voice_style``/``appearance`` 等作者已填内容
          原样保留，也不需要重建表（不会丢索引与外键）；
        * 新列为 ``NULL`` 时语义是「跟随 backend/.env 的全局默认音色」，
          因此**不回填、不猜测**任何音色，避免把角色声音悄悄改掉；
        * 表不存在（全新库）时按 ORM 定义建表，列集合与生产完全一致，
          绝不手写残缺的建表语句；
        * 失败整体回滚，重复执行只返回空 ``columns_added``。
    """
    from app.database.connection import Base
    from app.database.models import Character

    created = False
    with engine.begin() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
        if "characters" not in tables:
            created = True
        else:
            existing = {
                r[1] for r in conn.execute(text("PRAGMA table_info(characters)"))
            }
            if "default_voice" in existing:
                return {"columns_added": [], "table_created": False}
    if created:
        # 全新库：交给 ORM 建完整表（列/索引/外键与模型一致）
        Base.metadata.create_all(engine, tables=[Character.__table__])
        return {"columns_added": ["characters.default_voice"], "table_created": True}
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE characters ADD COLUMN default_voice VARCHAR(100)"
        ))
    return {"columns_added": ["characters.default_voice"], "table_created": False}


# ---------- T14：逐镜音频行与音效标签 ----------

_AUDIO_LINES_COLUMNS = {
    # 列名 -> 建列 DDL。``default '[]'`` 与 ORM 定义保持一致，
    # 让旧库加列后既有的行天然拿到空数组语义（随后由回填逻辑补真实内容）。
    "audio_lines_json": "ALTER TABLE shots ADD COLUMN audio_lines_json TEXT DEFAULT '[]'",
    "sfx_tags_json": "ALTER TABLE shots ADD COLUMN sfx_tags_json TEXT DEFAULT '[]'",
}


def migrate_shot_audio_lines() -> dict:
    """为 ``shots`` 加 ``audio_lines_json`` / ``sfx_tags_json``，幂等且回填旧行。

    安全策略（与 ``migrate_character_default_voice`` 同一套口径）：
        * 表已存在时只做 ``ALTER TABLE ... ADD COLUMN``，两列**分别**检查存在性，
          中断后重跑只会补齐缺的那一列，重复执行不报错；
        * 表不存在（全新库）时交给 ORM 建完整表，绝不手写残缺建表语句；
        * 旧行回填：``audio_lines_json`` 为空 / ``[]`` 时从既有 ``dialogue``
          派生**一条** dialogue 行（说话人沿用 ``voice_generation_service
          .split_speaker`` 的统一口径），无台词则保持空数组；``sfx_tags_json``
          统一回填为空数组。回填**只做一次**（以列为空为准），绝不覆盖作者
          已经写入的结构化音频行；
        * 任何异常整体回滚，不会留下半迁移的库。
    """
    from app.database.connection import Base
    from app.database.models import Shot

    with engine.begin() as conn:
        tables = {
            row[0]
            for row in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
    if "shots" not in tables:
        Base.metadata.create_all(engine, tables=[Shot.__table__])
        return {
            "columns_added": sorted(_AUDIO_LINES_COLUMNS),
            "table_created": True,
            "backfilled": 0,
        }

    added: list[str] = []
    with engine.begin() as conn:
        existing = {r[1] for r in conn.execute(text("PRAGMA table_info(shots)"))}
        for column, ddl in _AUDIO_LINES_COLUMNS.items():
            if column in existing:
                continue
            conn.execute(text(ddl))
            added.append(column)
        # 无论本轮是否新加列，都把「空数组」统一成规范形态，避免 NULL 逃出去。
        # 注意 ``audio_lines_json = ''`` **不是**脏数据：单镜原地更新接口用它表示
        # 「作者显式清空了音频行」（``[]`` 则保留给启动回填的旧剧本兼容口径），
        # 这里绝不归一化它，否则重启会把清空动作静默回滚。
        conn.execute(text(
            "UPDATE shots SET audio_lines_json = '[]' "
            "WHERE audio_lines_json IS NULL"
        ))
        conn.execute(text(
            "UPDATE shots SET sfx_tags_json = '[]' "
            "WHERE sfx_tags_json IS NULL OR TRIM(sfx_tags_json) = ''"
        ))

    backfilled = _backfill_shot_audio_lines()
    return {"columns_added": added, "table_created": False, "backfilled": backfilled}


def _backfill_shot_audio_lines() -> int:
    """从既有 ``dialogue`` 派生单行 audio_lines（仅对空数组的行生效）。

    历史 Shot 只有 ``dialogue`` 字符串，读接口需要 ``lines`` 才能结构化作答；
    这里把它包装成一条 dialogue 行，说话人前缀按 ``split_speaker`` 拆出来，
    派生结果与「旧剧本导入」路径完全一致。返回被回填的行数。

    回填条件刻意**排除空字符串**：单镜原地更新接口用 ``audio_lines_json = ''``
    表示「作者显式清空了音频行」，``NULL`` / ``[]`` 才是「还没被编辑过的老数据」。
    否则每次重启都会把用户的清空动作静默回滚成旧台词。
    """
    from app.services.voice_generation_service import split_speaker

    rows = []
    with engine.connect() as conn:
        rows = conn.execute(text(
            "SELECT id, dialogue FROM shots "
            "WHERE dialogue IS NOT NULL AND TRIM(dialogue) <> '' "
            "AND (audio_lines_json IS NULL OR TRIM(audio_lines_json) = '[]')"
        )).all()
    if not rows:
        return 0

    payloads = []
    for shot_id, dialogue in rows:
        speaker, line = split_speaker(dialogue)
        if not line:
            continue
        payloads.append({
            "id": shot_id,
            "audio_lines_json": json.dumps(
                [{"type": "dialogue", "character": speaker, "text": line}],
                ensure_ascii=False,
            ),
        })
    if not payloads:
        return 0
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE shots SET audio_lines_json = :audio_lines_json "
                "WHERE id = :id"
            ),
            payloads,
        )
    return len(payloads)


# ---------- P2：整集合成与导出（FFmpeg） ----------

def migrate_episode_export() -> dict:
    """新增 ``episode_exports`` 表与唯一索引，幂等。

    导出遵循「只增不改」：每次整集导出都插入新版本，历史成片与
    ``shot_videos`` 记录不会被覆盖或删除。旧库升级只建表，不改任何既有记录。
    """
    from app.database.connection import Base
    from app.database.models import EpisodeExport

    created = False
    with engine.begin() as conn:
        existing = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
        created = "episode_exports" not in existing
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS episode_exports ("
            "id VARCHAR(64) NOT NULL PRIMARY KEY, "
            "project_id VARCHAR(64) NOT NULL, "
            "episode_id VARCHAR(64) NOT NULL, "
            "generation_job_id VARCHAR(64) NOT NULL, "
            "version INTEGER, "
            "file_path VARCHAR(500) NOT NULL, "
            "subtitle_path VARCHAR(500), "
            "mime_type VARCHAR(50) NOT NULL DEFAULT 'video/mp4', "
            "file_size INTEGER, "
            "duration FLOAT, "
            "width INTEGER, "
            "height INTEGER, "
            "fps INTEGER, "
            "subtitle_mode VARCHAR(20) NOT NULL DEFAULT 'burned', "
            "config_json TEXT NOT NULL DEFAULT '{}', "
            "shot_manifest_json TEXT NOT NULL DEFAULT '[]', "
            "notes TEXT, "
            "created_at DATETIME NOT NULL, "
            "FOREIGN KEY(project_id) REFERENCES projects(id), "
            "FOREIGN KEY(episode_id) REFERENCES episodes(id), "
            "FOREIGN KEY(generation_job_id) REFERENCES generation_jobs(id))"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_episode_exports_episode_id "
            "ON episode_exports(episode_id)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_episode_exports_project_id "
            "ON episode_exports(project_id)"
        ))
        conn.execute(text(
            "CREATE INDEX IF NOT EXISTS ix_episode_exports_generation_job_id "
            "ON episode_exports(generation_job_id)"
        ))
        conn.execute(text(
            "CREATE UNIQUE INDEX IF NOT EXISTS ux_episode_exports_episode_version "
            "ON episode_exports(episode_id, version)"
        ))
    # 保证 ORM 模型与表定义一致（新库直接建表，旧库由上面的 DDL 兼容）
    Base.metadata.create_all(engine, tables=[EpisodeExport.__table__])
    return {"table_created": created}


# ---------- T6：小说直出全自动编排（Autopilot） ----------

AUTOPILOT_COLUMNS: dict[str, str] = {
    "episode_id": "ALTER TABLE autopilot_runs ADD COLUMN episode_id VARCHAR(64)",
    "profile_id": "ALTER TABLE autopilot_runs ADD COLUMN profile_id VARCHAR(64)",
    "profile_snapshot_json": (
        "ALTER TABLE autopilot_runs ADD COLUMN profile_snapshot_json "
        "TEXT NOT NULL DEFAULT '{}'"
    ),
    "status": (
        "ALTER TABLE autopilot_runs ADD COLUMN status "
        "VARCHAR(20) NOT NULL DEFAULT 'pending'"
    ),
    "current_step": (
        "ALTER TABLE autopilot_runs ADD COLUMN current_step VARCHAR(40)"
    ),
    "steps_json": (
        "ALTER TABLE autopilot_runs ADD COLUMN steps_json "
        "TEXT NOT NULL DEFAULT '[]'"
    ),
    "current_shot_index": (
        "ALTER TABLE autopilot_runs ADD COLUMN current_shot_index INTEGER"
    ),
    "total_shots": "ALTER TABLE autopilot_runs ADD COLUMN total_shots INTEGER",
    "export_id": "ALTER TABLE autopilot_runs ADD COLUMN export_id VARCHAR(64)",
    "error_message": "ALTER TABLE autopilot_runs ADD COLUMN error_message TEXT",
    "created_at": "ALTER TABLE autopilot_runs ADD COLUMN created_at DATETIME",
    "updated_at": "ALTER TABLE autopilot_runs ADD COLUMN updated_at DATETIME",
    "started_at": "ALTER TABLE autopilot_runs ADD COLUMN started_at DATETIME",
    "finished_at": "ALTER TABLE autopilot_runs ADD COLUMN finished_at DATETIME",
}


def migrate_autopilot_runs() -> dict:
    """新增 ``autopilot_runs`` 表与索引，幂等。

    设计要点：
        * **旧库向后兼容**：全新库直接由 ORM 建完整表；已有库用
          ``CREATE TABLE IF NOT EXISTS`` 建表后再补缺失列（``PRAGMA table_info``
          比对），因此升级过的旧库、半升级库、全新库三种状态都能收敛到同一形态；
        * **只增不改**：不触碰 ``projects`` / ``episodes`` / ``generation_jobs``
          等既有表的任何一行，作者的既有项目与成片不受影响；
        * 可重复执行：第二次调用不再产生任何 DDL（``already_applied`` 为真）。
    """
    from app.database.connection import Base
    from app.database.models import AutopilotRun

    created = False
    added: list[str] = []
    with engine.begin() as conn:
        existing_tables = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
        created = "autopilot_runs" not in existing_tables
        conn.execute(text(
            "CREATE TABLE IF NOT EXISTS autopilot_runs ("
            "id VARCHAR(64) NOT NULL PRIMARY KEY, "
            "project_id VARCHAR(64) NOT NULL, "
            "episode_id VARCHAR(64), "
            "profile_id VARCHAR(64), "
            "profile_snapshot_json TEXT NOT NULL DEFAULT '{}', "
            "status VARCHAR(20) NOT NULL DEFAULT 'pending', "
            "current_step VARCHAR(40), "
            "steps_json TEXT NOT NULL DEFAULT '[]', "
            "current_shot_index INTEGER, "
            "total_shots INTEGER, "
            "export_id VARCHAR(64), "
            "error_message TEXT, "
            "created_at DATETIME, "
            "updated_at DATETIME, "
            "started_at DATETIME, "
            "finished_at DATETIME, "
            "FOREIGN KEY(project_id) REFERENCES projects(id), "
            "FOREIGN KEY(episode_id) REFERENCES episodes(id), "
            "FOREIGN KEY(export_id) REFERENCES episode_exports(id))"
        ))
        existing_columns = {
            r[1] for r in conn.execute(text("PRAGMA table_info(autopilot_runs)"))
        }
        for column, ddl in AUTOPILOT_COLUMNS.items():
            if column not in existing_columns:
                conn.execute(text(ddl))
                added.append(column)
        for name, ddl in (
            (
                "ix_autopilot_runs_project_id",
                "CREATE INDEX IF NOT EXISTS ix_autopilot_runs_project_id "
                "ON autopilot_runs(project_id)",
            ),
            (
                "ix_autopilot_runs_episode_id",
                "CREATE INDEX IF NOT EXISTS ix_autopilot_runs_episode_id "
                "ON autopilot_runs(episode_id)",
            ),
            (
                "ix_autopilot_runs_status",
                "CREATE INDEX IF NOT EXISTS ix_autopilot_runs_status "
                "ON autopilot_runs(status)",
            ),
        ):
            conn.execute(text(ddl))
    # 保证 ORM 模型与表定义一致（新库直接建表，旧库由上面的 DDL 兼容）
    Base.metadata.create_all(engine, tables=[AutopilotRun.__table__])
    return {
        "table_created": created,
        "columns_added": added,
        "already_applied": not created and not added,
    }


def migrate_shot_voice_lines() -> dict:
    """为 shot_voices 幂等增加 lines_json 列（历史整段版本统一置为 '[]'）。"""
    from app.database.connection import Base
    from app.database.models import ShotVoice

    created, added = False, []
    with engine.begin() as conn:
        tables = {r[0] for r in conn.execute(text("SELECT name FROM sqlite_master WHERE type = 'table'"))}
        if "shot_voices" not in tables:
            created = True
        else:
            existing = {r[1] for r in conn.execute(text("PRAGMA table_info(shot_voices)"))}
            if "lines_json" not in existing:
                conn.execute(text("ALTER TABLE shot_voices ADD COLUMN lines_json TEXT DEFAULT '[]'"))
                added.append("lines_json")
            conn.execute(text("UPDATE shot_voices SET lines_json = '[]' WHERE lines_json IS NULL OR TRIM(lines_json) = ''"))
    if created:
        Base.metadata.create_all(engine, tables=[ShotVoice.__table__])
    with engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(shot_voices)"))}
        if "lines_json" not in cols:  # pragma: no cover
            raise RuntimeError("shot_voices 缺少列：lines_json")
        nulls = conn.execute(text("SELECT COUNT(*) FROM shot_voices WHERE lines_json IS NULL")).scalar()
    return {
        "columns_added": [f"shot_voices.{c}" for c in added],
        "table_created": created,
        "already_exists": not created and not added,
        "null_rows": int(nulls or 0),
    }


# ---------- 迁移注册表：新增迁移必须在这里登记 ----------

#: 生产启动时按顺序执行的迁移名（顺序 = 依赖顺序，**只增不改**）。
#:
#: 为什么要有这张表：T6 评审反馈指出 ``migrate_autopilot_runs()`` 写好了却没有任何
#: 调用点——「函数存在但没人调用」等于迁移没落地，旧库升级后照样缺表。这张表是
#: **唯一登记处**：新增迁移只改这里，启动入口 :func:`run_all_migrations` 自动带上。
MIGRATION_SEQUENCE: tuple[str, ...] = (
    "migrate_shot_image_versions",
    "migrate_prompt_editing",
    "migrate_generation_progress",
    "migrate_production_system",
    "migrate_story_first_workflow",
    "migrate_voice_generation",
    "migrate_episode_export",
    "migrate_character_default_voice",
    "migrate_autopilot_runs",
    "migrate_shot_audio_lines",
    "migrate_shot_voice_lines",
)


def run_all_migrations() -> dict[str, dict]:
    """按 :data:`MIGRATION_SEQUENCE` 顺序跑完整迁移链，返回各步结果。

    整套迁移都是幂等的，因此本函数可以安全地在每次启动、每次测试建库、
    worker 重启时重复调用；返回值用于启动日志（只打印真正有变更的项）。
    """
    results: dict[str, dict] = {}
    for name in MIGRATION_SEQUENCE:
        migration = globals().get(name)
        if migration is None:  # 登记名写错时必须炸掉，绝不允许静默跳过迁移
            raise RuntimeError(f"迁移注册表引用了不存在的迁移函数：{name}")
        results[name] = migration()
    return results


def pending_tables() -> set[str]:
    """返回注册表声明、但当前库里还不存在的表（供启动自检 / 体检脚本使用）。"""
    expected = {"autopilot_runs"}
    with engine.connect() as conn:
        existing = {
            r[0]
            for r in conn.execute(
                text("SELECT name FROM sqlite_master WHERE type = 'table'")
            )
        }
    return expected - existing
