<script setup>
import { onMounted } from "vue";
import {
  availableImageModels,
  imageModelsError,
  imageModelsLoading,
  loadImageModels,
  selectedImageModel,
  selectedImageModelInfo,
} from "../composables/imageModel";

onMounted(() => loadImageModels().catch(() => {}));
</script>

<template>
  <div class="model-control">
    <label class="model-select">
      <span>图片生成模型</span>
      <select
        v-model="selectedImageModel"
        :disabled="imageModelsLoading || !availableImageModels.length"
        aria-label="图片生成模型"
      >
        <option v-for="model in availableImageModels" :key="model.id" :value="model.id">
          {{ model.label }}
        </option>
        <option v-if="!availableImageModels.length" value="">
          {{ imageModelsLoading ? "正在读取 ComfyUI 模型…" : "未检测到可用模型" }}
        </option>
      </select>
    </label>
    <span v-if="imageModelsError" class="model-hint error">{{ imageModelsError }}</span>
    <span v-else class="model-hint">
      <template v-if="selectedImageModelInfo?.family === 'sd15_lcm'">
        默认快速流程：AOM3＋LCM 4 步采样，使用 IPAdapter 读取角色和场景资产图，不经过 Omni。
      </template>
      <template v-else-if="selectedImageModel?.startsWith('gguf:')">
        轻量模式：Q5 GGUF＋FP4 文本编码器，保留分镜提示词、项目风格和 Omni 参考图。
      </template>
      <template v-else-if="selectedImageModelInfo?.family === 'z_image'">
        BF16／INT8 只切换模型权重，分镜提示词、项目风格和 Omni 参考图保持一致。
      </template>
      <template v-else-if="selectedImageModelInfo?.family === 'sdxl_turbo'">
        SDXL Turbo 使用 4 步快速采样；不使用 Omni 参考图和负面提示词引导。
      </template>
      <template v-else-if="['sdxl', 'sd15'].includes(selectedImageModelInfo?.family)">
        {{ selectedImageModelInfo.family === "sdxl" ? "SDXL" : "SD 1.5" }} 使用完整 checkpoint 与匹配采样参数；此工作流不使用 Z-Image Omni 参考图。
      </template>
      <template v-else>
        {{ selectedImageModel ? "正在读取所选模型配置…" : "请先在 ComfyUI 安装可用模型" }}
      </template>
    </span>
  </div>
</template>

<style scoped>
.model-control{display:flex;flex-direction:column;gap:5px;min-width:min(280px,100%)}
.model-select span{display:block;font-size:11px;color:var(--text-secondary);margin-bottom:5px}
.model-select select{width:100%;min-height:38px;background:var(--surface);border:1px solid var(--border);border-radius:8px;padding:7px 10px;color:var(--text)}
.model-hint{font-size:11px;color:var(--text-secondary)}
.model-hint.error{color:var(--danger,#b42318)}
</style>
