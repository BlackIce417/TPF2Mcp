import {defineConfig} from 'vite';
import vue from '@vitejs/plugin-vue';
const proxy = {'/api': {target: process.env.TPF2_API_TARGET || 'http://127.0.0.1:8765'}};
export default defineConfig({base: './', plugins: [vue()], server: {proxy}, preview: {proxy}, build: {outDir: 'dist'}});
