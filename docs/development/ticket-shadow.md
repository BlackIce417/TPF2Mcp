# 客运余座影子评估

本地诊断程序不注册 MCP 工具，不发送游戏命令。所有路径均从源码仓库根目录执行。
程序只向标准输出写 JSON。请将本机归档、报告放在 diagnostics 下，不提交存档数据。

```powershell
.\.venv\python.exe -B -X utf8 tools/diagnostics/ticket-shadow.py --snapshot diagnostics/input.json
.\.venv\python.exe -B -X utf8 tools/diagnostics/ticket-shadow.py --archive diagnostics/audit.json --state diagnostics/state.json
.\.venv\python.exe -B -X utf8 tools/diagnostics/ticket-shadow.py --live --frames 5
.\.venv\python.exe -B -X utf8 tools/diagnostics/ticket-shadow.py --live --demand diagnostics/demand.json
```

## 独立输入

```json
{
  "save_id": "example", "session_id": "a", "game_seconds": 5, "safety": 0,
  "lines": [
    {"line_id": 1, "revision": "1", "carrier": "RAIL", "passenger": true, "groups": [10,20,30]},
    {"line_id": 2, "revision": "2", "carrier": "RAIL", "passenger": true, "groups": [10,30]}
  ],
  "trains": [
    {"vehicle_id": 11, "line_id": 1, "capacity": 100, "load": 100, "stop": 0, "state": "APPROACHING", "run_seq": 3},
    {"vehicle_id": 12, "line_id": 2, "capacity": 100, "load": 98, "stop": 0, "state": "BOARDING", "run_seq": 1}
  ],
  "waiting": [],
  "demand": [{"line_id": 1, "origin": 10, "destination": 30, "count": 50,
              "costs": {"1": 100, "2": 105}, "other_cost": 120}]
}
```

此例分流 2 人，其余 48 人在原线等待。waiting 是完整的非零候车队列清单，
每项为 [线路编号, 0 基停站序号, 候车人数]。空数组明确表示无既有候车，
省略则表示未知，所有净配额均为 null。count 只表示新增需求。成本必须同单位且来自同一请求，
未提供其他模式成本时标记 MODE_COMPETITION_UNVERIFIED，不允许分流。
Python evaluate 允许配置 k、delta_max 和 eps，默认相对上限 1.10，绝对上限默认不限，eps 为 0.001。
路径在各自线路上按停站序展开，目标使用站组 ID。循环线须声明 circular 为 true，可用 turns 指定折返序号。
同一线路有多个可能上车序号时不猜测。

BOARDING 表示本站可上车，APPROACHING 与 EN_ROUTE 的 stop 指目标站，CLOSED 与 DEPARTED 指最后服务站，
这两种状态不会再接受本站旅客。DEPOT、STOPPED、OUT_OF_SERVICE 不参与排队。
同站序按状态和可选的 remaining_m 比较，仍有歧义则不选。仅预测一个循环，未预测越行或临时改线。
同一预测车次的 run_seq 必须稳定，下一次循环必须更换。按实际可服务顺序给每支队列分配一次，
未知下车站的队列占用到预测窗口末尾。U 固定为 0，提前释放只适用于已知 OD 的影子预约。

ShadowLedger.refresh 在单写锁下切换快照。调用 reserve 处理单次全路径幂等准入，
重复同一有效请求成功但不新增记录，参数冲突或终态键拒绝。events 使用预约 ID 到新状态的映射。
WAITING 要求同帧 waiting 包含该批人数，BOARDED 只能和已反映上车的实际载客人数一起提交。
超时按仿真秒释放占用，保留终态键防重放。会话或线路版本改变时清理相关记录。
evaluate 在独立副本上按样本顺序模拟，调用结束后不保留模拟扣减。批次分配先消耗原线余座，
再按合格代价升序分流，剩余需求留在原线。

## 两种只读数据来源

- --archive 使用已保存的 get_train_control_snapshot 客运列车汇总及 by_od 候车观测。
  校验线路编号、停站顺序、站组编号与名称。该格式没有动态停站下标、成本和同代候车表，
  仅报告路径、各车空座观测和数据缺口。observed_waiting 是存量，不作为新增需求再次扣票。
- --live 只读 Loader 已发布的目录、车辆位置和列车二进制通道。读取前后必须有稳定的版本。
  静态目录和位置通道会话必须相同。二进制只解析 TrainWrapper 数组。
  新 positions 带 frame_binding_version=2 和 sample_sequence，必须匹配帧头与各车的序号和游戏时间。
  旧版缺帧号时回退到毫秒校验，health.binding 为 LEGACY_TIME。heartbeat 独立报告，
  旧 GUI 写入的不同 LOADING 会话不会否定其余通道。一致性并不证明游戏未暂停或数据未过期。
- --frames 5 读取五个不同发布帧，暂停超过 8 秒没有新帧则报告超时。
  summary 输出同帧强校验数、心跳健康数、候车表覆盖数、门态未知数、下一班覆盖率和平均刷新耗时。
  run_seq 在同一会话、线路版本和车辆的连续停站序列中保持稳定，末站下标回到 0 才正常加一。
  非连续跳站另起观察轮次并累计 run_discontinuities，不追认错过的真实圈数。
  重启诊断程序后编号重新开始。
- state 2 且门开、关门计时非负为 BOARDING，门关为 CLOSED。门开只说明处在开门窗口。
  旧版缺少车门数据时，本站不判定为可上客，仍允许预测后续停站。同目标同状态移动列车优先比较
  可用米数，其次统一比较含当前边的剩余路径边数，仍无法消歧则不选。旧版从二进制已有字段取差。
  原生位置字段不增加车厢或旅客扫描。折返边界仍按相邻 A-B-A 识别，非对称折返需要额外证据。
- --demand 可提供 demand 新增 OD 数组。单帧附带 waiting 还须提供 session_id、sample_sequence、
  game_seconds。多帧使用 frames 数组，每项单独携带这三个标签及 waiting，按标签精确匹配；
  无匹配时绝不沿用上一帧。没有队列时只输出 seat_ceiling 和 segment_ceiling，净配额为 null。
  不自动发起 Lua 需求重采。队列和同一请求的出行成本均具备时才能模拟真实分流。
- 9 个计数和耗时必须结合 coverage 阅读。无模式成本或有效车次时，零错误只说明保守回退。
  刷新计时不包含冷启动、外部采集、静态索引和完整帧解析。

## Phase 1.9c 同代候车快照

工作区已实现 operational-telemetry-rail_waiting.json 的原生发布和只读接收。实机待验收。
见 [构建、熔断条件和验收记录](ticket-phase19c-checks.md)。Phase 1.9b 的强静态并发证明仍为 UNKNOWN。
本次采用用户确认的已知路径静态核查、运行期观测与熔断标准。CGame::Sync 只涵盖最后一个子步。
接收端把 schema_version=1 与 queues 配对，兼容 Phase 1.8 无版本字段、仅带 waiting 的格式。
混用、未知版本及缺少对应字段均拒收。--demand 的外部 waiting 回放格式不变。
以下示例仅说明格式，不代表游戏数据。

```json
{
  "session_id": "example",
  "schema_version": 1,
  "frame_binding_version": 2,
  "sample_sequence": 19,
  "game_time": 3100,
  "train_token": [501, 1, 9],
  "cargo_id": 0,
  "status": "COMPLETE",
  "truncated": false,
  "queues": [[11, 0, 7], [11, 1, 8], [11, 2, 0]]
}
```

- game_time 为仿真毫秒，严格等于位置帧 simulation_clock.game_time，乘 1000 后匹配二进制 sample_time_us。
  位置帧和队列要求整数版本 2、同一正整数 sample_sequence，session_id 与目录一致。
  72 B 帧头没有会话字段。采集器在同一 Engine 子步返回后发布二进制、位置及候车。
  train_token 为 Loader 确认该二进制发布时的 [process_id, generation, publish_count]，
  要由此次发布的回执提供，不可事后猜测或用其他通道的计数代替。Loader 已在写锁内提供该回执。
  读端对目录、二进制、位置、候车和性能通道版本前后夹读，遇连续变动最多重试到第 4 次。token 只证明发布关联，不证明游戏内存安全。
- 每行是 [线路, 0-based 访问序号, 旅客数]。必须完整覆盖受控线路每次停靠，零人显式写零。
  重复、越界、非整数、负数、截断、缺行、多行、未知状态均拒收整批，绝不沿用上一帧。
  失败看 health.queue_channel。无外部回放时 queue_status 为 UNVERIFIED，净余座为 null。
- stop_visits 按站序输出候选、下一班和出站段 net_free。只比较同一移动状态、目标站序、相同剩余边数、
  同边同方向的全体并列者。沿边进度为正向 p、逆向 1−p。仅有唯一最前者时选定。
  同时开门、关门计时不同不证明先发车。队列非空但无法归属时封锁该线的余座推断。
- 无自定义 demand 时提供相邻区段及有排队起点的可并行 OD 场景。results[].options[].quota
  是同一班次整段最小余座。候车总量没有目的地信息，不能据此报告真实 OD 客流或直接相加。
  没有成本时不模拟实际分流。外部带标签 waiting 仅作 EXTERNAL_REPLAY。
  queue_frames 兼容历史回放，实机验收必须另查 native_queue_frames 和 queue_source=NATIVE_BOUND。

### 离线三通道验收

先从项目根目录执行 `.\tests\build-native-telemetry.cmd`，然后在项目 Python 环境执行
`$env:PYTHONPATH="mcp_server/src"` 后执行 `.\.venv\python.exe -B -m unittest discover -s tests -p "test_ticket_waiting_integration.py"`。
测试使用 C++ 生成的二进制列车帧和位置 JSON，候车人数来自独立的合成哈希表。
Python 按示例组装候车消息，使用随机命名的 Windows 双缓冲映射运行真实读取逻辑。
不连接正式邮箱。测试只验证布局、绑定和净余座计算，不验证原生发布、实机耗时或屏障。

### 部署与验收

工作区从根目录运行即可，当前不需替换 DLL、Lua、Loader 或重启游戏。Python 变更为
mcp_server/src/tpf2_mcp/algorithms/passenger_ticketing.py、services/ticket_shadow.py（同包）
以及仓库工具 tools/diagnostics/ticket-shadow.py。工具不必复制到游戏目录。以后只有生产端通过屏障和
发布回执审查后，才在完全退出游戏后按同一构建更新相关组件。不要将本轮的本地重编译当作队列功能更新。

```powershell
.\.venv\python.exe -B -X utf8 tools/diagnostics/ticket-shadow.py --live --frames 5
```

|检查项|最终实机 live18-final.json|未来生产端验收|
|---|---|---|
|会话、强绑定、心跳|1、5/5、5/5|同左，五个不同序号|
|门态未知、九项安全计数|0/185、逐帧全零|全零|
|原生队列|0/5，QUEUE_UNAVAILABLE|5/5，逐帧 COMPLETE 且全覆盖|
|区段及 OD|净值 null|可归属时与手算一致，未知项保持 null|
|下一班|153/160|同一批回放对照，无依据不填充|
|刷新耗时|平均 0.556 ms，仅账本|另测原生、传输和端到端耗时|

live15-verified 的 4 处是孝感东至花湖机场线的孝感东站、毛陈、闵集、天河，序号 4–7。
列车99 与列车109 同时开门，剩余边数均 16。旧归档未保存关门计时。live18 与 live18-final
中两车位于不同边，关门值约 0.133 和 0.151 秒，在两批采样中保持不变。
同线另一班的目标由旧档序号 8 变化至最终序号 11，因此同一对车影响范围扩至序号 4–10。
在相同会话目录上使用有效容量占位，只对照班次排序，禁用或启用新增规则对三批各五帧的选择完全一致，
分别为 156、145、153 / 160。该回放不验证实际余座。详见本地 replay18.json 和 replay18-final.json。
