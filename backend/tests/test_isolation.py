"""隔离性测试：临时库生效、生产库未被触碰、硬防护能拦住误连。

这些测试是 T1a 的“安全证明”：如果将来有人删掉 fixture 里的某个 patch，
这里会直接失败，而不是悄悄写坏作者的真实数据。
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

import _support
import db_guard
from app.database import connection, init_db, migrations


def test_engine_and_sessions_point_to_temp_db(isolated_db):
    """四处置换全部生效：connection / init_db / migrations 都指向临时库。"""
    temp_url = str(isolated_db.path)
    assert str(isolated_db.engine.url) == f"sqlite:///{temp_url}"
    assert str(connection.engine.url) == f"sqlite:///{temp_url}"
    assert str(init_db.engine.url) == f"sqlite:///{temp_url}"
    assert str(migrations.engine.url) == f"sqlite:///{temp_url}"
    # SessionLocal 也必须绑定临时引擎（否则 get_db 会写回生产库）
    assert connection.SessionLocal.kw["bind"] is isolated_db.engine


def test_temp_db_is_not_production_path(isolated_db):
    assert isolated_db.path != db_guard.PROTECTED_DB_PATH
    assert db_guard.is_protected_database(isolated_db.path) is False
    assert isolated_db.path.exists()


def test_temp_db_has_full_schema_and_foreign_keys(isolated_db):
    """建表 + 迁移后表齐全，且 PRAGMA 与生产一致（外键开启）。"""
    tables = isolated_db.table_names()
    for expected in (
        "projects",
        "episodes",
        "shots",
        "characters",
        "scenes",
        "props",
        "assets",
        "shot_images",
        "shot_videos",
        "generation_jobs",
        "production_states",
        "approval_records",
        "schema_migrations",
    ):
        assert expected in tables, f"缺少表 {expected}"

    assert isolated_db.scalar("PRAGMA foreign_keys") == 1
    assert isolated_db.scalar("PRAGMA busy_timeout") == 5000


def test_foreign_key_violation_is_enforced(isolated_db):
    """外键真实生效：写入不存在的 project_id 必须失败（防止测试假绿）。"""
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        with isolated_db.engine.begin() as conn:
            conn.execute(
                text(
                    "INSERT INTO characters (id, project_id, name, aliases, status, "
                    "created_at, updated_at) VALUES "
                    "('char_x', 'project_missing', '孤儿角色', '[]', 'draft', "
                    "CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                )
            )


def test_two_tests_get_separate_databases(isolated_db):
    """第一个测试写入数据，第二个测试（本函数）应看不到，证明完全隔离。"""
    assert isolated_db.scalar("SELECT COUNT(*) FROM projects") == 0
    with isolated_db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO projects (id, name, visual_style, current_stage, "
                "created_at, updated_at) VALUES "
                "('project_iso', '隔离验证', 'anime', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        )
    assert isolated_db.scalar("SELECT COUNT(*) FROM projects") == 1


def test_patching_is_reverted_after_test(tmp_path):
    """退出上下文后，模块级 engine/SessionLocal 必须还原为生产绑定。"""
    production_url = str(connection.engine.url)
    with _support.isolated_database(tmp_path / "inside.db") as isolated:
        assert str(connection.engine.url) != production_url
        assert isolated.path.exists()
    assert str(connection.engine.url) == production_url
    assert str(migrations.engine.url) == production_url
    assert str(init_db.engine.url) == production_url


def test_guard_blocks_production_database_connection():
    """DBAPI 级硬防护：任何直连生产库的尝试都必须抛错。"""
    with _support.installed_guards():
        import sqlite3

        with pytest.raises(RuntimeError, match="禁止连接生产数据库"):
            sqlite3.connect(str(db_guard.PROTECTED_DB_PATH))
        # 内存库仍然允许（测试自身需要）
        sqlite3.connect(":memory:").close()


def test_guard_blocks_comfyui_subprocess():
    """硬防护：测试期间不允许启动 ComfyUI 子进程。"""
    with _support.installed_guards():
        import subprocess

        with pytest.raises(RuntimeError, match="ComfyUI"):
            subprocess.Popen(["python", "/repo/ComfyUI/main.py"])


def test_migrations_are_idempotent_on_temp_db(isolated_db):
    """迁移链重复执行必须幂等（不重复加列、不重复盖章）。"""
    isolated_db.migrate()  # 第 1 次（fixture 里已经跑过一次）
    second = isolated_db.migrate()  # 第 3 次
    assert second["migrate_shot_image_versions"]["columns_added"] == []
    assert second["migrate_prompt_editing"]["columns_added"] == []
    assert second["migrate_generation_progress"]["columns_added"] == []
    assert second["migrate_production_system"]["columns_added"] == []
    assert second["migrate_story_first_workflow"]["already_applied"] is True
    assert (
        isolated_db.scalar("SELECT COUNT(*) FROM schema_migrations WHERE name = 'story_first_workflow_v1'")
        == 1
    )
