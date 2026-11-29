"""基础冒烟测试：应用可启动、路由可注册、核心 CRUD 在临时库上真实读写。"""

from __future__ import annotations

import pytest

import main
from app.core.config import settings


def test_app_bootstraps_and_health_route_responds(client):
    """lifespan（含迁移）可正常执行，根路由返回 200。"""
    response = client.get("/")
    assert response.status_code == 200
    assert response.json()["message"] == "AI Manhua Studio is running"


def test_openapi_schema_is_generated(client):
    """所有 router 都已注册，OpenAPI 可生成（校验无明显导入/签名错误）。"""
    response = client.get("/openapi.json")
    assert response.status_code == 200
    paths = response.json()["paths"]
    assert settings.api_prefix + "/projects" in paths
    assert settings.api_prefix + "/shots/{shot_id}/entity-links" in paths


def test_project_crud_roundtrip_on_temp_db(client):
    """项目增查改删全链路，证明 API 落到临时库且事务正常。"""
    prefix = settings.api_prefix

    created = client.post(
        f"{prefix}/projects",
        json={"name": "测试项目", "description": "T1a 冒烟", "visual_style": "anime"},
    )
    assert created.status_code == 200, created.text
    project = created.json()
    assert project["name"] == "测试项目"
    assert project["visual_style"] == "anime"

    listed = client.get(f"{prefix}/projects")
    assert listed.status_code == 200
    assert [p["id"] for p in listed.json()] == [project["id"]]

    updated = client.put(
        f"{prefix}/projects/{project['id']}", json={"name": "改名后的项目"}
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "改名后的项目"

    fetched = client.get(f"{prefix}/projects/{project['id']}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "改名后的项目"

    deleted = client.delete(f"{prefix}/projects/{project['id']}")
    assert deleted.status_code == 200
    assert deleted.json() == {"deleted": project["id"]}
    assert client.get(f"{prefix}/projects/{project['id']}").status_code == 404


def test_missing_project_returns_actionable_chinese_error(client):
    """404 必须是可操作的中文提示，而不是内部堆栈。"""
    response = client.get(f"{settings.api_prefix}/projects/project_not_exists")
    assert response.status_code == 404
    assert "项目不存在" in response.json()["detail"]


def test_validation_error_is_rejected(client):
    """Pydantic Schema 校验生效：缺少必填 name 返回 422。"""
    response = client.post(f"{settings.api_prefix}/projects", json={"description": "无名称"})
    assert response.status_code == 422


def test_production_dashboard_reads_isolated_db(client):
    """工作台聚合接口能在空库上正常返回，说明默认数据读取不依赖生产库内容。"""
    response = client.get(f"{settings.api_prefix}/dashboard")
    assert response.status_code == 200
    # 空库上 dashboard 返回空列表（handler 签名为 list[dict]）
    assert response.json() == []


@pytest.mark.parametrize("route_count_min", [1])
def test_router_count(client, route_count_min):
    """路由数量不为 0，避免 app 初始化时静默丢失路由。"""
    assert len(main.app.routes) >= route_count_min
