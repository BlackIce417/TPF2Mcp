# 周期运行图与单站调度

开发和完整 Mod 都从各自根目录运行 MCP。生产入口在 `mcp/server.py`，工具契约在 `mcp/timetable_mcp.py`。规划器使用 Python 标准库，直接读取 Loader 世界目录和列车快照。旧 train-diagram 原型只用于对照。

## 建图与判读

1. 先读 get_full_network_topology、get_train_control_snapshot 和 get_train_routes。用当前线路 ID 调用 build_periodic_timetable，必填 line_ids。默认周期 3600 仿真秒，epoch_game_time_s 默认为建图快照的仿真时间。时刻是相对 epoch 的秒数，允许负值或超过一个周期。查询第 k 周期时加 k × period_s。
2. 通过 get_timetable_plan 查看事件、弧、校验和推算数量。按 node_id 调用 get_station_dispatch_plan 查看本站到发。跨周期按 RUN 或 EXTERNAL_RUN 的 target 和 target_period_offset 追踪下一站。站内弧连接同一条记录的到达和出发。每条线路的周转时间总和等于 fleet × period_s。
3. 先调用 start_station_dispatchers 并提供 command_id 和 reason。默认 dry_run=true 会启动纯观察线程，计算决策并积累样本，不向游戏发控制命令。可用 node_ids 只选部分站。用 get_dispatcher_status 查看认领、邻站预告、余量和本实例控制。stop_station_dispatchers 默认可结束观察，对实控仅预览。
4. 用 get_timetable_calibration 查看近 101 次有效采样的中位数和绝对中位差。calibrate_timetable_timings 接受 apply_measured=true 或 changes 数组。默认只预演。强制参数优先于实测。刷新保留既有认领，改变班次数或配车时需停机重排。无解时旧图继续有效。
5. 三个受控接口实际执行都需 dry_run=false、唯一 command_id、reason 和精确的 工具名大写:command_id 确认串。实控和持久矫正需当前 Mod 写权限。停机清理会尝试撤销本实例控制，失去权限或换档时报告失败，依赖游戏看门狗到期。写入前先停观察再启动实控。进程内去重，重启后重新查询状态。

## 参数

- classes、speeds、intervals、phases 以字符串线路 ID 为键，分别提供 freight/passenger/emu、最高速度 km/h、节拍秒数和相位秒数。动车类别需显式提供。无速度信息时车辆默认 160，线路默认 200，可通过 track_kmh 指定。自动模式优先预留约 10% 周转时间，扣除显式待避时间后，剩余周转时间按整秒均分给折返站，余数依站序分配，记录在 turnaround_slack_s。无折返站的环线由首站衔接。区间 buffer_s 仅按纯运行时间乘 buffer_ratio 向上取整。折返或环线衔接占台时间含进出咽喉和清空时间，达到发车间隔的 90% 时按班次轮换允许站台，并检查跨周期占用。固定节拍须整除周期，实控要求车底数量一致。
- corridor 是核心节点 ID 列表。外部运行仍按全交路计算。section_paths 按线路 ID、起始 stop_index 两层字符串键提供完整有向拓扑边 ID 列表。CONFIGURED、OBSERVED 和 INFERRED 分别表示指定、完整观测窗口和沿有向最短距离推算。推算可能错走支线。使用前核实实际走向。
- independent_tracks 按本站节点 ID、前站>后站两个字符串键给出已证实同向可独立通行的轨道 ID 数组。缺少证据不开越行。MAIN 是通过股道的抽象占位。游戏自动选台，状态中的 planned_platforms 仅表示计划，available 是按当前观测估算的余量。
- use_section_times=true 读取同档车辆 raw_sectionTimes 的正值中位数。含通过站的停站对只记录参考值，避免每段重复计时。区间用 run_source 记录来源。默认 buffer_ratio 为 0.05，dwell_buffer_s 为 7。安全、清空、咽喉互斥间隔可分别设置 safety_s、clear_s、throat_s。
- changes 每项填 location、direction、stop_or_pass、vehicle_class、metric、seconds。站用字符串节点 ID，metric 取 entry、exit 或 release，模式取 STOP 或 PASS。区间用 起点ID>终点ID，metric 取 run，模式取 STOP-STOP 等两端组合。方向照抄工作表的 1 或 2。运行时分向上取整。通过站缺少站台停稳时刻，只统计整段 through，不能可靠拆分进出。
- smooth 默认关闭。仅在已观测到本站占用且存在同咽喉待避对象时请求短时限速。现有速度命令只接受前车过近或等待信号，单纯早到由站内扣停处理。不发布无证据的限速。所有扣停只针对具体车辆，60 秒看门狗按墙钟每 20 秒续期。

## 范围与限制

按等级、速度铺图，先搜索相位，再尝试延长待避或更换允许股道。固定顺序后用线路相位差分约束紧致化，独立验证两个周期。搜索有界，失败只表明当前候选无解。模型检查同向区间进出、站台、咽喉和车底闭合，未获得完整联锁和进路许可。站界观测受遥测覆盖限制，未证明全车出清。调度工作线程共享一份快照，按站保存状态，IPC 阻塞会影响实际采样频率。

状态按 session_id 和 topology_id 的组合哈希写入 var/timetables/ 下的 active.json、checkpoint.json。检查点用于诊断，重启后重新滚动认领，避免从旧记录夺取人工控制。命令日志沿用 logs/dispatch/。测试位于 tests/test_cr_*.py，该目录沿用仓库忽略规则。
