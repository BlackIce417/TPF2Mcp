# 周期班次与车辆周转（离线版）

代码位于 `mcp_server/src/tpf2_mcp/algorithms/generate_timetable/`。
此模块整理已有运行时间方案，不重新优化运行时间，不连接游戏，不注册控制工具。

## 数据分层

- `rotations`：完整线路交路。唯一保存各停站的相对到发时刻，包含区间外运行和周转等待。
- `duties`：一个周期内开始的完整交路任务，引用交路模板和发车时刻。
- `trips`：单方向区间班次，引用任务和交路停站下标，避免复制后产生不同的时刻。
- `assignments`：交路任务的车辆担当。包含下一任务及其周期偏移，独立于班次定义。

目前编译器使用等间隔、固定车辆轮流担当的方案。要求每辆车完整周转时间整除计划周期。
这不是运行图的理论限制；未来可增加换车担当和更长车底周转周期。
当前输入要求每个完整交路恰好通过示范区间往返一次，不支持任意分叉、多次重复穿越的交路。

## 时间与实例

全部计划时间使用游戏仿真秒。`epoch_game_time_s=null` 表示尚未绑定实际游戏时钟，不能直接执行。
周期号只用于展开模板，实际累计时刻继续增长。进入下一周期不能重置车辆任务。

`expand_window(plan, start_s, end_s)` 返回与半开窗口 `[start_s, end_s)` 相交的完整任务和班次，包含从上一周期延续的班次。
实例编号形如 `plan_id/模板编号@周期号`。周期号属于交路任务，班次实际发车所属周期使用 `departure_period`。
例如上一周期出发的长交路，其返程班次可能在本周期才从孝感东发车。

交路占用时间从始发到下一次始发条件具备为止，包含末站停站。
首停站的负到达时刻描述周期前的停站，绘图只从其发车开始；同一次停站由上一任务的末停站绘制。
原始 `sequence_index` 用来区分同一线路中去程、返程重复停靠同一站。
站台和原始装载策略从存档原样保留，计划停站时间单独用到发时刻表达，不自动修改游戏策略。

## 生成与验证

从项目根目录运行，输入为之前保存的时间方案和同一存档会话快照：

```powershell
.\.venv\python.exe -B tools/build/build-periodic-timetable.py `
  --proposal diagnostics/hankou-xiaogan-periodic-plan/plan.json `
  --snapshot diagnostics/hankou-xiaogan-running-time/state.json `
  --output diagnostics/hankou-xiaogan-timetable
```

输出 `timetable.json` 为唯一计划源。`trip-table.json`、`vehicle-circulation.json`、
`two-period-instances.json`、`tables.md` 和图片均从保存并重新读取的计划生成。
来源存档只用于本机演示，不提交、不打包。

校验涵盖停站时间顺序、完整交路闭合、区间班次覆盖、每任务唯一车辆担当、同车任务不重叠、
接续站点一致及跨周期引用。测试入口：

```powershell
.\.venv\python.exe -B -m unittest discover -s tests -p test_periodic_timetable.py
```

`validation.status=PASS` 仅表示计划结构与车底接续通过。
实际车辆切入计划、晚点处理、站台占用和信号闭塞等运行约束尚未完成，未接入自动扣停或放行。
