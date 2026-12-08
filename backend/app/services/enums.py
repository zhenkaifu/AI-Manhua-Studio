"""跨服务共享的枚举 / 标记常量（**唯一来源**，禁止各处再手写同值字符串）。

为什么单独放一个模块：``image_generation_service`` 与 ``voice_generation_service``
互相依赖（前者在 ``_job_out`` 里读配音的逐行计划，后者在生成任务时复用前者的
任务输出结构）。以往 ``"voice"`` 在两边各写一次、靠注释 + 契约测试「口头对齐」，
一旦有人改了其中一处，配音任务的 ``line_plan`` / ``line_state`` 会静默变成 None，
前端只能靠猜——本模块把常量下沉到零依赖处，两边共同 import。
"""

#: 配音任务在 ``GenerationJob.target_type`` 里的标记。
VOICE_TARGET_TYPE = "voice"

__all__ = ["VOICE_TARGET_TYPE"]
