# AI Manhua Studio — 云端 GPU 一键部署指南（`cloud_hq` 档位）

本指南面向 **AutoDL / RunPod / 阿里云 GPU / 独立 Linux GPU 服务器**，帮助你用最短路径将 AI Manhua Studio 切换到云端高画质档位（`cloud_hq`），并通过启动前环境体检（Preflight Doctor）确保节点、权重、FFmpeg、中文字体与 LLM 全部就绪后再启动服务。

---

## 1. 推荐硬件与基础环境

| 项目 | 最低可用 | 推荐配置（`cloud_hq` 流畅出片） |
| --- | --- | --- |
| GPU 显存 | 24 GB（RTX 3090 / 4090 / A10） | 24–48 GB（RTX 4090 / L40S / A100） |
| 系统内存 | 32 GB | 64 GB |
| 持久化磁盘 | 80 GB（权重 + 数据卷） | 150 GB+ |
| 操作系统 | Ubuntu 22.04 LTS | Ubuntu 22.04 LTS + CUDA 12.1+ |
| 运行时 | Python 3.10+ / Node.js 20+ / FFmpeg | Python 3.12 / Node.js 20 LTS / FFmpeg 6+ |

> **说明**：`cloud_hq` 档位成套规格（定义见 `backend/app/core/profiles.py`）：
> - **图像模型**：SDXL 动漫底模（`checkpoint:sdxl:animagineXL_v31.safetensors`）
> - **视频模型**：Wan2.1 I2V 14B（`wan21`，`uni_pc` 20 步，1280×720 @ 24fps）
> - **成片交付**：1080p / 30fps MP4（FFmpeg 合成 + SRT 字幕）
> - **角色配音**：Edge-TTS（零显存、免 API Key）
> - **剧本与分镜 LLM**：DeepSeek API（`deepseek-chat`）

---

## 2. 云端 ComfyUI 必需节点与权重清单

在启动本平台之前，请确保云端 ComfyUI 实例已启动并安装以下节点与权重（与 `python -m app.cli.preflight --profile cloud_hq` 的逐项校验完全一致）：

### 2.1 必需自定义节点

1. **ComfyUI-VideoHelperSuite**（提供 `VHS_VideoCombine` 出片节点）
2. ComfyUI 核心内置节点（请保持 ComfyUI 更新至支持 Wan2.1 I2V 的版本）：
   - 图像链：`CheckpointLoaderSimple`、`CLIPTextEncode`、`EmptyLatentImage`、`KSampler`、`VAEDecode`、`SaveImage`
   - 视频链：`UNETLoader`、`CLIPLoader`、`VAELoader`、`CLIPVisionLoader`、`LoadImage`、`CLIPVisionEncode`、`WanImageToVideo`

### 2.2 必需模型权重与放置目录

| 用途 | 权重文件名 | ComfyUI 放置目录 | 可覆盖环境变量 |
| --- | --- | --- | --- |
| SDXL 动漫图像底模 | `animagineXL_v31.safetensors` | `models/checkpoints/` | `IMAGE_MODEL` |
| Wan2.1 I2V 14B UNET | `wan2.1_i2v_480p_14B_fp8_e4m3fn.safetensors` | `models/diffusion_models/` | `VIDEO_MODEL_NAME` |
| Wan2.1 文本编码器 | `umt5_xxl_fp8_e4m3fn_scaled.safetensors` | `models/text_encoders/` | `VIDEO_MODEL_CLIP_NAME` |
| Wan2.1 独立 VAE | `wan_2.1_vae.safetensors` | `models/vae/` | `VIDEO_MODEL_VAE_NAME` |
| Wan2.1 CLIP Vision | `clip_vision_h.safetensors` | `models/clip_vision/` | `VIDEO_MODEL_CLIP_VISION_NAME` |

> 若云端镜像已预装同名但文件名略有不同的权重，可在 `backend/.env` 中用上表右侧环境变量覆盖，无需改代码。**切勿混用不兼容的架构 / 编码器 type / 工作流模板**，系统会在提交前直接拦下并给出中文报错。

---

## 3. 五步即插即用部署

### Step 1：安装系统依赖与项目依赖

```bash
# 1. 安装 FFmpeg 与中文字体（缺少中文字体会降级为外挂 .srt，无法烧录硬字幕）
sudo apt-get update && sudo apt-get install -y ffmpeg fonts-noto-cjk

# 2. 初始化后端虚拟环境
cd backend
python3 -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt
cd ..

# 3. 安装前端依赖
cd frontend
npm install
cd ..
```

### Step 2：准备云端环境变量（严禁提交密钥）

```bash
cp deploy/.env.cloud.example backend/.env
```

编辑 `backend/.env`，**至少修改以下两项**：

```dotenv
# 替换为你的真实 DeepSeek API Key（示例占位符会被体检判红）
DEEPSEEK_API_KEY=your_deepseek_api_key

# 指向你的云端 ComfyUI 地址：
# - ComfyUI 与本服务同机部署：http://127.0.0.1:8188
# - 远程独立 GPU 容器：https://your-cloud-comfyui.example.com
COMFYUI_BASE_URL=http://127.0.0.1:8188

# 若云端 ComfyUI 反代开启了 Bearer 鉴权，补充：
# COMFYUI_API_KEY=
```

> **安全提示**：`backend/.env` 已被 `.gitignore` 忽略。切勿把真实 API Key / Token 写入 `deploy/.env.cloud.example`、`backend/.env.example`、前端代码或 Git 提交中。

### Step 3：运行启动前环境体检（Preflight Doctor）

```bash
cd backend
.venv/bin/python -m app.cli.preflight --profile cloud_hq
```

体检输出遵循统一三色语义与退出码契约：
- **绿灯（`ok`，退出码 `0`）**：全部 5 个维度（Profile、存储可写性、FFmpeg 与中文字体、LLM 配置与连通性、ComfyUI 节点与权重）均就绪。
- **黄灯（`warn`，退出码 `0`）**：允许启动但存在明确降级（例如缺少中文字体 → 改挂外挂 `.srt`；WebSocket 握手失败 → 无实时进度条但任务可完成）。
- **红灯（`error`，退出码 `1`）**：存在必然导致流水线失败的缺失项，请按报告中的 `· 缺失` 与 `→ 修复` 处理。

如需机器可读输出或无网环境仅核对配置，可分别附加 `--json` 或 `--skip-llm-network`：

```bash
.venv/bin/python -m app.cli.preflight --profile cloud_hq --json
.venv/bin/python -m app.cli.preflight --profile cloud_hq --skip-llm-network
```

### Step 4：一键启动云端服务

```bash
bash deploy/start_cloud.sh
```

脚本执行顺序：
1. 加载 `backend/.env` 并锁定 `PROFILE_NAME=cloud_hq`；
2. **强制执行** `python -m app.cli.preflight --profile cloud_hq`，红灯立刻中止并打印修复指引，绝不带病启动；
3. 体检通过后拉起后端 FastAPI（默认 `0.0.0.0:8000`）与前端 Vite（默认 `0.0.0.0:5173`，加 `--preview` 可走生产构建静态预览）；
4. 校验前后端进程存活并输出日志文件与 PID 路径（默认 `/tmp/manhua_cloud/`）。

### Step 5：从本地浏览器访问云端工作台

由于前端默认通过 `http://127.0.0.1:8000` 请求后端且后端 CORS 白名单默认开放 `localhost:5173` / `127.0.0.1:5173`，**最推荐、零代码改动且最安全的方式是使用 SSH 本地端口转发**：

```bash
# AutoDL / RunPod / 云服务器通用 SSH 隧道示例
ssh -CNg -L 5173:127.0.0.1:5173 -L 8000:127.0.0.1:8000 -p <SSH端口> root@<云主机地址>
```

隧道建立后，直接在本地浏览器打开：
- 工作台首页：`http://localhost:5173`
- 后端健康检查：`http://localhost:8000/`
- 启动前体检接口：`http://localhost:8000/api/v1/preflight?profile_id=cloud_hq`

---

## 4. 本地开发档（`local_dev`）与云端档（`cloud_hq`）快速切换

两套档位共用同一套代码与流水线，切换只需修改 `backend/.env` 中的 `PROFILE_NAME`（及对应 `COMFYUI_BASE_URL` / LLM 配置）：

| 对比维度 | `local_dev`（本地轻量档） | `cloud_hq`（云端高画质档） |
| --- | --- | --- |
| 图像模型 | SD1.5 LCM + IPAdapter (`AOM3A1_orangemixs.safetensors`) | SDXL 动漫 (`animagineXL_v31.safetensors`) |
| 视频模型 | LTX-Video 2B distilled（8 步，512×288 @ 8fps） | Wan2.1 I2V 14B（20 步，1280×720 @ 24fps） |
| 成片导出 | 1280×720 @ 30fps | 1920×1080 @ 30fps |
| 剧本 LLM | 本地 Ollama (`qwen3:4b`) | DeepSeek API (`deepseek-chat`) |
| 体检命令 | `python -m app.cli.preflight --profile local_dev` | `python -m app.cli.preflight --profile cloud_hq` |

---

## 5. 数据持久化与停止服务

建议在云端容器将以下三个目录挂载到持久化数据盘（如 AutoDL 的 `/root/autodl-tmp/`），避免销毁实例后丢失项目与成片：
- `data/`：SQLite 数据库（`data/database/manhua.db`）、分镜图/配音/视频素材及 `temp/segment_cache/` 片段缓存
- `deliverables/`：不可变整集导出成片（`v1/episode.mp4`、`v2/episode.mp4`、外挂 `.srt`）
- `output/`：剧本 JSON 归档

停止服务：

```bash
./stop.sh
# 或按启动脚本打印的 PID 停止：
kill "$(cat /tmp/manhua_cloud/backend.pid)" "$(cat /tmp/manhua_cloud/frontend.pid)"
```

---

## 6. 常见红灯 / 黄灯排错速查

| 体检提示 | 级别 | 原因与修复方式 |
| --- | --- | --- |
| `DeepSeek API Key 仍是占位符` / `未配置` | 红灯 | 编辑 `backend/.env`，将 `DEEPSEEK_API_KEY` 替换为真实有效密钥 |
| `鉴权被拒绝（HTTP 401/403）` | 红灯 | DeepSeek Key 无效或余额不足，请更换密钥后重跑体检 |
| `无法连接 ComfyUI` | 红灯 | 确认云端 ComfyUI 已启动，且 `COMFYUI_BASE_URL` 在当前主机可达（如 `curl $COMFYUI_BASE_URL/object_info`） |
| `缺 N 个节点 / 缺 M 份权重` | 红灯 | 按体检报告点名的节点名与权重路径，补装 `ComfyUI-VideoHelperSuite` 或将权重放入对应 `models/` 子目录并重启 ComfyUI |
| `存储作用域不可写` | 红灯 | 检查 `data/`、`deliverables/`、`output/` 目录权限与磁盘剩余空间 |
| `缺少中文字体` | 黄灯 | 执行 `sudo apt-get install -y fonts-noto-cjk`，或在 `backend/.env` 设置 `FFMPEG_SUBTITLE_FONT` |
| `WebSocket 不可用` | 黄灯 | 若配置了 `COMFYUI_API_KEY`，确认反向代理转发了 WS 升级请求的 `Authorization` 头，或显式设置 `COMFYUI_WS_URL` |
| Edge-TTS 合成超时 | 运行期 | 云端机房无法直连微软语音端点时，在 `backend/.env` 配置 `TTS_PROXY=http://127.0.0.1:7890` |
