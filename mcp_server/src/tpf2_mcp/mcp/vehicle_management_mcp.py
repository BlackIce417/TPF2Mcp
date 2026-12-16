"""Vehicle shop/consist tool contracts; execution lives in the service and Lua."""
from tpf2_mcp.services.stop_control import COMMON, TRAIN

ID = {'type': 'integer', 'minimum': 1, 'maximum': 0x3fffffff}
INDEX = {'type': 'integer', 'minimum': 0, 'maximum': 511}
KEY = {'type': 'string', 'minLength': 1, 'maxLength': 512,
       'description': 'get_rail_vehicle_catalog 返回的 resource_key；不是车型显示名或实体 ID。'}
UNIT = {'type': 'object', 'additionalProperties': False,
        'properties': {'resource_key': KEY, 'existing_group_index': INDEX, 'reversed': {'type': 'boolean'}},
        'oneOf': [{'required': ['resource_key']}, {'required': ['existing_group_index']}]}
UNITS = {'type': 'array', 'minItems': 1, 'maxItems': 512, 'items': UNIT,
         'description': '从车头到车尾排列。新购单元填resource_key；保留现有单元填existing_group_index。固定动车组为一个单元。'}
SIGNATURE = {'expected_consist_signature': {'type': 'string', 'minLength': 16, 'maxLength': 16,
             'description': '必须传刚读取的get_train_consist.signature，防止编组变化后删错车。'}}
READ_SPECS = {
    'get_rail_vehicle_catalog': ('查询铁路商店车型', '分页查询当前游戏加载的机车、车厢、固定动车组。默认只列当前年代可用项；multiple_unit_only零件不可单独购买。raw_price=-1是自动计算价格，不是免费。',
        {'query': {'type': 'string', 'maxLength': 128}, 'kind': {'type': 'string', 'enum': ['locomotive', 'wagon', 'multiple_unit']},
         'offset': {'type': 'integer', 'minimum': 0, 'maximum': 100000}, 'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
         'include_unavailable': {'type': 'boolean'}, 'refresh': {'type': 'boolean'}}, []),
    'get_rail_depots': ('查询可购买列车的铁路车库', '返回当前玩家的铁路车库。车库存在不保证其与线路连通。', {}, []),
    'get_train_consist': ('查询列车机车与车厢编组', '读取每辆车的车型、方向、装载配置、现有组合和签名。part_index和existing_group_index均从0开始；固定动车组只能整组增删或移动。', TRAIN, ['display_name']),
    'get_vehicle_management_operation': ('查询车辆管理命令结果', '使用原command_id查询异步引擎回调、新购列车ID及编组回读验证。SUBMITTED不代表已执行成功；结果不明时禁止换command_id重复购买。',
        {'command_id': COMMON['command_id']}, ['command_id']),
}
WRITE_SPECS = {
    'add_train_unit': ('给列车添加机车或车厢', '按车型资源键插入一个单元，保留其他单元的配置、购入时间和维护状态。group_index是插入前的组合序号，等于组合数量表示追加。列车必须停止。',
        {**TRAIN, **SIGNATURE, 'resource_key': KEY, 'group_index': INDEX, 'reversed': {'type': 'boolean'}}, ['display_name', 'expected_consist_signature', 'resource_key', 'group_index']),
    'remove_train_unit': ('移除列车机车或车厢', '删除指定group_index的单元，固定动车组按整组删除；普通机车/车厢按单辆删除。保留其他单元，拒绝空编组、无动力编组和行驶中的列车。',
        {**TRAIN, **SIGNATURE, 'group_index': INDEX}, ['display_name', 'expected_consist_signature', 'group_index']),
    'edit_train_consist': ('编辑列车编组', '按units重排、保留、删除现有组合并添加商店车型。现有单元用existing_group_index保留年龄/维护配置；新单元用resource_key购买。列车必须停止。',
        {**TRAIN, **SIGNATURE, 'units': UNITS}, ['display_name', 'expected_consist_signature', 'units']),
    'replace_train': ('更新列车车型与编组', '完整更换为units指定的新车，不另调用buy_train。units只能用商店resource_key，不能保留旧单元；新车使用新购默认状态。列车必须停止。',
        {**TRAIN, **SIGNATURE, 'units': UNITS}, ['display_name', 'expected_consist_signature', 'units']),
    'buy_train': ('从商店购买列车', '以车型resource_key构造完整新编组，在明确指定的铁路车库购买一次。需查询异步结果取得result_vehicle_id，再调用assign_train_to_line。引擎计算价格并扣款；不会手动扣款。',
        {'depot_id': ID, 'units': UNITS}, ['depot_id', 'units']),
    'clone_train': ('克隆列车到车库', '复制列车车型/编组/装载选择，在指定铁路车库购买新车；不复制旧车年龄与维护损耗，不自动上线。仍要求车型在当前年代可用。',
        {**TRAIN, 'depot_id': ID}, ['display_name', 'depot_id']),
    'send_train_to_depot': ('回送列车到车库', '请求游戏寻找最近可达车库。sell_on_arrival=true表示到库后出售；默认false。引擎回调成功不代表已经到库。',
        {**TRAIN, 'sell_on_arrival': {'type': 'boolean', 'default': False}}, ['display_name']),
    'sell_train': ('出售列车', '立即请求出售整列列车，与到库后出售不同。此操作不可用取消限速撤销。', TRAIN, ['display_name']),
    'assign_train_to_line': ('给线路加车或调整列车线路', '把指定列车分配至line_id，从0起始stop_index作为下一停站。不购买车辆，不保证当前所在车库到线路可达。',
        {**TRAIN, 'line_id': ID, 'stop_index': INDEX}, ['display_name', 'line_id', 'stop_index']),
}
VEHICLE_WRITES = {name: name.upper() for name in WRITE_SPECS}
VEHICLE_TOOLS = []
for write, specs in ((False, READ_SPECS), (True, WRITE_SPECS)):
    for name, (title, description, properties, required) in specs.items():
        VEHICLE_TOOLS.append({'name': name, 'title': title,
            'description': description + (' 默认dry_run=true；执行需confirmation=工具名大写:command_id、写权限与操作白名单。查询异步状态确认结果。' if write else ''),
            'inputSchema': {'type': 'object', 'additionalProperties': False,
                'properties': {**(COMMON if write else {}), **properties},
                'required': ([*required, 'command_id', 'reason'] if write else required)},
            'outputSchema': {'type': 'object'}})
VEHICLE_TOOL_NAMES = {t['name'] for t in VEHICLE_TOOLS}
