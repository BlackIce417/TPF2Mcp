function data()
    local bilingual_description = [[TPF2 MCP —— 将 Transport Fever 2 接入外部 AI / MCP 客户端，并内置本地铁路调度可视化工作台（仅支持 Windows x64，需本机 Python 3.11+，默认只读模式）。

主要功能（59 项 MCP 工具 + Vue 3 中/英双语本地调度台）：
1. 客票系统与动态余座分流（v0.6.0 新增）：
   - 原生 B+ 按车次与有向站间区段余座账本，实时监控各客运铁路候车人数、在线客座率、下班车净余座与预计到达时间；
   - 双向双轨中轴线停站余票视图（兼容单向越行不停靠站与环线），支持按候车人数排序、仅看拥堵与同区间其他线路对比；
   - 开启「自动分流」后，原选满员线路的新增旅客将自动引导至同走廊有真实余座的平行客运铁路线，防止超卖且不把铁路客流推向私家车或步行。
2. 全网铁路拓扑与立交咽喉视图：
   - 基于游戏三维轨道坐标绘制全网拓扑，自动识别上下跨立交桥梁遮挡层级、站台股道、道岔咽喉与线路所（支持自定义命名与轨道改造后自动继承）。
3. 分层周期运行图与单站实时调度：
   - 按实际走行有向轨道边划分物理共线区间与单线闭环交路，支持客货/速度分级排图、多层锁定叠加与单站扣停/放行/货车待避调度。
4. 5 Hz 原生遥测与车底编组管理：
   - 双缓冲共享内存低开销导出列车实时位置、速度、限速、载客载货与前方路径，支持购车、克隆、加减车厢、重编、整列替换、派线、回库与售车。

快速启动（在 Mod 根目录执行，先运行 pip install -r mcp_server/requirements.txt）：
- MCP 服务（Streamable HTTP）：python mcp_server/start_http_server.py -> http://127.0.0.1:8766/mcp
- stdio MCP：python mcp_server/start_server.py
- 本地铁路调度台（中/英双语，内置前端无需 Node.js）：python mcp_server/start_api.py -> http://127.0.0.1:8765/

源码开发可选（安装前端依赖后另开终端）：npm --prefix ui/rail-map run dev -> http://127.0.0.1:5173/?view=network

最新版本与更新日志请参考 GitHub Releases：https://github.com/BlackIce417/TPF2Mcp/releases
GitHub 仓库与完整文档：https://github.com/BlackIce417/TPF2Mcp

---

TPF2 MCP — Connects Transport Fever 2 to external AI / MCP clients with a local browser-based railway dispatch workbench (Windows x64, Python 3.11+, read-only by default).

Key Features (59 MCP Tools + Bilingual ZH/EN Vue 3 Dispatch Workbench):
1. Native Passenger Ticketing & Dynamic Overflow Diversion (New in v0.6.0):
   - Native B+ per-train, directed-segment seat ledger tracking live waiting queues, onboard load factors, next-train net seats, and ETAs across every passenger rail line;
   - Bidirectional dual-track station spine view (supporting one-way skip stops and loops) with waiting-sorted table, congested-only filter, and cross-line corridor comparisons;
   - Enabling Auto Diversion redirects overflow riders from full trains onto parallel passenger rail lines with verified spare seats—preventing overselling and never pushing rail riders onto cars or walking.
2. Full-Network 3D Rail Topology & Station Throats:
   - Renders raw 3D track coordinates with grade-separated bridge occlusion, platform tracks, switch throats, and auto-detected block posts (custom names persist across track edits).
3. Layered Periodic Timetables & Real-Time Station Dispatching:
   - Physical shared-corridor diagrams and single-line closed-loop timetables with speed-class layering, multi-plan locking, timed station holds, releases, and automatic freight yielding.
4. 5 Hz Native Telemetry & Fleet Consist Management:
   - Lock-free double-buffered shared memory for train kinematics, loads, and routes, plus full fleet operations (buy, clone, add/remove cars, edit consist, replace, assign, depot, sell).

Quick Start (from this Mod root, after pip install -r mcp_server/requirements.txt):
- MCP (Streamable HTTP): python mcp_server/start_http_server.py -> http://127.0.0.1:8766/mcp
- stdio MCP: python mcp_server/start_server.py
- Local Dispatch UI (ZH/EN, pre-built frontend, no Node.js required): python mcp_server/start_api.py -> http://127.0.0.1:8765/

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
