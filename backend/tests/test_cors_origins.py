"""CORS 白名单契约测试。

背景（本测试锁定的真实故障）：
    用户打开前端后只看到「无法连接到后端 Failed to fetch。请确认后端服务已启动。」，
    但后端其实活着、`/api/v1/projects` 也返回 200。

根因是 CORS 白名单在 ``main.py`` 里被硬编码成只有 5173 / 7100 两个端口。
前端 Vite 在 5173 被占用时会自动顺延到 5174，浏览器随即因为响应缺少
``Access-Control-Allow-Origin`` 把整个响应拦下，fetch 只抛出
``TypeError: Failed to fetch``——浏览器为安全起见不暴露真实原因，
于是用户被这句提示误导去「确认后端是否启动」，排查方向完全错误。

本文件锁两件事：
    1. 端口顺延（5174 等本机回环端口）必须被放行，不能再出现假故障；
    2. 非本机的公网 origin 不得被正则顺带放行（避免把默认值放成 ``*``）。
"""

from __future__ import annotations

import re

import pytest

from app.core.config import Settings, settings


def _cors_headers(client, origin: str) -> dict:
    """对一个真实接口发带 Origin 的请求，返回响应头（小写键）。"""
    response = client.get(
        f"{settings.api_prefix}/projects",
        headers={"Origin": origin},
    )
    assert response.status_code == 200, response.text
    return {k.lower(): v for k, v in response.headers.items()}


@pytest.mark.parametrize(
    "origin",
    [
        # 原有显式白名单，不能被本次改动破坏
        "http://localhost:5173",
        "http://127.0.0.1:5173",
        # Vite 端口顺延后的真实故障现场（本次 bug 的直接触发条件）
        "http://localhost:5174",
        "http://127.0.0.1:5175",
        # vite preview / SSH 端口转发等本机回环用法
        "http://localhost:4173",
        "http://[::1]:5173",
    ],
)
def test_local_dev_origins_are_allowed(client, origin):
    """本机回环地址上的任意端口都必须拿到 Access-Control-Allow-Origin。"""
    headers = _cors_headers(client, origin)
    assert headers.get("access-control-allow-origin") == origin, (
        f"origin {origin} 未被 CORS 放行；浏览器会抛 TypeError: Failed to fetch"
    )


@pytest.mark.parametrize(
    "origin",
    [
        "https://evil.example.com",
        "http://localhost.evil.example.com",
        # 正则必须锚定结尾，否则 http://localhost:5173.evil.com 会被误放行
        "http://localhost:5173.evil.example.com",
        "https://127.0.0.1.evil.example.com",
    ],
)
def test_remote_origins_are_not_allowed(client, origin):
    """默认配置不得把公网 origin 顺带放行（allow_credentials=True 时尤其危险）。"""
    headers = _cors_headers(client, origin)
    assert "access-control-allow-origin" not in headers, (
        f"公网 origin {origin} 被错误放行，存在跨站读取风险"
    )


def test_preflight_for_drifted_vite_port_succeeds(client):
    """带自定义请求头的预检请求（前端全部 POST 都走这条）必须成功。

    前端 ``json()`` 助手会发 ``Content-Type: application/json``，属于非简单
    请求，浏览器先发 OPTIONS 预检。预检若被 CORS 拒掉，浏览器会直接报
    ``Failed to fetch``，用户同样只会看到「后端未启动」的误导提示。
    """
    response = client.options(
        f"{settings.api_prefix}/projects",
        headers={
            "Origin": "http://localhost:5174",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )
    assert response.status_code == 200, response.text
    headers = {k.lower(): v for k, v in response.headers.items()}
    assert headers.get("access-control-allow-origin") == "http://localhost:5174"


def test_cors_settings_are_env_overridable():
    """云端部署必须能用环境变量覆盖，而不是被迫改源码。

    ``Settings`` 允许按字段名与别名两种方式构造（``populate_by_name=True``），
    这里验证别名路径能真正生效——否则「配置项存在但不生效」又会变成
    静默降级。
    """
    custom = Settings(
        CORS_ALLOW_ORIGINS=("https://studio.example.com",),
        CORS_ALLOW_ORIGIN_REGEX=r"^https://([a-z0-9-]+\.)?example\.com$",
    )
    assert custom.cors_allow_origins == ("https://studio.example.com",)
    assert re.match(custom.cors_allow_origin_regex, "https://studio.example.com")
    # 覆盖后本机端口不再被正则顺带放行：显式配置优先
    assert not re.match(custom.cors_allow_origin_regex, "http://localhost:5174")


def test_default_regex_only_covers_loopback():
    """默认正则必须只覆盖本机回环，不能退化成放行一切。"""
    pattern = settings.cors_allow_origin_regex
    assert pattern
    for allowed in (
        "http://localhost:5173",
        "http://127.0.0.1:6000",
        "https://localhost:8443",
    ):
        assert re.match(pattern, allowed), allowed
    for denied in (
        "https://example.com",
        "http://10.0.0.5:5173",
        "http://192.168.1.20:5173",
    ):
        assert not re.match(pattern, denied), denied
