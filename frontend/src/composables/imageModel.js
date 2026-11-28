import { computed, ref, watch } from "vue";
import { api } from "../services/api";

const DEFAULT_IMAGE_MODEL = "fast:sd15:AOM3A1_orangemixs.safetensors";
const LEGACY_DEFAULT_MODELS = [
  "unet:z_image_turbo_bf16.safetensors",
  "gguf:z-image-turbo-Q5_K_M.gguf",
];
const storedModel = window.localStorage.getItem("manhua-image-model");
const fastDefaultApplied = window.localStorage.getItem("manhua-fast-default-v1");
const initialModel = !fastDefaultApplied && (!storedModel || LEGACY_DEFAULT_MODELS.includes(storedModel))
  ? DEFAULT_IMAGE_MODEL
  : storedModel || DEFAULT_IMAGE_MODEL;
window.localStorage.setItem("manhua-fast-default-v1", "1");

export const selectedImageModel = ref(initialModel);
export const availableImageModels = ref([]);
export const selectedImageModelInfo = computed(
  () => availableImageModels.value.find((model) => model.id === selectedImageModel.value) || null
);
export const imageModelsLoading = ref(false);
export const imageModelsError = ref("");

let modelsRequest;

watch(selectedImageModel, (model) => {
  if (model) window.localStorage.setItem("manhua-image-model", model);
  else window.localStorage.removeItem("manhua-image-model");
});

export function loadImageModels() {
  if (modelsRequest) return modelsRequest;
  imageModelsLoading.value = true;
  imageModelsError.value = "";
  modelsRequest = api.imageModels()
    .then(({ models, default_model: defaultModel }) => {
      availableImageModels.value = models;
      const legacyModel = models.find(
        (model) => model.name === selectedImageModel.value
      );
      if (legacyModel) {
        selectedImageModel.value = legacyModel.id;
      } else if (!models.some((model) => model.id === selectedImageModel.value)) {
        selectedImageModel.value = defaultModel || models[0]?.id || "";
      }
      return models;
    })
    .catch((error) => {
      imageModelsError.value = error.message;
      throw error;
    })
    .finally(() => {
      imageModelsLoading.value = false;
      modelsRequest = null;
    });
  return modelsRequest;
}
