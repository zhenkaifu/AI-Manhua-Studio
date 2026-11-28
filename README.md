# AI Manhua Studio

AI Manhua Studio 是一个面向 AI 漫剧创作的人机协作工作台：从小说、故事设定或剧本文档出发，经过可审核、可修改、可退回的流程，最终直接合成并导出完整可发布的漫剧 MP4 视频。

## 终极目标

**用最短、最稳定的自动化流水线，把一部小说连续制作成多集可发布的 AI 漫剧 MP4，并在云端 GPU 环境高效运行。**

```text
小说 / 故事设定
    ↓
剧本与关键资产（角色 / 核心场景）
    ↓
分镜脚本 ＋ TTS 配音先行（用配音真实时长决定镜头时长）
    ↓
云端 GPU 生图（人工选定稿图）→ 云端 GPU 图生视频
    ↓
FFmpeg 一键合成（镜头视频 ＋ 配音 ＋ 字幕 ＋ BGM）→ 完整单集 MP4
```

## 开源经验借鉴与流程精简原则

前期在本地设备调试生图/视频模型的量化兼容、分辨率折衷和繁琐流程占用了大量时间。结合社区成熟开源 AI 漫剧项目（如 `ArcReel`、`Toonflow`、`AI-Comic-Video-Generator`、`vedGen`）的工程实践，本项目明确采取以下**最快直达终极目标**的精简策略：

1. **本地只跑通链路，不在本地死磕画质**：本地环境只用于验证任务队列、API 契约、状态持久化与文件流转是否正常；生图和视频的画质、分辨率、一致性直接交给**云端 GPU（远程 ComfyUI 或云端商业模型 API）**解决，停止针对本地低显存/Apple Silicon 的模型魔改与参数调优。
2. **配音先行，替代盲猜时长与复杂剪辑**：开源漫剧流水线的核心经验是先用 TTS（如免显卡的 `edge-tts` 或云端语音 API）生成台词音频，**直接按音频实际时长决定镜头时长和字幕时间轴**，大幅降低后续音画同步复杂度。
3. **FFmpeg 一键成片，先不造重型剪辑器**：先用 FFmpeg 自动化管线完成「视频片段 ＋ 配音 ＋ SRT 字幕 ＋ BGM」拼接并导出整集 MP4，跑通闭环后再按需补微调能力，不做复杂的网页端非线性剪辑器。
4. **保留人工定稿，削减多余卡点**：保留核心人机把关（剧本确认、角色形象确认、分镜定稿图选择），精简或放宽非必要的强锁定审批门槛，让创作者能从小说更快直达出片。
5. **直接复用成熟开源组件**：文本用 DeepSeek API，配音优先 `edge-tts` / 云端 TTS，视觉工作流直接复用云端标准 ComfyUI 工作流（如 Flux / SDXL + Wan 2.1 / LTX-Video）或成熟云端 API，合成用 FFmpeg，不重复造轮子。

## 精简后的 5 步核心工作流

1. **故事与剧本**：上传小说/设定，AI 拆解分集大纲与保留原文细节的剧本（支持快速直达，不强制多道前置审批卡死）。
2. **关键资产**：提取需要跨镜头统一的**主角**与**核心场景**参考图；一次性小配角和普通背景直接留给分镜生成。
3. **分镜与配音**：生成镜头描述与台词；优先生成角色配音与字幕时间轴，自动对齐每个镜头的目标时长。
4. **画面定稿与视频生成**：调用云端 GPU 生成多候选图并人工选定稿，再将定稿图送入图生视频生成动态 MP4。
5. **一键合成与导出**：通过 FFmpeg 自动拼接镜头视频、配音音轨、字幕与背景音乐，导出整集完整 MP4。

## 当前进度与最短实现路径

### 当前已具备的能力

- 后端 FastAPI + SQLAlchemy + 异步任务队列，前端 Vue 3 工作台。
- 已跑通：故事设定、剧集规划、小说章节管理、剧本生成、角色/场景/道具资产管理、分镜制作、ComfyUI 多模型生图与版本选择。
- 已完成基础验证：使用 **LTX-Video 2B** 跑通单镜头定稿图转 MP4（支持 Motion Prompt、Seed、尺寸与时长参数）以及 JSON 制作包导出。

### 接下来只做这 4 步（MVP → 云端 GPU 部署）

> 说明：以下为规划中的最短收尾步骤，当前尚未全部上线。

1. **Step 1：接入远程云端 GPU / 模型 API（1 步摆脱本地算力限制）**
   - 将当前固定连接本机 `127.0.0.1:8188` 的 ComfyUI 地址改为可配置环境变量，直接指向云端 GPU 实例（如 AutoDL / RunPod / 云服务器上的标准 ComfyUI），或直接接入云端生图/视频 API。
   - 停止继续在本地调试量化模型和低分辨率参数。
2. **Step 2：补齐最简角色配音（TTS）**
   - 优先接入 `edge-tts`（零 GPU 依赖、免费、支持多音色）作为默认通道，并预留云端 TTS Provider。
   - 按分镜台词生成配音 MP3，记录真实音频时长，提供试听与重新生成。
3. **Step 3：补齐 FFmpeg 一键合成整集 MP4**
   - 在现有单镜头视频与配音之上，增加后端 FFmpeg 合成服务：按镜头顺序对齐配音/视频时长、烧录或封装字幕、混入可选 BGM，直接输出完整单集 MP4。
   - **至此即跑通完整产品闭环。**
4. **Step 4：流程减负与云端部署上线**
   - 合并前端过于细碎的阶段入口，放宽非必要阶段的强制锁定，提供一键/半自动推进。
   - 使用 Docker 容器化部署 FastAPI 控制平台与 Vue 静态前端，云端 GPU 专注跑图像与视频生成任务。

## 技术架构

```text
Vue 云端前端（静态站点 / CDN）
    ↓ HTTPS
FastAPI 控制平台（项目、剧本、资产、任务队列、FFmpeg 合成）
    ├── 文本 Provider：DeepSeek API（或本地 Ollama 兜底）
    ├── 配音 Provider：Edge-TTS / 云端 TTS API
    ├── 图片 Provider：云端 GPU ComfyUI / 云端生图 API（本地 ComfyUI 可选）
    └── 视频 Provider：云端 GPU ComfyUI (Wan2.1 / LTX) / 云端视频 API
```

- 后端：Python 3.11+、FastAPI、SQLAlchemy、Pydantic
- 前端：Vue 3、Vite
- 数据库与存储：本地开发使用 SQLite + 本地目录；云端生产按需切换 PostgreSQL + 对象存储（S3 兼容）

## 本地开发与功能验证（精简版）

本地开发只需要**跑通文本、队列与基础生成链路**即可，不强制要求本机具备高性能显卡。

### 环境要求

- Python 3.11+
- Node.js 18+
- DeepSeek API Key（推荐，免去本地跑大语言模型的显存开销；也支持本地 Ollama）
- 可选：ComfyUI（本地仅用于接口联调，或直接对接远程云端 ComfyUI）

### 1. 配置环境变量

```bash
cp backend/.env.example backend/.env
```

编辑 `backend/.env`：

```dotenv
DEEPSEEK_API_KEY=your_deepseek_api_key
MANHUA_LLM_PROVIDER=deepseek
MANHUA_DEEPSEEK_MODEL=deepseek-chat
MANHUA_DEEPSEEK_BASE_URL=https://api.deepseek.com
```

如无网络或仅做离线文本测试，可改用本地 Ollama：

```dotenv
MANHUA_LLM_PROVIDER=ollama
MANHUA_MODEL=qwen3:4b
MANHUA_OLLAMA_URL=http://localhost:11434/api/chat
```

### 2. 安装依赖

```bash
cd backend
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt

cd ../frontend
npm install
```

### 3. 启动与停止

在项目根目录运行：

```bash
./start.sh
```

访问地址：

- 前端工作台：http://localhost:5173
- 后端 API：http://localhost:8000
- Swagger 接口文档：http://localhost:8000/docs

停止服务：

```bash
./stop.sh
```

> 提示：应用自动拉起的本地 ComfyUI 会在任务队列空闲后自动关闭；`./stop.sh` 不会强行关闭用户手动启动的外部 ComfyUI 进程。

## 环境变量说明

|变量|默认值|用途|
|---|---|---|
|`DEEPSEEK_API_KEY`|空|DeepSeek API 密钥|
|`MANHUA_LLM_PROVIDER`|`deepseek`|选择 `deepseek` 或 `ollama`|
|`MANHUA_DEEPSEEK_MODEL`|`deepseek-chat`|DeepSeek 模型名|
|`MANHUA_DEEPSEEK_BASE_URL`|`https://api.deepseek.com`|DeepSeek OpenAI 兼容接口地址|
|`MANHUA_MODEL`|`qwen3:4b`|本地 Ollama 模型名|
|`MANHUA_OLLAMA_URL`|`http://localhost:11434/api/chat`|本地 Ollama 聊天接口|

## 安全说明

不要将真实 API Key 提交到 Git 仓库。所有密钥统一保存在 `backend/.env`（已被 `.gitignore` 忽略）或部署环境的环境变量中。
