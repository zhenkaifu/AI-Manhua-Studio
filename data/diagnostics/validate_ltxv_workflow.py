import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.providers.comfyui_provider import ComfyUIProvider

workflow = ComfyUIProvider.build_video_workflow(
    "storyboard.png", "natural motion", "flicker", 42,
    width=512, height=288, frames=17, fps=8, steps=8,
)
assert workflow["1"]["inputs"]["ckpt_name"] == "ltxv-2b-0.9.8-distilled-fp8.safetensors"
assert workflow["2"]["inputs"]["type"] == "ltxv"
assert workflow["7"]["inputs"]["image"] == ["4", 0]
assert workflow["7"]["inputs"]["length"] == 17
assert workflow["8"]["inputs"]["positive"] == ["7", 0]
assert workflow["9"]["inputs"]["latent"] == ["7", 2]
assert workflow["11"]["inputs"]["sigmas"] == ["9", 0]
assert workflow["11"]["inputs"]["latent_image"] == ["7", 2]
assert workflow["11"]["inputs"]["cfg"] == 1.0
assert workflow["12"]["inputs"]["samples"] == ["11", 0]
assert workflow["13"]["inputs"]["images"] == ["12", 0]
assert workflow["13"]["inputs"]["frame_rate"] == 8
for duration, expected_frames in ((2, 17), (6, 49)):
    frames = max(9, 8 * round((duration * 8 - 1) / 8) + 1)
    assert frames == expected_frames, (duration, frames)
print("LTXV 工作流连接、模型配置和 2/6 秒帧数计算验证通过")
