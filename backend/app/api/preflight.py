"""启动前体检与算力/模型 Profile 的 HTTP 接口。

只有两个只读端点：

    ``GET /profiles``   可选档位清单（本地档 / 云端档的成套参数，供设置页展示）；
    ``GET /preflight``  结构化绿/黄/红体检报告，支持 ``profile_id`` 与
                        ``check_llm_network`` 两个查询参数。

安全红线（AGENTS.md §5）：
    * 响应里**绝不出现任何 API Key 明文**——体检服务只给出「已配置（N 字符，
      已脱敏）」，本层不做任何补充拼接，也不把配置对象整体序列化回前端；
    * 不返回签名 URL、不返回用户文档全文；
    * 错误信息一律翻成可操作中文 ``HTTPException``，不把内部堆栈透给前端。

分层约束（AGENTS.md §2.2）：本层只做参数校验 + 调用 service + 翻译已知异常，
不写 SQL、不拼路径、不调外部进程。
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query

from app.core import profiles
from app.services import preflight_service

router = APIRouter(tags=["preflight"])


@router.get("/profiles")
def list_profiles() -> dict:
    """可选算力/模型档位清单。

    返回结构：``{"profiles": [...], "default_profile": "local_dev"}``。
    ``default_profile`` 取当前配置生效的档位（``PROFILE_NAME``），前端据此预选；
    档位目录本身只读，本接口不会修改任何配置。
    """
    options = profiles.list_profiles()
    try:
        current = profiles.resolve_profile()["name"]
    except HTTPException:
        # 配置里的档位名非法时，本接口仍需可用（否则设置页打不开就没法改回去）。
        # 此时显式标记配置异常，让前端能提示「当前档位名无效」，而不是假装修好了。
        current = str(getattr(profiles.settings, "profile_name", "") or "")
    return {
        "profiles": options,
        "default_profile": current,
        "configured_profile": str(getattr(profiles.settings, "profile_name", "") or ""),
        "profile_configuration_valid": any(item["name"] == current for item in options),
    }


@router.get("/preflight")
async def run_preflight(
    profile_id: str | None = Query(
        default=None,
        description="目标算力/模型档位；留空表示按当前配置（PROFILE_NAME）",
    ),
    check_llm_network: bool = Query(
        default=True,
        description="是否探测 LLM 连通性；无网环境可置 false，配置项仍会检查",
    ),
) -> dict:
    """执行启动前环境体检，返回结构化报告。

    校验先于执行：未知档位名一律 400 并列出可选项，绝不静默退回默认档
    （作者以为在体检云端档、实际体检本地档，比体检失败更危险）。
    """
    if profile_id is not None and profile_id.strip():
        requested = profile_id.strip()
        if requested not in profiles.PROFILE_CATALOG:
            options = "、".join(
                f"{name}（{entry.get('label') or name}）"
                for name, entry in profiles.PROFILE_CATALOG.items()
            )
            raise HTTPException(
                status_code=400,
                detail=(
                    f"未知的算力/模型 Profile：{requested}。可选：{options}。"
                    "请修改 PROFILE_NAME，或改用请求参数 profile_id 指定已登记档位"
                    "（命令行等价写法：python -m app.cli.preflight --profile <档位名>）"
                ),
            )

    try:
        return await preflight_service.run_preflight(
            profile_id, probe_llm_network=check_llm_network
        )
    except HTTPException:
        # 已知的配置错误（Profile 字段越界等）原样上抛，保留 400 与中文说明。
        raise
    except Exception as exc:  # noqa: BLE001 - 未预期异常统一转可读 500
        raise HTTPException(
            status_code=500,
            detail=(
                "环境体检执行失败："
                f"{type(exc).__name__}: {exc}。"
                "可运行 `python -m app.cli.preflight --profile <档位名> --json` "
                "对照完整报告定位原因"
            ),
        ) from exc


__all__ = ["router"]
