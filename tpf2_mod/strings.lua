function data()
    local bilingual_description = [[将 Transport Fever 2 接入外部 AI / MCP 客户端，并内置本地铁路调度可视化工作台（仅支持 Windows x64，需本机 Python 3.11+）。

提供 59 项 MCP 工具，支持全路网有向拓扑、5 Hz 原生列车遥测、客票余座监控与动态分流、客货分层周期运行图规划、物理共线区间视图、单站实时扣停/待避调度以及车底编组运力管理。发布包默认关闭写权限（只读模式）。

快速启动（在 Mod 根目录执行，先运行 pip install -r mcp_server/requirements.txt）：
- MCP 服务（Streamable HTTP）：python mcp_server/start_http_server.py -> http://127.0.0.1:8766/mcp
- stdio MCP：python mcp_server/start_server.py
- 本地铁路调度台（中/英双语）：python mcp_server/start_api.py -> http://127.0.0.1:8765/

源码开发可选（安装前端依赖后另开终端）：npm --prefix ui/rail-map run dev -> http://127.0.0.1:5173/?view=network

最新版本与更新日志请参考 GitHub Releases：https://github.com/BlackIce417/TPF2Mcp/releases
GitHub 仓库与完整文档：https://github.com/BlackIce417/TPF2Mcp

---

Connects Transport Fever 2 to external AI / MCP clients with a local railway dispatch workbench (Windows x64, Python 3.11+).

Provides 59 MCP tools covering directed rail topology, 5 Hz native train telemetry, native passenger ticketing & dynamic overflow diversion, layered periodic timetable planning, physical corridor views, real-time station dispatching & freight yielding, and rail fleet consist management. Published package is read-only by default.

Quick Start (from this Mod root, after pip install -r mcp_server/requirements.txt):
- MCP (Streamable HTTP): python mcp_server/start_http_server.py -> http://127.0.0.1:8766/mcp
- stdio MCP: python mcp_server/start_server.py
- Local Dispatch UI (ZH/EN): python mcp_server/start_api.py -> http://127.0.0.1:8765/

Optional source development (after installing frontend dependencies, separate terminal): npm --prefix ui/rail-map run dev -> http://127.0.0.1:5173/?view=network

Latest version & release notes: https://github.com/BlackIce417/TPF2Mcp/releases
GitHub & Docs: https://github.com/BlackIce417/TPF2Mcp]]

    return {
        en = {
            TPF2_MCP_NAME = "tpf2mcp",
            TPF2_MCP_DESCRIPTION = bilingual_description,
        },
        zh = {
            TPF2_MCP_NAME = "tpf2mcp",
            TPF2_MCP_DESCRIPTION = bilingual_description,
        },
    }
end
