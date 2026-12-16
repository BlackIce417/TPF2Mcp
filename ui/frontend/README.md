# TPF2 Vue 前端

独立 UI 工程：Vue 3 + Vue Router 4 + Vite。`ui/rail-map` 为待迁移旧前端。

在仓库根目录运行：

```powershell
npm --prefix ui/frontend ci
npm --prefix ui/frontend run dev
```

访问 http://127.0.0.1:5174/ 。保存组件自动热更新，端口占用时明确报错。
API 代理到 http://127.0.0.1:8765 ，启动前可设置 `TPF2_API_TARGET`。
后端通过 `python ui/backend/start_api.py` 单独启动，代码位于 `ui/backend/tpf2_ui/`。

```powershell
npm --prefix ui/frontend run build
npm --prefix ui/frontend run preview
```

构建输出为本目录 `dist/`，预览端口 4174。相对资源路径和 Hash 路由无需服务器路由重写。
生产需 HTTP 静态服务，并配置 `/api` 转发或同源 API；preview 仅供本地验收。
玩家使用预构建资源，无需 Node/npm。现有完整 Mod 打包仍指向旧前端，正式切换待业务迁移后完成。

`src/api` 为请求层，`src/router` 为路由，`src/views` 为页面，`src/styles` 为公共样式。
主页现接入 `/api/rail/manifest` 静态物理拓扑，远景使用概览链，放大后通过 `/api/rail/tile/{key}` 加载视口内真实轨道曲线。
支持平移、鼠标中心缩放、搜索定位车站、站台显示、上跨提示和线路走向高亮。
地图组件为 `src/components/TopologyMap.vue`，Pixi 渲染器为 `src/maps/topology-renderer.js`；无实时列车数据请求。
“重新读取”重载后端现有静态路网，不触发游戏采集。当前调度操作尚未迁移。
