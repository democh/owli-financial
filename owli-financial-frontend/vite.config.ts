/// <reference types="vitest" />
import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'
import path from 'path'

export default defineConfig({
  plugins: [react(), tailwindcss()],
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    rollupOptions: {
      output: {
        // 将稳定的大体积依赖拆为独立 vendor chunk：浏览器并行加载 + 长效缓存
        // （依赖升级频率远低于业务代码，hash 不变即可命中缓存）。
        // 注意 mermaid 已通过 dynamic import 按需加载（见 MermaidBlock.tsx），
        // 不要在此手动指定，否则会被提升为同步 chunk。
        manualChunks(id: string) {
          if (!id.includes('node_modules')) return
          if (
            ['/node_modules/react/', '/node_modules/react-dom/', '/node_modules/scheduler/',
             '/node_modules/react-router/', '/node_modules/react-router-dom/']
              .some((p) => id.includes(p))
          ) {
            return 'react-vendor'
          }
          if (id.includes('/node_modules/echarts/') || id.includes('/node_modules/zrender/')) {
            return 'echarts'
          }
          if (id.includes('/node_modules/klinecharts/')) {
            return 'klinecharts'
          }
          if (
            ['/node_modules/react-markdown/', '/node_modules/remark-', '/node_modules/rehype-',
             '/node_modules/micromark', '/node_modules/mdast', '/node_modules/hast',
             '/node_modules/unified/', '/node_modules/unist', '/node_modules/vfile',
             '/node_modules/katex/', '/node_modules/highlight.js/', '/node_modules/lowlight/',
             '/node_modules/devlop/', '/node_modules/estree-', '/node_modules/comma-separated-tokens/',
             '/node_modules/property-information/', '/node_modules/space-separated-tokens/',
             '/node_modules/zwitch/', '/node_modules/trim-lines/', '/node_modules/bail/',
             '/node_modules/trough/', '/node_modules/is-plain-obj/', '/node_modules/extend/']
              .some((p) => id.includes(p))
          ) {
            return 'markdown'
          }
        },
      },
    },
  },
  test: {
    globals: true,
    environment: 'jsdom',
  },
  server: {
    port: 5173,
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8000',
        changeOrigin: true,
      },
      '/ws': {
        target: 'ws://127.0.0.1:8000',
        ws: true,
      },
    },
  },
})
