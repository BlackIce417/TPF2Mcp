# 机车、车厢与车辆管理

Python MCP → Loader 共享内存命令号 → 模拟线程 Lua → `api.cmd.make` → `api.cmd.sendCommand`。
不使用 JSON 文件发送车辆管理命令，也不从 Python 直接修改游戏内存。

## 工具与游戏命令

| MCP 工具 | 游戏命令/用途 |
|---|---|
| `get_rail_vehicle_catalog` | 读取已加载的 modelRep / multipleUnitRep，分页选车 |
| `get_rail_depots` | 读取当前玩家的铁路车库 |
| `get_train_consist` | 读取每辆车、分组、方向、装载配置及编组签名 |
| `add_train_unit` / `remove_train_unit` | 构造保留其他单元的编组，`replaceVehicle` |
| `edit_train_consist` | 保留/删除/重排旧单元并购买新单元，`replaceVehicle` |
| `replace_train` | 全部换成商店新车，`replaceVehicle` |
| `buy_train` | `buyVehicle(player, depot, config)` |
| `clone_train` | 复制车型编组，在指定车库 `buyVehicle` |
| `assign_train_to_line` | `setLine(vehicle, line, stopIndex)` |
| `send_train_to_depot` | `sendToDepot(vehicle, sellOnArrival)`，最近可达车库 |
| `sell_train` | `sellVehicle(vehicle)`，出售整列 |
| `get_vehicle_management_operation` | 按原 command_id 查询异步结果 |

## 从商店选车并购买

1. 调用 `get_rail_vehicle_catalog`，可按 `query`、`kind`、`offset`、`limit` 筛选/分页。
   `kind` 为 `locomotive`、`wagon`、`multiple_unit`。
   使用返回的 **resource_key** 选车，不能拿列车实体 ID 或显示名代替车型。
   目录包含当前已加载的 Mod 车型，不是写死的原版文件列表。
2. 调用 `get_rail_depots`，明确选择铁路车库；车库列表不证明它与目标线路连通。
3. 调用 `buy_train`：`units` 按车头至车尾排列，每项为
   `{"resource_key": "目录中选中的键", "reversed": false}`。
   至少保留一个动力单元，最多 512 辆物理车辆。
4. 默认 `dry_run=true`，仅构造并检查配置和命令，**不购买、不扣款**。
5. 预览无误，使用相同参数并设置 `dry_run=false`，
   `confirmation="BUY_TRAIN:<command_id>"`，才发送购买。
6. 持续调用 `get_vehicle_management_operation(command_id)`，取得引擎回调的
   `result_vehicle_id` 及 `observed_after.display_name`。成功回调却没有新实体 ID 时返回
   `ENGINE_CONFIRMED_ENTITY_UNKNOWN`，不会猜测新车 ID，也不能重新购买。
7. 新车在车库中，**不会自动加入线路**。确认新车后调用 `assign_train_to_line`，
   传显示名称、新实体 ID、line_id 和从 0 起始的 stop_index。

目录的 `raw_price=-1` 表示自动计算价格。真正成交价格、余额扣款、车型/车库适配和路径可达性
由游戏引擎处理。预览没有声称这些检查已经成功，也不会单独修改玩家余额。

## 编辑与更新的区别

先调用 `get_train_consist`，保存 `signature` 和 `vehicle_groups`。
所有编组编辑都要求列车停止，并传回 `expected_consist_signature`；签名变化则重新读取。

- `add_train_unit`：传 `resource_key` 和 `group_index`。在该组合前插入；等于组合数量时追加。
- `remove_train_unit`：传欲删除的 `group_index`。
- `edit_train_consist`：传完整有序 `units`。保留旧单元填 `existing_group_index`，
  新购单元填 `resource_key`；两者只能选一个。旧单元不可重复引用。
  保留的单元会保留购入时间、维护状态、颜色、标志和装载选择，不把全列当新车购买。
- `replace_train`：传完整新 `units`，每项必须选商店资源，不接受旧组合引用。
  此步骤本身完成更新，**不要随后再调用 buy_train**。
- `clone_train`：复制源列车的车型、方向、编组和装载选择，在指定车库买新车；
  不复制旧车车龄与维护损耗，不自动上线。已退市车型不会绕过年代检查强购。

`part_index`、`group_index` 和 `existing_group_index` 都从 0 起始。
普通机车/车厢通常各为一个组合；固定动车组有多辆物理车辆，但作为一个组合选择、移动和删除，
不能将 `multiple_unit_only` 零件拆开单独购买。

## 结果、权限和日志

- 新命令号：读取 `0x005`；增车 `0x108`、减车 `0x109`、编辑 `0x10a`、更新 `0x10b`、
  购买 `0x10c`、克隆 `0x10d`、回库 `0x10e`、出售 `0x10f`、分配线路 `0x110`。
  Python、Loader 和 Lua 必须同时更新；更新 Loader 需要退出整个游戏。
- 所有写工具都要求 `command_id`、`reason`，执行确认串统一为 `工具名大写:command_id`。
  仍受 `allow_write_operations` 和各操作大写名称白名单控制。发布包默认禁止写操作。
- `SUBMITTED` 仅表示已提交；`ENGINE_CONFIRMED` 表示成功回调；
  `POSTCONDITION_VERIFIED` 表示还回读确认了编组、线路或出售结果。
  回送命令的成功回调不表示列车已到库。
- `OUTCOME_UNKNOWN` 不能当成失败后换 ID 重买。同 session/command_id 的重试只返回历史结果，
  不再次下发；换参返回 `COMMAND_ID_CONFLICT`。存档 session 变化后旧命令不适用于新档。
- 实际提交的命令进入 Mod 根目录 `logs/dispatch/<服务启动时间>.jsonl`，
  幂等记录位于 `var/vehicle-management-commands/`；预览和只读查询不写调度日志。

## 验证边界

已覆盖 Python MCP/服务、Lua 5.2 编组行为与原生命令通道测试，并编译 Loader。
离线 Lua 测试使用原生对象替身，不能证明特定游戏版本的 userdata/vector 赋值兼容性。
实车购买、替换、扣款和路径行为需要在测试存档核验；原生配置赋值或读回不匹配时拒绝发送命令。

参考：[官方车辆管理手册](https://wiki.transportfever2.com/gamemanual/linesvehicles.html)。
TF2 API 索引中的命令和类型与本机 `.mdl`、`res/config/multiple_unit/*.lua` 定义一起核对；
未引用 TF3 API 作为 TF2 能力依据。
