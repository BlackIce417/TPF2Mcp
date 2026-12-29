# Phase 1.9c 统一采集与只读实机验收

**工作区版本已构建，尚未安装。** 运行期线程归属及武汉存档的净余座待验证。构建 Controller 时指定 `/p:TicketShadow=true`，在验收版启动清单中排除了路径代价、站台指派、客货改道四个旧 Hook。常规构建保留这些旧入口，不能将两种构建混用。保留原有列车更新和限速代码。验收期间请勿下发控制或移车命令。

## 静态核对

目标 TransportFever2.exe 的 SHA-256 为 `782b904a8f7bbdac1f7a18528f1a5c778691e5aa3087c37c351bf6912585175c`。离线从 PE 文件按节换算地址，用 Capstone x64 逐条检查指令边界、RIP 内存操作数和相对控制转移。下列三个前缀均在 14 至 18 字节范围内结束，不含需要重定位的指令。

|函数|VA|逐条长度|总字节|
|---|---|---|---|
|Engine::Step|0x1423E1850|2+2+2+4+4|14|
|EntityAdded|0x140A80D60|2+1+1+1+2+2+2+5|16|
|EntityToBeRemoved|0x140A81110|3+1+1+2+2+2+4|15|

- 0x14015ABBB 调用，0x14015ABC0 返回。0x1423E185A、0x1423E1861 取系统数组首尾，0x1423E1954 调用虚表 +0x50，0x1423E1958 步进 8。正常返回在 0x1423E1987。
- 0x1430EC8C8 和 0x1430D4F10 的 RTTI 分别为 TransportVehicleSystem 与 SimEntityAtTerminalSystem。后者虚表 +0x18、+0x20 指向上述增删入口。
- 0x1441D1470 对应 ecs::component::Line 类型描述符。0x140A859C5 至 0x140A85A4B 显示普通和分块组件池的 LINE 步长均为 40 字节。0x140A85A52 至 0x140A85A59 使用停站序号乘 168 加向量首址，0x1409E92DF 至 0x1409E9329 用首尾差计算数量并按 168 字节索引。
- 这些静态事实只支持入口和布局兼容。运行期线程归属仍为 UNKNOWN。即使两个入口的跨线程计数均为零，也只能说明在该次观测期间两个入口没有观察到异线程写。先前已经进入写函数的回调、未观测的装载和复制路径，以及另一个世界的合法写入，都需要分别考虑。写入回调与读取重叠时只检查线程 ID 不能保证读取期间容器稳定。

## 工作区实现

- Loader 在控制块序列锁内切换活动缓冲并更新计数，在同一写锁内返回 `[pid,generation,publish_count]`。新增 tpf2_loader_native_train_publish，旧接口仍可用。列车帧、位置、候车是独立双缓冲。消费者通过发布回执、会话、序号和毫秒值核对同帧，拒绝混读。列车帧头 72 字节，TrainWrapper 220 字节。
- 三个入口经完整文件 SHA-256 和精确前缀核对。观察增删回调，最后安装子步屏障。若新增门禁不通过且原有更新 Hook 可用，沿用 after_vehicle_update。原有 PE 检查仍可能在不支持的游戏版本上拒绝启动。DetourManager 保持 64 字节。
- 仅接受已核对的模拟调用点。每次子步重新定位当前 ECS 系统。单次 collect 内从 TrainPassenger 取去重线路，按当帧 LINE 停站数量查 cargo_id 0。哈希每键期望 O(1)，最长 32 个节点。不新增车厢或旅客实体遍历。双世界对象和桶地址只在本次回调内有效。
- 跨线程写入或模拟线程变化后整个 Controller 生命周期停发候车。写入进行中、终端不唯一、无回执、维度或链异常均拒收整组。真实并发的安全性没有穷举证明。监测从首次确认模拟线程开始，两个世界的异线程增删会保守触发同一个熔断。不会修改队列或阻塞写者。实机若出现熔断请保留 performance 输出，不要主动清零。
- Python 在两次版本检查之间读数据。新版位置报文必须与二进制凭据一致，要求候车与性能通道同帧、行数完整且观测有效。性能缺失或错帧不当作零成本。监控仅在同一次运行内按目录版本缓存 state.json。
- 实现路径为 native/tpf2_native 下 shared/native_telemetry_bridge.h、tpf2_loader 的 ipc/shared_bus.h、ipc/shared_bus.cpp、ipc/native_telemetry_bridge.cpp、tpf2_loader.def，以及 tpf2_controller 的 telemetry/engine_barrier.h、telemetry/engine_barrier.cpp、telemetry/native_telemetry.cpp、control/tpf2.cpp、control/train_motion.cpp 和 VS 工程及筛选器。Python 部署项见下表。
- 测试涉及 tests 下 build-native-telemetry.cmd、native_telemetry_bridge_native.cpp、native_telemetry_native.cpp、train_receipt_native.cpp、terminal_counts_native.cpp、test_ticket_waiting_integration.py。编译和回归日志位于 diagnostics/ticket-shadow 下的 loader19c.log、release19c.log、native19c.log、unittest19c.log。

## 验证结果

两个 Release x64 项目均通过，0 警告、0 错误。5 组 Native 合成测试、767 项 Python 回归通过，0 跳过。正式游戏邮箱未参与测试。双世界按 1/2/4/1 子步验证 8 次采集，独立线程触发熔断后仍有列车和位置帧。C++ 采集器生成的 5 帧合成数据在 Python 私有映射中通过强绑定、心跳、原生候车和性能检查，指定停站净余座为 16、15、14、13、12。测试替代了游戏类型查询、实际通知派发和发布回调。Loader 原生双缓冲回执与扩容另测。

### 离线计时（毫秒）

diagnostics/ticket-shadow/bench19c.cpp 使用 /O2，20 次预热后各 2000 次，所有键均有命中。保留可读性检查和命中计数，候车内层不再逐个指针重复计时。rail_waiting_ms 含候车查表和编码，不含共享内存发布。合成组件类型已预置，结果不能代替实际游戏。

|线路 × 停站|P50|P95|P99|最大|≥ 0.2 的帧|
|---|---:|---:|---:|---:|---:|
|1 × 13|0.0026|0.0068|0.0073|0.0112|0|
|16 × 10|0.0133|0.0247|0.0310|1.5869|6|
|32 × 16|0.0415|0.0680|0.1515|2.0155|11|

## 待替换清单

完全退出游戏后再统一替换。项目路径和 Mod 路径分别相对各自根目录。机器可读绝对路径及原文件哈希在 diagnostics/ticket-shadow/deploy19c.json。已安装 main.lua 与源码哈希相同，无需替换。客票算法文件虽未在本次修改，但与已安装版本不同，建议与诊断脚本同步。重建 DLL 后请重新计算哈希。

|项目来源|Mod 目标|字节|SHA-256|
|---|---|---:|---|
|.tmp-build/native/bin/x64/Release/tpf2_loader.dll|native/tpf2_loader.dll|212480|297714E3112798A58E055F94C8F4C3C3F23ABD14C94B328858B1D6C88D408CB2|
|.tmp-build/native/bin/x64/Release/tpf2_controller.dll|native/tpf2_control.dll|673792|A37E43145E32DDA4FF65170C381079756CF26A69C2F42A3CB574E53526D58117|
|mcp_server/src/tpf2_mcp/services/ticket_shadow.py|mcp_server/src/tpf2_mcp/services/ticket_shadow.py|34343|7F1809BC5AB8A92A9579FED5CBC206AE5AE94D13C021D49329C29A81D121B68A|
|mcp_server/src/tpf2_mcp/algorithms/passenger_ticketing.py|mcp_server/src/tpf2_mcp/algorithms/passenger_ticketing.py|20679|99D6CAFED1B5AE22C8A87453DEA2A2D4A37CBEC95D33CC6E72709ED157F7C9B7|
|tools/diagnostics/ticket-shadow.py|tools/diagnostics/ticket-shadow.py|2388|5C1AA835E726750656AB978C4A3D000C31A89E08C816303BBDEA8E0D5C3D72A2|

## 后续实机验收

在集成版 Mod 根目录使用已配置的 Python。通过游戏 UI 手动切换为 1x 和 4x，在两个稳定速度下分别运行第二条命令。诊断自身不切换倍速、不下发命令。

```powershell
python -B tools/diagnostics/ticket-shadow.py --live --frames 5
python -B tools/diagnostics/ticket-shadow.py --live --seconds 60
```

五个不同序号应属于同一会话。heartbeat_ok_frames、strong_frames、queue_frames、native_queue_frames、performance_frames 均应为 5。doors_unverified、cross_thread_writes 为 0，rail_waiting_status 为 OK，rail_waiting_ms 为五帧中的最大值且严格小于 0.2。逐项对照 stop_visits 的 net_free、下一班归属和 OD 分流上限，缺失值不能补零。

持续观测要求性能报文与会话、序号相符，若携带 game_time 或 train_token 也逐项核对。期望 collector_barrier 为 engine_step_post、thread_observer_status 为 ACTIVE、status 和 rail_waiting_status 为 OK。terminal_write_observations 是实际进入增删回调的累积次数，需在窗口中有增长。未见写入、序号缺口、时钟回退、跨会话、缺失计数、速度变化或读错都会阻止 PASS。speedup_raw 由游戏提供，需与界面手动设定对照。序号缺口可能来自只保留最近帧的双缓冲，不能单凭缺口断言发布端漏采。观测未达标时 CLI 退出码为 2。
