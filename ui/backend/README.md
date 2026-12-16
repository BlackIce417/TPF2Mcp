# UI FastAPI 后端

从项目或完整 Mod 根目录运行：

```text
python ui/backend/start_api.py
```

默认 127.0.0.1:8765，OpenAPI 文档 `/api/docs`，可使用 `--port` 等参数。
Python 依赖见 requirements.txt；源码开发继续使用项目内 .venv。

- `tpf2_ui/server.py`：服务组装和命令行配置。
- `tpf2_ui/web_app.py`：HTTP 路由。
- `tpf2_ui/web_state.py`：数据聚合、缓存和后台任务。
- `tpf2_ui/web_store.py`：Web 操作存储。
- `tpf2_ui/station_preview.py`：站场预览生成。
- `tpf2_ui/station_log.py`：车站事件日志。
- `tpf2_ui/rail_live.py`：保留的实时轨道辅助模块。

后端依赖同一项目的 mcp_server/src 中的共享业务、算法和通信库，但无需启动 MCP HTTP 服务。
数据缓存仍为根目录 var/rail-map，运行状态仍为 var/mcp，不因代码迁移而移动。
现有 `mcp_server/start_api.py`、`tools/web/serve-rail-map.py` 以及 `tpf2_mcp.web.*` 仅作兼容入口。
旧 Bridge 刷新链路的迁移不在本次目录调整中。
