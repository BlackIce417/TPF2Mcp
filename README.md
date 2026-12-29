# TPF2 MCP

简体中文 | [English](README.en.md)

面向 [Transport Fever 2](https://www.transportfever2.com/) 的本地 MCP（Model Context Protocol）服务端与铁路调度可视化工作台。

项目由四部分构成：游戏内 Lua Mod、原生共享内存与遥测控制组件（`tpf2_loader.dll` / `tpf2_control.dll`）、Python MCP Server（Streamable HTTP / stdio），以及 Vue 3 + FastAPI 本地调度台。支持向 AI 客户端提供有向铁路拓扑、5 Hz 原生列车遥测、客票余座监控与动态分流、分层周期运行图规划、单站实时调度控制及机车车辆编组管理。完整更新记录见 [CHANGELOG.md](CHANGELOG.md)。

---

## 界面与功能展示

### 全网铁路拓扑

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-network-overview.jpg" alt="全网铁路拓扑" width="100%" />
</p>

基于游戏引擎原始三维轨道坐标绘制全网铁路拓扑，支持高对比度线路着色、车站/线路/线路所检索联动高亮及多级无损缩放。

### 立交桥梁层级与站场咽喉

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-bridge-and-blockpost.png" alt="立交桥梁层级与站场咽喉" width="100%" />
</p>

依据轨道三维高程识别上下跨立交桥梁并保留遮挡层级；局部放大后可查看站台股道、道岔咽喉及自动识别的线路所。线路所支持自定义命名持久化，并在轨道改造后基于 80 m 空间匹配自动继承别名。

### 物理共线区间运行图

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-corridor-timetable.jpg" alt="物理共线区间运行图" width="100%" />
</p>

基于列车实际走行有向轨道边划分共线区间，严格区分独立平行径路与真实共线段，保留全部有向边与物理轨道资源。纵轴为实际累计轨距里程，横轴将多套排图计划投影至统一游戏仿真时间轴，支持 30 / 60 / 120 分钟展示窗口、上下行实虚线区分及跨周期连续裁剪。

### 单线完整交路图与时刻表

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-line-timetable-1.jpg" alt="单线完整交路图" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-line-timetable-2.jpg" alt="停站时刻模板" width="100%" />
</p>

完整还原闭环往返交路（`A → … → B → … → A`），保留折返停站、越站通过及同线不同班次的实际径路与待避差异，并支持在页面内直接触发「重新排图」。

### 客票系统与动态余座分流

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-ticketing-spine.jpg" alt="客票系统双向线路余座视图" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-ticketing-table.jpg" alt="客票系统按候车人数排序视图" width="100%" />
</p>

基于原生 B+ 按车次与有向站间区段余座账本，实时监控全网客运铁路的候车人数、在线客座率、下班车净余座与预计到达时间。单线默认以双轨中轴线按停站顺序对照展示上下行各站余票与进站倒计时（兼容单向越行不停靠站点与环线），并支持一键切换「按候车人数排序」、「仅看拥堵」及「同区间其他线路」候车/余票对比；开启「自动分流」后，当原选线路满员且同走廊平行客运铁路存在真实净余座时，自动在引擎寻路阶段引导新增旅客改乘有座平行线路，同时严格拦截转向公路/步行与超额分流。

### 游戏内枢纽实景

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/game-dispatch-scene.jpg" alt="游戏内枢纽调度实景" width="100%" />
</p>

---

## 技术架构与能力

- **5 Hz 原生遥测与双缓冲共享内存**：高频列车位置、速度、限速、载客/载货量及前方路径窗口由 `tpf2_control.dll` 在游戏引擎更新回调中直接采集，经 `tpf2_loader.dll` 双缓冲共享内存导出。在 126 列列车、2200+ 节车厢的测试存档中，原生采集单帧耗时约 13.5 ms，Lua 主循环每步约 1 ms，信号机状态采用紧凑编码每 5 步发布一次（约 60 KB）。
- **版本化静态拓扑缓存**：Python 端先校验共享内存通道版本号（`publish_count` / `generation`）与会话标识，静态路网未变化时直接复用缓存（< 1 ms，零 JSON 解析）；换档或轨道变更时立即失效并重建。
- **原生客票与动态余座分流（B+ 区段账本）**：在 `Engine::Step` 帧尾同步屏障统一采集列车容量/在车人数/车门状态与 `O(1)` 站台候车计数，按「具体列车 × 运行班次 × 有向站间区段」核算净余座并追踪 `Pending → Waiting → Leaving → Released` 全生命周期预约。开启自动分流后，在原生 `PathFactory` 三路代价合并窗口内保留原路径，通过隔离二次寻路仅将满员线路的新增旅客引导至有真实余座的同走廊平行铁路线，同时严格约束绕行代价且绝不改变旅客的铁路出行方式。
- **分层周期排图与单站实时调度**：
  - 排图严格遵循客车优先于货车、客车按最高运行速度分级（`350 > 310 > 250 > 200 > 160 > 140 > 120 > 货车`），支持通过 `locked_plan_names` 进行多计划锁定叠加。
  - 单站调度器按运行图执行站内扣停、看门狗续期、放行与货车待避，自动识别并保护玩家手动设置的扣停状态。
- **机车车辆与编组管理**：支持查询当前存档车辆目录、车库与列车编组，可执行购车、克隆、加减车厢、编组调整、整列替换、派线、回库及售车操作。
- **权限隔离与审计**：发布包默认关闭写权限。所有写入类工具默认 `dry_run=true` 仅做前置校验；实际执行须显式关闭 `dry_run`、提供 `confirmation` 与 `reason`，并通过 Mod 写权限白名单。实际下发的调度命令按会话记录至 `logs/dispatch/`（UTF-8 JSONL，敏感字段自动脱敏）。

---

## MCP 工具清单（59 项）

服务端支持 **Streamable HTTP**（`http://127.0.0.1:8766/mcp`，支持多客户端共享状态）与 **stdio** 两种接入协议。

<details>
<summary>展开查看全部 59 项 MCP 工具</summary>

### 路网拓扑、世界目录与线路走向（13）

| 工具 | 说明 |
| --- | --- |
| `get_bridge_status` | 检查 Loader、Controller 共享内存通道及会话连接状态 |
| `get_world_catalog_status` | 查询世界快照时间、采集器状态及实体统计 |
| `get_full_network_topology` | 获取车站（含咽喉区）、道岔、信号机及带长度的有向拓扑图 |
| `get_rail_network` | 按 `summary` / `nodes` / `edges` / `stations` / `lines` / `depots` 分页读取铁路网 |
| `get_train_routes` | 导出线路停站顺序、主备站台、装载策略及列车路径窗口的拓扑映射 |
| `get_towns` / `get_town` | 城市列表与单个城市详情 |
| `get_industries` / `get_industry` | 产业列表与单个产业详情 |
| `get_stations` / `get_station` | 站组列表与单个站组详情 |
| `get_lines` / `get_line` | 线路列表与单条线路详情 |

### 客货需求与候车监控（3）

| 工具 | 说明 |
| --- | --- |
| `get_cargo_types` | 查询当前存档货物类型 ID、资源键与显示名称 |
| `get_line_demand` | 查询线路候车量、在车量、等待时间及起讫停站分布 |
| `get_station_waiting_state` | 查询车站各线路候车人数、待运货物及分类统计 |

### 客票与动态余座分流（3）

| 工具 | 说明 |
| --- | --- |
| `get_passenger_ticketing_status` | 查询客票系统实时状态、各站候车人数、下班车净余座、ETA 及预约账本统计 |
| `get_passenger_ticketing_corridors` | 查询平行走廊的候车积压、本线余座及可分流平行铁路线对比 |
| `configure_passenger_ticketing` | 切换客票分流模式（`off` / `shadow` / `active`）、调整绕行阈值或线路/OD 白名单 |

### 周期运行图与单站调度（9）

| 工具 | 说明 |
| --- | --- |
| `build_periodic_timetable` | 基于物理轨道资源生成无冲突周期运行图，支持 `locked_plan_names` 多层排图 |
| `get_timetable_plan` | 读取当前会话已生成的周期运行图计划 |
| `get_station_dispatch_plan` | 查询指定车站节点在运行图中的到发、待避与站台安排 |
| `get_timetable_calibration` | 查询实测区间运行时间与计划值的偏差标定结果 |
| `calibrate_timetable_timings` | 将实测标定时间热应用至当前运行图 |
| `start_station_dispatchers` | 启动单站实时调度器执行扣停、放行、平滑调速与货车待避 |
| `stop_station_dispatchers` | 停止指定或全部实时调度器并安全释放其持有的扣停 |
| `get_dispatcher_status` | 查询各调度计划运行状态与当前持有扣停 |
| `get_dispatch_rules` | 读取随 Mod 发布的 `skills/tpf2-dispatch/` 调度规范 |

### 列车遥测、停站策略与实时控制（18）

| 工具 | 说明 |
| --- | --- |
| `get_train_control_snapshot` | 获取全部或指定列车的实时位置、速度、限速、载客/载货量及路径摘要 |
| `set_train_speed_limit` | 对列车前方路径窗口设置临时限速（0–500 km/h，0 为停车） |
| `cancel_train_speed_limit` | 撤销指定 `command_id` 创建的临时限速规则 |
| `get_active_train_controls` | 查询当前进程内未过期的活跃控制规则 |
| `hold_train_at_station` / `release_train_from_hold` | 对站内等待列车定时扣停（10–600 s 自动解除）或提前放行 |
| `stop_train` / `resume_train` | 官方停车标志控制（5–120 s 自动解除）与恢复运行 |
| `reverse_train` / `get_train_direction` | 官方列车倒车操作与方向状态查询 |
| `set_line_stop_policy` | 修改线路指定停站的装载模式及最小/最大等待时间 |
| `add_line_stop_platform` / `remove_line_stop_platform` | 增删某次停站允许使用的站台 |
| `move_train_distance` / `move_train_route` | 沿当前路径或指定原生路径强制移动列车（实验性） |
| `release_train_movement` / `get_train_movement` / `get_train_movement_context` | 释放强制移动、查询执行状态与路径上下文 |

### 机车车辆与编组管理（13）

| 工具 | 说明 |
| --- | --- |
| `get_rail_vehicle_catalog` | 查询当前存档可用机车、动车组与车厢目录（长度、速度、容量、价格） |
| `get_rail_depots` | 查询铁路车库列表与位置 |
| `get_train_consist` | 查询指定列车当前编组、总长、最高速度与运力 |
| `get_vehicle_management_operation` | 查询车辆管理命令的执行状态与回读校验结果 |
| `buy_train` / `clone_train` | 在指定车库购买新编组列车或克隆现有列车 |
| `assign_train_to_line` | 将列车分配至指定线路与起始停站 |
| `add_train_unit` / `remove_train_unit` | 对现有列车追加或移除车厢/动力单元 |
| `edit_train_consist` / `replace_train` | 按新方案重编或整列替换车辆 |
| `send_train_to_depot` / `sell_train` | 调度列车回库或在库内出售 |

</details>

---

## 部署与启动

以下操作均在 **Mod 安装根目录**（如 `...\Transport Fever 2\mods\tpf2_mcp_1\`）执行。当前仅支持 Windows x64，原生 DLL 须与游戏版本匹配。

### 1. 安装 Mod 与 Python 依赖

1. **获取 Mod**（任选其一）：
   - **Steam 创意工坊**：本 Mod 已同步发布至 Transport Fever 2 创意工坊，可直接搜索 `tpf2mcp` 订阅；
   - **GitHub Release**：下载发布包 `tpf2mcp_1-release.zip` 解压至游戏 `mods/` 目录。
2. 在游戏内启用 `tpf2mcp` Mod 并载入存档。
3. 准备 Python 3.11+ 环境并安装依赖：

   ```powershell
   pip install -r mcp_server/requirements.txt
   ```

### 2. 启动 MCP 服务

```powershell
powershell -ExecutionPolicy Bypass -File .\start-mcp.ps1
# 或直接执行：python mcp_server/start_http_server.py
```

- **Streamable HTTP 端点**：`http://127.0.0.1:8766/mcp`（健康检查：`http://127.0.0.1:8766/health`）
- 可通过 `--port` 或 `TPF2_MCP_HTTP_PORT` 指定监听端口，通过 `TPF2_MCP_HTTP_TOKEN` 启用 Bearer Token 认证；stdio 入口为 `mcp_server/start_server.py`。

### 3. 启动本地铁路调度台

```powershell
python ui/backend/start_api.py --host 127.0.0.1 --port 8765
```

浏览器访问 `http://127.0.0.1:8765/` 即可使用拓扑总览与运行图界面。生产构建的前端静态产物已随 Mod 一并打包，运行时无需安装 Node.js。

> 前端开发调试可在仓库根目录运行 `npm --prefix ui/frontend install && npm --prefix ui/frontend run dev`，访问 `http://127.0.0.1:5173/`。

---

## 目录结构

```text
TPF2Mcp/
├── tpf2_mod/              # 游戏内 Lua Mod（状态采集、命令执行、Loader 加载）
├── native/tpf2_native/    # C++ 原生工程（tpf2_loader 与 tpf2_controller）
├── mcp_server/            # Python MCP 服务、拓扑/排图/共线算法与调度引擎
├── ui/
│   ├── backend/           # FastAPI Web API 与静态资源托管
│   └── frontend/          # Vue 3 + Vite 铁路调度台前端源码
├── skills/tpf2-dispatch/  # 随 Mod 发布的 AI 调度规范与规则
├── tools/                 # 构建打包、安装部署、可视化导出与诊断脚本
├── tests/                 # 自动化回归测试套件（700+ 用例）
└── docs/                  # 架构设计、部署路径与原生遥测说明（见 docs/README.md）
```

---

## 构建发布包

1. 使用 Visual Studio（Release / x64）编译 `native/tpf2_native/tpf2_native.slnx`。
2. 在源码根目录执行打包脚本：

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\tools\build\build-workshop-package.ps1
   ```

脚本会自动编译 Vue 前端并生成 `tpf2mcp_1/` 目录及 `tpf2mcp_1-release.zip`（排除虚拟环境、`node_modules`、运行日志与本机配置，默认关闭写权限）。

---

## 已知限制

- 百车级大型存档首次加载运行图时，全路网拓扑冷构建需约 20–25 秒；构建完成后进入版本缓存，后续读取耗时约 50 ms。
- 切换存档或修改轨道后，旧运行图会因会话与拓扑哈希校验自动失效，需在页面点击「重新排图」或通过 MCP 重新规划。
- 项目仍在持续迭代中，部分内部接口与文档可能随版本调整。
