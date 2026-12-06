"""启动前环境体检 CLI：``python -m app.cli.preflight --profile local_dev [--json]``。

为什么要有 CLI（明明有 HTTP 接口了）：
    体检的使用场景往往是「服务根本还没起来 / 起不来」。此时 HTTP 接口不可用，
    而作者真正需要的第一条命令就是这个脚本。因此 CLI **不依赖 FastAPI 应用
    生命周期**、不连数据库、不写任何文件，只在终端打印报告。

退出码契约（自动化 / CI 前置门禁直接依赖它）：
    * ``0``：``overall_status`` 为 ``ok`` 或 ``warn``（可开工；warn 已在报告里
      写明降级代价，例如缺中文字体 → 改挂外挂 ``.srt``）；
    * ``1``：``overall_status`` 为 ``error``（有红灯，不修必然跑不通）；
    * ``2``：参数用法错误（沿用 argparse 惯例，与「体检出红灯」区分开，
      否则脚本集成方会把命令行写错误判成环境有问题）。

安全：任何输出都不含 API Key 明文；``--json`` 输出可直接贴进工单或喂给 jq。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Sequence

from app.core import profiles
from app.services import preflight_service


def build_parser() -> argparse.ArgumentParser:
    """构造参数解析器（单独成函数便于 `--help` 冒烟测试与复用）。"""
    parser = argparse.ArgumentParser(
        prog="python -m app.cli.preflight",
        description=(
            "AI Manhua Studio 启动前环境体检：核对 Profile、存储可写性、"
            "FFmpeg 与中文字体、LLM 配置与连通性、ComfyUI 节点与权重。"
            "有红灯（error）退出码为 1，否则为 0。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m app.cli.preflight --profile local_dev\n"
            "  python -m app.cli.preflight --profile cloud_hq --json\n"
            "  python -m app.cli.preflight --skip-llm-network   # 无网环境\n"
        ),
    )
    parser.add_argument(
        "--profile",
        default=None,
        metavar="NAME",
        help=(
            "目标算力/模型档位，可选："
            + "、".join(profiles.PROFILE_CATALOG)
            + "（留空表示按当前配置 PROFILE_NAME）"
        ),
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="以 JSON 输出完整报告（便于脚本消费 / 贴进工单）",
    )
    parser.add_argument(
        "--skip-llm-network",
        dest="skip_llm_network",
        action="store_true",
        help="跳过 LLM 连通性探测（离线环境用；配置项仍会检查）",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, comfy_provider: object | None = None) -> int:
    """CLI 入口：返回退出码（``python -m`` 会把返回值交给 ``sys.exit``）。

    ``comfy_provider`` 只用于**依赖注入**（离线单测可断言「全绿 → 退出 0」而无需
    真的启动 ComfyUI）；正常命令行调用不传，行为与直接调用 service 完全一致。
    这与 ``run_preflight`` 的同名参数语义一致，不构成任何静默降级：
    ``None`` 时依旧探测真实地址且**不会**自动拉起本地进程。
    """
    parser = build_parser()
    args = parser.parse_args(argv)

    # 未知档位名在**执行前**就拦下：静默退回默认档会让作者体检了另一个档位
    # 却以为云端环境已经就绪（最危险的静默降级）。
    if args.profile is not None:
        requested = args.profile.strip()
        if requested not in profiles.PROFILE_CATALOG:
            options = "、".join(
                f"{name}（{entry.get('label') or name}）"
                for name, entry in profiles.PROFILE_CATALOG.items()
            )
            message = (
                f"未知的算力/模型 Profile：{requested or '（空）'}。可选：{options}"
            )
            if args.as_json:
                print(json.dumps(
                    {
                        "error": message,
                        "available_profiles": list(profiles.PROFILE_CATALOG),
                    },
                    ensure_ascii=False,
                    indent=2,
                ))
            else:
                print(f"❌ {message}", file=sys.stderr)
            return 2

    report = asyncio.run(preflight_service.run_preflight(
        args.profile,
        probe_llm_network=not args.skip_llm_network,
        comfy_provider=comfy_provider,
    ))

    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(preflight_service.format_report_text(report))

    return 1 if report.get("overall_status") == preflight_service.STATUS_ERROR else 0


if __name__ == "__main__":  # pragma: no cover - 由 python -m 触发
    sys.exit(main())
