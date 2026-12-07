"""成套「算力 / 模型 Profile」：本地轻量档与云端高画质档的唯一定义处。

为什么要「成套」而不是零散配置项：
    图片模型、视频模型（及其架构 / 模板 / 编码器 / 采样器 / 步数）、成片分辨率与
    帧率、LLM 提供商这五类参数**互相约束**。零散配置时最常见的坏结果是
    「换了 Wan2.1 的权重却还带着 LTX 的编码器 type」——提交后只拿到一段英文堆栈，
    作者根本定位不到该改哪个变量。把成套组合登记为 Profile 之后：

        * 切换档位 = 只改一个 ``PROFILE_NAME``，五类参数成套生效；
        * 提交前由 :func:`validate_profile` 按 ``VIDEO_MODEL_CATALOG`` 的**能力区间**
          逐项核对，任何越界 / 错配都在提交 ComfyUI 之前抛中文 ``HTTPException(400)``
          并列出合法范围；
        * 任务创建时用 :func:`freeze_profile_snapshot` 深拷贝冻结，排队期间改配置
          不会让已提交任务的语义漂移。

三条红线（与本项目既有约定一致）：
    1. **绝不静默降级**：步数 / 分辨率 / 帧率越界一律报错，不截断、不回退默认档；
    2. **绝不静默换模型**：未知 Profile 名不退回 ``local_dev``，而是列出可选项；
    3. **默认档行为零变化**：``local_dev`` 就是改造前的链路（SD1.5 LCM＋IPAdapter +
       LTX-Video + 720p/30fps），严禁恢复 Z-Image-Turbo + ``TextEncodeZImageOmni``
       作为默认图像链路。
"""

from __future__ import annotations

from copy import deepcopy

from fastapi import HTTPException

from app.core.config import DEFAULT_IMAGE_MODEL_ID, DEFAULT_PROFILE_NAME, settings

#: 档位 -> 成套配置（**运行期只读**：任何函数都返回深拷贝，不返回本字典本身）。
#:
#: 字段含义：
#:     ``image_model``      图像模型档案 id（``ComfyUIProvider.available_models()`` 的 id）
#:     ``image_family``     期望的图像架构族，用于和 ``image_model`` 前缀互相印证
#:     ``video_model_id``   视频模型档案 id（``workflow_service.VIDEO_MODEL_CATALOG`` 的键）
#:     ``video_steps``      视频采样步数（必须落在该档案的 min_steps–max_steps 内）
#:     ``video_fps``        视频**生成**帧率（必须落在该档案的 fps_range 内）
#:     ``video_size``       视频**生成**分辨率 ``(宽, 高)``（必须落在该档案的 size_range 内）
#:     ``width/height/fps`` **成片交付**分辨率与帧率（FFmpeg 导出规格，与生成参数分离）
#:     ``llm_provider`` / ``llm_model`` 剧本与设定阶段使用的大模型
PROFILE_CATALOG: dict[str, dict] = {
    # ------------------------------------------------------------------ 本地档
    "local_dev": {
        "label": "本地轻量档（SD1.5 LCM＋IPAdapter + LTX-Video，720p/30fps）",
        "tier": "local",
        "description": (
            "本机 ComfyUI 实时预览档：图像用 SD1.5 + LCM LoRA + IPAdapter 保持角色一致，"
            "视频用 LTX-Video 首帧动画化，成片 720p/30fps；LLM 走本地 Ollama。"
            "未配置任何环境变量时的默认档，行为与改造前完全一致。"
        ),
        # ---- 图像
        "image_model": DEFAULT_IMAGE_MODEL_ID,
        "image_family": "sd15_lcm",
        # ---- 视频
        "video_model_id": "ltxv",
        "video_steps": 8,
        "video_fps": 8,
        "video_size": (512, 288),
        # ---- 成片交付规格（与 ffmpeg 导出一致：720p / 30fps）
        "width": 1280,
        "height": 720,
        "fps": 30,
        # ---- LLM
        "llm_provider": "ollama",
        "llm_model": "qwen3:4b",
        "narrator_voice": "",
    },
    # ------------------------------------------------------------------ 云端档
    "cloud_hq": {
        "label": "云端高画质档（SDXL 动漫 + Wan2.1 I2V，1080p/30fps）",
        "tier": "cloud",
        "description": (
            "云端 GPU 出片档：图像用 SDXL 动漫底模，视频用 Wan2.1 I2V（UNET + 独立 VAE + "
            "CLIP Vision，uni_pc 20 步），成片 1080p/30fps；剧本与设定走 DeepSeek API。"
        ),
        # ---- 图像
        "image_model": "checkpoint:sdxl:animagineXL_v31.safetensors",
        "image_family": "sdxl",
        # ---- 视频
        "video_model_id": "wan21",
        "video_steps": 20,
        "video_fps": 24,
        "video_size": (1280, 720),
        # ---- 成片交付规格：1080p / 30fps
        "width": 1920,
        "height": 1080,
        "fps": 30,
        # ---- LLM
        "llm_provider": "deepseek",
        "llm_model": "deepseek-chat",
        "narrator_voice": "zh-CN-YunjianNeural",
    },
}

#: Profile 必备字段 -> 允许类型（``bool`` 是 ``int`` 子类，校验时显式排除）。
_PROFILE_FIELDS: dict[str, tuple[type, ...]] = {
    "label": (str,),
    "tier": (str,),
    "description": (str,),
    "image_model": (str,),
    "image_family": (str,),
    "video_model_id": (str,),
    "video_steps": (int,),
    "video_fps": (int,),
    "video_size": (tuple, list),
    "width": (int,),
    "height": (int,),
    "fps": (int,),
    "llm_provider": (str,),
    "llm_model": (str,),
    "narrator_voice": (str,),
}

#: 图像模型 id 前缀 -> 架构族。与 ``ComfyUIProvider._model_spec`` 的 id 约定保持一致：
#: 前缀写错时会去 ComfyUI 里找不存在的清单，因此这里提前核对。
_IMAGE_MODEL_FAMILIES: dict[str, str] = {
    "fast:sd15:": "sd15_lcm",
    "checkpoint:sdxl:": "sdxl",
    "checkpoint:sdxl_turbo:": "sdxl_turbo",
    "checkpoint:sd15:": "sd15",
    "unet:": "z_image",
    "gguf:": "z_image",
}

#: 合法的 LLM 提供商（新增提供商时同步这里，避免写出「DeepSeek 但 provider=xxx」的死配置）。
_LLM_PROVIDERS: tuple[str, ...] = ("deepseek", "ollama")

#: 成片交付分辨率的硬边界，与 ``Settings.ffmpeg_width`` / ``ffmpeg_height`` 的
#: ge/le 约束一致：Profile 不能比导出管线本身更宽松。
_DELIVERY_SIZE_RANGE = (256, 3840)
_DELIVERY_HEIGHT_RANGE = (256, 2160)
_DELIVERY_FPS_RANGE = (8, 60)


def _video_catalog():
    """惰性取得视频模型档案目录（与 ``comfyui_provider`` 同一做法）。

    ``workflow_service`` 会连带加载 ORM 模型，而 ``app.core`` 属于最底层模块：
    顶层 import 会让「只想读配置」的脚本也被迫初始化数据库依赖，也容易在
    后续演进中形成 ``core -> services -> core`` 的循环导入。
    """
    from app.services import workflow_service

    return workflow_service


def _bad_request(detail: str) -> HTTPException:
    return HTTPException(status_code=400, detail=detail)


def _profile_names_text() -> str:
    """可选档位清单（用于错误提示）。一律 ``.get`` 兜底，避免坏档把报错本身带崩。"""
    return "、".join(
        f"{name}（{entry.get('label') or name}）" for name, entry in PROFILE_CATALOG.items()
    ) or "（无）"


def list_profiles() -> list[dict]:
    """可选档位清单（供设置页 / 错误提示展示）。

    只返回展示所需的**浅层**字段并逐个深拷贝：调用方改了返回值也不会污染
    ``PROFILE_CATALOG``（Profile 是「不可变成套配置」，不允许被就地修改）。
    """
    options: list[dict] = []
    for name, entry in PROFILE_CATALOG.items():
        options.append(
            {
                "name": name,
                "label": entry.get("label") or name,
                "tier": entry.get("tier") or "",
                "description": entry.get("description") or "",
                "image_model": entry.get("image_model") or "",
                "video_model_id": entry.get("video_model_id") or "",
                "video_steps": entry.get("video_steps") or 0,
                "video_fps": entry.get("video_fps") or 0,
                "video_size": list(entry.get("video_size") or []),
                "width": entry.get("width") or 0,
                "height": entry.get("height") or 0,
                "fps": entry.get("fps") or 0,
                "llm_provider": entry.get("llm_provider") or "",
                "llm_model": entry.get("llm_model") or "",
                "narrator_voice": entry.get("narrator_voice") or "",
                "is_default": name == DEFAULT_PROFILE_NAME,
            }
        )
    return options


def profile_issues(profile: dict) -> list[str]:
    """返回 Profile 自身的结构 / 取值问题（**不抛异常**，供批量体检与测试使用）。

    结构问题必须早于任何下标取值：残缺的 Profile 直接 ``profile["width"]``
    只会得到英文 ``KeyError``，作者看不出该补哪个字段。
    """
    if not isinstance(profile, dict):
        return ["算力/模型 Profile 必须是字典结构；请检查 PROFILE_CATALOG 或任务快照中的档位"]
    issues: list[str] = []
    missing = [name for name in _PROFILE_FIELDS if name not in profile]
    if missing:
        issues.append(
            "Profile 缺少字段：" + "、".join(missing)
            + "。请在 app.core.profiles.PROFILE_CATALOG 补齐该档位后重试"
        )
    for name, expected in _PROFILE_FIELDS.items():
        if name not in profile:
            continue
        value = profile[name]
        if isinstance(value, bool) or not isinstance(value, expected):
            wanted = " / ".join(sorted({item.__name__ for item in expected}))
            issues.append(f"Profile 字段 {name} 的类型应为 {wanted}，当前为 {type(value).__name__}")
    if issues:
        return issues

    size = profile["video_size"]
    if len(size) != 2:
        issues.append(f"Profile 字段 video_size 必须是「宽, 高」两个数，当前为 {size!r}")

    for name, text in (
        ("image_model", "图像模型"),
        ("video_model_id", "视频模型档案"),
        ("llm_model", "大模型"),
    ):
        if not str(profile[name] or "").strip():
            issues.append(f"Profile 字段 {name}（{text}）不能为空；留空会让下游悄悄退回默认值")

    # 图像模型 id 的前缀决定架构族，前缀写错会去 ComfyUI 找不存在的清单。
    image_model = str(profile["image_model"] or "")
    matched = [family for prefix, family in _IMAGE_MODEL_FAMILIES.items() if image_model.startswith(prefix)]
    if image_model and not matched:
        issues.append(
            f"图像模型 id {image_model} 的前缀无法识别；合法前缀："
            + "、".join(_IMAGE_MODEL_FAMILIES)
            + "（例如 fast:sd15:<权重名> 或 checkpoint:sdxl:<权重名>）"
        )
    elif matched and profile["image_family"] not in matched:
        issues.append(
            f"Profile 的图像模型 {image_model} 属于 {matched[0]} 架构，"
            f"与声明的 image_family={profile['image_family']} 不一致；请修正其中一项"
        )

    if profile["llm_provider"] not in _LLM_PROVIDERS:
        issues.append(
            f"未知的 LLM 提供商：{profile['llm_provider']}。可选：{'、'.join(_LLM_PROVIDERS)}"
            "（请修改 Profile 的 llm_provider）"
        )

    # 成片交付规格：越界直接拒绝，绝不「先出片再缩放」。
    for name, label, value, (vlow, vhigh) in (
        ("width", "宽度", profile["width"], _DELIVERY_SIZE_RANGE),
        ("height", "高度", profile["height"], _DELIVERY_HEIGHT_RANGE),
        ("fps", "帧率", profile["fps"], _DELIVERY_FPS_RANGE),
    ):
        if not vlow <= value <= vhigh:
            unit = "fps" if name == "fps" else "px"
            issues.append(
                f"成片{label} = {value} {unit} 超出合法范围 {vlow}–{vhigh} {unit}；"
                f"请修改该 Profile 的 {name} 后重试"
            )
    for name, label in (("width", "宽度"), ("height", "高度")):
        value = profile[name]
        if value % 2:
            issues.append(
                f"成片{label} = {value} px 是奇数；H.264（yuv420p）要求宽高均为偶数，"
                "否则导出会失败或出现绿边"
            )
    return issues


#: 冻结快照里由 :func:`freeze_profile_snapshot` 追加、目录里没有的键。
#: 推断档位名时先剔除，否则「快照 -> 档位名」的比对永远不相等。
_SNAPSHOT_ONLY_KEYS = frozenset({"freeze_version", "video_model", "default"})


def _infer_profile_name(profile: dict) -> str:
    """推断字典形态的 Profile 对应哪个已登记档位（用于给快照补 ``name``）。

    只做「去掉 name/profile_name 后与目录项逐字段相等」的保守比对：猜错档位名
    会让快照说自己是另一套配置，因此宁可返回空串交给上游用 label 兜底。
    """
    declared = str(profile.get("name") or profile.get("profile_name") or "").strip()
    if declared:
        return declared
    stripped = {
        key: value
        for key, value in profile.items()
        if key not in _SNAPSHOT_ONLY_KEYS
    }
    for name, entry in PROFILE_CATALOG.items():
        if all(key in entry and entry[key] == value for key, value in stripped.items()):
            return name
    return ""


def _resolve_video_model(entry: dict, profile_name: str) -> dict:
    """把 Profile 声明的视频档案解析成**完全自描述**的模型档案。

    刻意把目录里的权重名／编码器／模板／采样器全部作为 overrides 传入：
    否则 ``.env`` 里残留的 ``VIDEO_MODEL_NAME``（本地档用的 LTX 权重）会悄悄盖掉
    Wan2.1 档案，切到云端档后拿到的仍是本地模型——最难察觉的静默降级。
    """
    catalog_module = _video_catalog()
    model_id = str(entry.get("video_model_id") or "").strip()
    catalog_entry = catalog_module.VIDEO_MODEL_CATALOG.get(model_id)
    if catalog_entry is None:
        available = "、".join(
            f"{item['id']}（{item['label']}）" for item in catalog_module.video_model_options()
        )
        raise _bad_request(
            f"Profile {profile_name} 引用了未知的视频模型档案：{model_id}。可选：{available}。"
            "请修改该 Profile 的 video_model_id，或在 workflow_service.VIDEO_MODEL_CATALOG 注册新档案"
        )
    overrides = {
        "model_id": model_id,
        "steps": entry["video_steps"],
    }
    for key in (
        "model_name", "clip_name", "clip_type", "workflow_template",
        "sampler", "frame_step", "vae_name", "clip_vision_name",
    ):
        if catalog_entry.get(key):
            overrides[key] = catalog_entry[key]
    return catalog_module.resolve_video_profile(overrides)


def validate_profile(profile: dict | str | None = None) -> dict:
    """校验并返回**解析后**的 Profile（越界 / 错配一律抛中文 ``HTTPException(400)``）。

    校验分三层，顺序刻意如此（先便宜的结构检查，再花时间的跨档案一致性）：
        1. Profile 自身：字段齐全、类型正确、交付规格在合法区间；
        2. 视频档案自身：架构 / 模板 / 编码器 / 采样器是否互相兼容；
        3. 生成参数与模型能力：步数、生成分辨率、生成帧率是否越界。
    任何一条都不自动修正——「作者要 20 步、实际跑 8 步」正是项目红线禁止的截断。
    """
    # ``None`` 的语义是「按当前配置解析」，不是「一个不存在的档位名」；
    # 显式传入的**字符串**才走严格查找（未知名字必须 400，绝不退回默认档）。
    if profile is None:
        return resolve_profile()
    if isinstance(profile, str):
        return get_profile(profile)

    issues = profile_issues(profile)
    if issues:
        raise _bad_request(
            "算力/模型 Profile 定义不完整或取值越界：" + "；".join(issues) + "。修正登记后重试"
        )

    # 字典形态也可能夹带一个「目录里没有的档位名」（例如任务快照被手改）。
    # 只要显式给了名字就必须是已登记档位：未登记的档位无法保证成套自洽，
    # 放行等于让一个不存在的组合悄悄跑起来。
    declared = str(profile.get("name") or profile.get("profile_name") or "").strip()
    if declared and declared not in PROFILE_CATALOG:
        raise _bad_request(
            f"未知的算力/模型 Profile：{declared}。可选：{_profile_names_text()}。"
            "请改用已登记的档位，或在 app.core.profiles.PROFILE_CATALOG 注册新档位"
        )
    profile_name = _infer_profile_name(profile) or declared or str(profile["label"])
    video = _resolve_video_model(profile, profile_name)

    compatibility = _video_catalog().video_compatibility_issues(video)
    if compatibility:
        raise _bad_request(
            f"Profile {profile_name} 的视频模型配置不兼容：" + "；".join(compatibility)
            + "。修正该档案的架构 / 模板 / 编码器 / 采样器后重试（不会降级到其它模型）"
        )

    width, height = profile["video_size"]
    parameter_issues = _video_catalog().video_parameter_issues(
        video, steps=profile["video_steps"], fps=profile["video_fps"],
        width=width, height=height,
    )
    if parameter_issues:
        size_low, size_high = video["size_range"]
        fps_low, fps_high = video["fps_range"]
        raise _bad_request(
            f"Profile {profile_name} 的生成参数超出 {video['label']} 的能力："
            + "；".join(parameter_issues)
            + f"。该档案合法范围：步数 {video['min_steps']}–{video['max_steps']}、"
            f"帧率 {fps_low}–{fps_high} fps、宽高 {size_low}–{size_high} px；"
            "请调整 Profile 后重试（不会自动截断成别的值）"
        )

    resolved = deepcopy(dict(profile))
    narrator = str(profile.get("narrator_voice") or "").strip()
    effective_narrator = narrator or str(getattr(settings, "narrator_voice", "") or "").strip()
    resolved["narrator_voice"] = effective_narrator
    resolved["narrator_voice_source"] = "profile" if narrator else ("settings" if effective_narrator else "")
    # 同时给出 name / profile_name：建任务处可能用任意一个键写快照，
    # 两者始终一致，避免下游读到缺失键后再去猜默认档。
    resolved["name"] = profile_name
    resolved["profile_name"] = profile_name
    resolved["video_size"] = list(profile["video_size"])
    resolved.setdefault("default", profile_name == DEFAULT_PROFILE_NAME)
    # 冻结视频模型档案：决定成片外观的全部要素 + 可读版本摘要都在里面
    resolved["video_model"] = video
    resolved["video_model_id"] = video["model_id"]
    resolved["video_model_label"] = video["label"]
    resolved["video_model_version"] = video["model_version"]
    resolved["video_workflow_template"] = video["workflow_template"]
    resolved["video_architecture"] = video["architecture"]
    return resolved


def get_profile(name: str | None = None) -> dict:
    """按名字取**已校验**的 Profile（未知名字抛中文 400 并列出可选项）。

    绝不「抓不到就退回默认档」：作者以为在跑云端高画质档、成片却是本地 LTX，
    属于最坏的静默降级。
    """
    key = str(name or "").strip()
    entry = PROFILE_CATALOG.get(key)
    if entry is None:
        raise _bad_request(
            f"未知的算力/模型 Profile：{key or '（空）'}。可选：{_profile_names_text()}。"
            "请修改 PROFILE_NAME（或 MANHUA_PROFILE_NAME），"
            "或在 app.core.profiles.PROFILE_CATALOG 注册新档位"
        )
    return validate_profile({**deepcopy(entry), "name": key})


def resolve_profile(name: str | None = None) -> dict:
    """解析本次生效的 Profile：显式入参 > ``settings.profile_name`` > ``local_dev``。

    ``settings.profile_name`` 有默认值 ``local_dev``，因此「未配置」永远不会变成
    「没有档位」；但**配错**时一定报错，不会被默认值兜住。
    """
    candidate = (name or "").strip() or str(getattr(settings, "profile_name", "") or "").strip()
    return get_profile(candidate or DEFAULT_PROFILE_NAME)


def profile_settings_overrides(profile: dict | str | None = None) -> dict:
    """把 Profile 折算成 ``Settings`` 字段名口径的覆盖字典（**纯函数**，不写环境变量）。

    用途：启动 / 建任务时把「成套档位」落到配置上。返回的是 ``Settings`` 的**字段名**
    （不是环境变量名），调用方可以直接 ``Settings(**overrides)``；
    绝不由本函数偷偷修改全局 ``settings``——那会让「同进程内两套档位」变成竞态。

    为什么需要它：Profile 里声明的 ``image_model`` / ``video_model_id`` / 交付尺寸
    如果没人消费，就只是文档而非配置（本项目此前的教训：「配置存在但未接线」）。
    先给出这份确定的映射关系，接入点（建任务 / 启动体检）即可按需调用。
    """
    resolved = validate_profile(profile)
    video = resolved["video_model"]
    overrides = {
        "profile_name": resolved["name"],
        "image_model": resolved["image_model"],
        "video_model_id": video["model_id"],
        "video_model_name": video["model_name"],
        "video_clip_name": video["clip_name"],
        "video_clip_type": video["clip_type"],
        "video_workflow_template": video["workflow_template"],
        "video_sampler": video["sampler"],
        "video_steps": video["steps"],
        "video_frame_step": video["frame_step"],
        "video_vae_name": video.get("vae_name", ""),
        "video_clip_vision_name": video.get("clip_vision_name", ""),
        "ffmpeg_width": resolved["width"],
        "ffmpeg_height": resolved["height"],
        "ffmpeg_fps": resolved["fps"],
        "llm_provider": resolved["llm_provider"],
        "model": resolved["llm_model"],
    }
    if resolved.get("narrator_voice_source") == "profile":
        overrides["narrator_voice"] = resolved["narrator_voice"]
    return overrides


def freeze_profile_snapshot(profile: dict | str | None = None) -> dict:
    """把 Profile 深拷贝成可 JSON 序列化的任务快照（建任务后不再受配置变更影响）。

    为什么必须深拷贝：``PROFILE_CATALOG`` 是模块级字典，浅拷贝得到的嵌套
    ``video_size`` / ``video_model`` 仍与原对象共享引用，运行期一次「临时改一下
    列表」就会污染之后所有任务。tuple 一并转成 list，保证能直接写进 JSON 列。
    """
    resolved = validate_profile(profile)
    catalog_module = _video_catalog()
    snapshot = deepcopy({key: value for key, value in resolved.items() if key != "video_model"})
    snapshot["video_size"] = list(resolved["video_size"])
    # 键名与视频任务快照里的 ``video_model_profile`` 对齐：下游 worker 读快照时
    # 用同一套键恢复档案，避免出现「Profile 快照」与「视频任务快照」两套字段口径。
    snapshot["video_model_profile"] = catalog_module.video_profile_snapshot(resolved["video_model"])
    snapshot["freeze_version"] = 1
    return snapshot
