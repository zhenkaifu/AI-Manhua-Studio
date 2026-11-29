"""零依赖回退基线：``python -m unittest discover -s tests -q`` 也能真实校验。

为什么单独保留这个文件：
    ``tests/test_smoke.py`` 等文件用的是 pytest fixture，在 ``unittest discover``
    下不会被收集（会变成“0 tests, exit 0”的假绿）。因此这里用
    :class:`_support.GuardedDatabaseTestCase` 复刻同一批关键断言，
    保证两条验证命令（pytest / unittest）都具备真实回归能力。
"""

from __future__ import annotations

import unittest

import _support


class IsolatedDatabaseTest(_support.GuardedDatabaseTestCase):
    """临时库隔离 + 迁移 + 外键约束。"""

    def test_engine_points_to_temp_db(self):
        from app.database import connection, init_db, migrations

        url = f"sqlite:///{self.db.path}"
        self.assertEqual(str(connection.engine.url), url)
        self.assertEqual(str(init_db.engine.url), url)
        self.assertEqual(str(migrations.engine.url), url)
        self.assertNotEqual(self.db.path, _support.PROTECTED_DB_PATH)

    def test_schema_and_pragmas(self):
        tables = self.db.table_names()
        self.assertIn("projects", tables)
        self.assertIn("generation_jobs", tables)
        self.assertEqual(self.db.scalar("PRAGMA foreign_keys"), 1)

    def test_foreign_key_enforced(self):
        from sqlalchemy import text
        from sqlalchemy.exc import IntegrityError

        with self.assertRaises(IntegrityError):
            with self.db.engine.begin() as conn:
                conn.execute(
                    text(
                        "INSERT INTO characters (id, project_id, name, aliases, status, "
                        "created_at, updated_at) VALUES ('c_x', 'p_missing', '孤儿', '[]', "
                        "'draft', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
                    )
                )

    def test_migration_chain_idempotent(self):
        result = self.db.migrate()
        self.assertEqual(result["migrate_story_first_workflow"]["already_applied"], True)
        self.assertEqual(result["migrate_prompt_editing"]["columns_added"], [])
        self.assertEqual(result["migrate_production_system"]["columns_added"], [])

    def test_production_db_still_untouched(self):
        self.assertProductionDbUntouched()


class ApiSmokeTest(_support.GuardedDatabaseTestCase):
    """通过 TestClient 验证真实 lifespan + 迁移 + CRUD，全程无外部副作用。"""

    def test_client_crud_and_worker_stubbed(self):
        from app.core.config import settings

        with _support.api_client(
            self.db, output_dir=self.db.path.parent / "output"
        ) as client:
            self.assertEqual(client.get("/").status_code, 200)

            created = client.post(
                f"{settings.api_prefix}/projects", json={"name": "unittest 项目"}
            )
            self.assertEqual(created.status_code, 200, created.text)
            project_id = created.json()["id"]
            self.assertEqual(
                client.get(f"{settings.api_prefix}/projects/{project_id}").status_code, 200
            )
            # worker.start 被替身接管，测试期不会拉起 ComfyUI 队列
            self.assertGreaterEqual(client.worker_start_spy.call_count, 1)

    def test_project_not_found_error(self):
        from app.core.config import settings

        with _support.api_client(self.db, output_dir=self.db.path.parent / "output") as client:
            response = client.get(f"{settings.api_prefix}/projects/project_absent")
            self.assertEqual(response.status_code, 404)
            self.assertIn("项目不存在", response.json()["detail"])


if __name__ == "__main__":
    unittest.main()
