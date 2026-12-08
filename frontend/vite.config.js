import { fileURLToPath, URL } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { defineConfig } from 'vite'

// https://vite.dev/config/
export default defineConfig({
  plugins: [vue()],
  // T18：ShotVoicePanel 等组件使用 `@/components/...` 别名导入纯函数与组件，
  // 必须在这里显式声明别名，否则 npm run build 会报模块解析失败。
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url)),
    },
  },
})
