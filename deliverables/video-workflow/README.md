# Storyboard → AnimateDiff MP4

独立 ComfyUI 工作流，不修改 AI Manhua Studio 的 FastAPI、Vue 或现有图片生成逻辑。

## 文件

- `storyboard_animatediff_512x512_8f.json`：拖入 ComfyUI 网页界面的可视化 Workflow。
- `storyboard_animatediff_api.json`：与可视化版对应的 API Prompt，供以后接入自动化；当前未接入项目后端。

## 本机已具备的模型与节点

| 类型 | 文件／节点 | 位置或版本 |
|---|---|---|
| SD 1.5 Anime Checkpoint | `AOM3A1_orangemixs.safetensors`（约 2.13 GB） | `ComfyUI/models/checkpoints/` |
| SD 1.5 Motion Module | `mm_sd_v15_v2.ckpt`（约 1.82 GB） | `ComfyUI/models/animatediff_models/` |
| AnimateDiff Evolved | `ADE_LoadAnimateDiffModel`、`ADE_ApplyAnimateDiffModelSimple`、`ADE_UseEvolvedSampling` | 本机提交 `9257651` |
| VideoHelperSuite | `VHS_VideoCombine`，使用 `video/h264-mp4` | 本机提交 `775ae69` |
| ComfyUI | 原生加载、缩放、VAE、CLIP、KSampler 节点 | 本机 `0.46.0`，提交 `c52bcf7` |

不需要下载额外模型。不要把这个 SD 1.5 motion module 与 Animagine XL 或 SDXL Turbo 混用。

## 默认参数

- 输入：`LoadImage` 中的 `6425097a732f.png`。换成自己的分镜时，在该节点上传或选择新图片。
- 分辨率：512×512，`ImageScale` 节点可改。
- 帧数：8，`RepeatLatentBatch` 的 `amount` 可改。
- FPS：8，`Video Combine` 的 `frame_rate` 可改；默认成片 1 秒。
- Seed：42；Steps：12；CFG：6.5。
- Sampler／Scheduler：Euler／Normal。
- Denoise：0.25，以原图 VAE latent 为起点，优先保留人物、服装、场景和构图。
- Motion Prompt：`CLIP Text Encode (Prompt)` 上方的正向文本框。
- Negative Prompt：下方负向文本框。
- 输出：H.264／yuv420p MP4，无音频、无放大、无额外候选 Batch。

## 运行

1. 启动 ComfyUI：

   ```bash
   cd /Users/fuzhenkai/Desktop/AI-Manhua-Studio/ComfyUI
   .venv/bin/python main.py
   ```

2. 打开 `http://127.0.0.1:8188`，把 `storyboard_animatediff_512x512_8f.json` 拖进画布。
3. 在 `Load Image` 节点选择目标分镜；横版图片若要保持原比例，可同时把宽、高改为 512×288 等 8 的倍数。
4. 修改 Motion Prompt、Negative Prompt 或参数后，点击 **Run**。固定 Seed 可复现；改 Seed 可得到另一版运动。
5. 在 `Video Combine` 节点预览 MP4。文件默认保存到：

   ```text
   ComfyUI/output/AI_Manhua/storyboard_motion_00001.mp4
   ```

## 已完成的测试

- 通过本机 `/object_info` 核对全部 13 种节点及其输入、输出类型。
- 可视化 JSON 的 13 个节点、16 条连接通过双向 link ID、输入输出索引和类型检查。
- 使用相同 API 图在 Apple M2／24 GB／MPS 上完整实跑，节点验证错误为 0。
- 冷启动实测约 **154 秒**，成功生成 `storyboard_motion_00001.mp4`。
- `ffprobe`：H.264、512×512、8 FPS、8 帧、1.000 秒。
- FFmpeg 全帧解码无错误；文件大小约 52 KB。

## 已知限制

- AnimateDiff 的“帧数”通过 temporal latent batch 实现，因此 8 帧在采样器中对应 8 个 latent 时间位置；这里的“Batch Size = 1”指不额外生成多份候选，不是把 `RepeatLatentBatch` 设为 1。
- 这是轻量、短时长图生动画，不是大型文生视频模型。默认仅 1 秒，适合眨眼、轻微发丝或小幅动作；复杂表演、大幅镜头运动容易变形。
- 低 Denoise 有利于一致性，但运动会更弱。可在 0.20–0.35 之间调整；过高会明显改变人物与构图。
- 默认 512×512 会拉伸非方形输入。需要保留横版构图时，应改为 512×288 等比例尺寸。
- Motion Prompt 是整段控制，不是逐帧关键帧控制；本工作流未加入 ControlNet、LoRA、插帧、放大或音频。
- 实跑验证了本机 MPS 兼容性和文件可解码性，不代表所有提示词都能获得理想视觉效果。
