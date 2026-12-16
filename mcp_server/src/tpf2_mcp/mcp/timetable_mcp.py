"""Timetable tool contracts and strict validation without jsonschema."""
import math
import re


def integer(low=0, high=86400):
    return dict(type='integer',minimum=low,maximum=high)


def array(items):
    return dict(type='array',items=items,minItems=1,maxItems=256,uniqueItems=True)


def mapping(items):
    return dict(type='object',additionalProperties=items)


def obj(properties,required=()):
    return dict(type='object',properties=properties,required=list(required),additionalProperties=False)


def string(*choices):
    return dict(type='string',minLength=1,maxLength=512,**({'enum':choices} if choices else {}))


ID = integer(0,2**53-1)
BOOL = {'type':'boolean'}
PLAN = dict(plan_name=dict(string(),pattern=r'[A-Za-z0-9._-]{1,48}'))
CONTROL = dict(PLAN,command_id=dict(string(),pattern=r'[A-Za-z0-9._:-]{1,128}'),reason=string(),
               dry_run=dict(BOOL,default=True),confirmation=string())
CHANGE = obj(dict(location=string(),direction=integer(1,2),stop_or_pass=string(
    'STOP','PASS','STOP-STOP','STOP-PASS','PASS-STOP','PASS-PASS'),
    vehicle_class=string('passenger','freight','emu'),metric=string('entry','exit','run','release'),
    seconds=dict(type='number',minimum=0,maximum=86400)),
    ['location','direction','stop_or_pass','vehicle_class','metric','seconds'])
SPECS = {
    'build_periodic_timetable': ('按当前存档线路生成并保存周期图。INFERRED 为拓扑推算。映射的键用字符串线路 ID。支持 plan_name 多层独立排图与 allow_partial 自动隔离无解线路。',
        obj(dict(PLAN,line_ids=array(integer(1,2**53-1)),period_s=integer(60),epoch_game_time_s=ID,
            intervals=mapping(integer(1)),phases=mapping(integer()),corridor=array(ID),
            classes=mapping(string('passenger','freight','emu')),speeds=mapping(integer(1,500)),
            use_section_times=BOOL,allow_partial=BOOL,track_kmh=integer(1,500),step_s=integer(1),throat_s=integer(1),clear_s=integer(),
            safety_s=integer(1),dwell_buffer_s=integer(),buffer_ratio=dict(type='number',minimum=0,maximum=1),
            locked_plan_names=array(dict(string(),pattern=r'[A-Za-z0-9._-]{1,48}')),
            section_paths=mapping(mapping(array(ID))),independent_tracks=mapping(mapping(array(ID)))),['line_ids'])),
    'get_timetable_plan': ('查询当前同存档同拓扑运行图及校验报告（支持 plan_name 指定分层，默认 default）',obj(PLAN)),
    'get_station_dispatch_plan': ('按拓扑 node_id 查询本站工作表（支持 plan_name）',obj(dict(PLAN,node_id=ID),['node_id'])),
    'get_timetable_calibration': ('查询耗时中位数、绝对偏差和强制参数（支持 plan_name）',obj(PLAN)),
    'get_dispatcher_status': ('查看各站接车余量、认领和扣停状态（省略 plan_name 且存在多层时返回全层汇总）',obj(PLAN)),
    'calibrate_timetable_timings': ('按节点或 A>B 区间覆盖秒数。apply_measured 使用已采样中位数并重排。',
        obj(dict(CONTROL,changes=array(CHANGE),apply_measured=BOOL),['command_id','reason'])),
    'start_station_dispatchers': ('默认启动只读观察，dry_run=false 才执行控车。支持 plan_name 多层独立调度、control_scope=hub_only、sync_stop_policies 打底与 yield_freight 货让客弹性待避。',
        obj(dict(CONTROL,node_ids=array(ID),smooth=BOOL,
                 control_scope=string('hub_only','all'),
                 deadband_s=dict(type='number',minimum=0,maximum=300),
                 sync_stop_policies=BOOL,
                 load_mode=string('LOAD_IF_AVAILABLE','FULL_LOAD_ANY','FULL_LOAD_ALL'),
                 yield_freight=BOOL,
                 freight_yield_window_s=dict(type='number',minimum=10,maximum=180)),
            ['command_id','reason'])),
    'stop_station_dispatchers': ('停止观察或预览停机。实控停机释放本实例持有的控制（支持 plan_name）。',
        obj(CONTROL,['command_id','reason'])),
}
WRITES = set(list(SPECS)[-3:])
TOOLS = [dict(name=name,description=desc+(' 执行需 confirmation='+name.upper()+':<command_id>。' if name in WRITES else ''),
              inputSchema=schema,outputSchema={'type':'object'}) for name,(desc,schema) in SPECS.items()]


def check(value,schema,path='arguments'):
    kind = schema['type']
    if kind=='object' and isinstance(value,dict):
        if set(schema.get('required',[]))-value.keys():
            raise ValueError('MISSING_ARGUMENT '+path)
        for k,v in value.items():
            sub = schema.get('properties',{}).get(k,schema['additionalProperties'])
            if not sub:
                raise ValueError('UNKNOWN_ARGUMENT '+k)
            check(v,sub,path+'.'+k)
        return
    if kind=='array' and isinstance(value,list) and 1<=len(value)<=256:
        for i,v in enumerate(value):
            if v in value[:i]:
                raise ValueError('DUPLICATE '+path)
            check(v,schema['items'],path)
        return
    if kind=='boolean' and type(value) is bool:
        return
    if kind=='string' and isinstance(value,str) and value.strip() and len(value)<=512:
        if value in schema.get('enum',[value]) and re.fullmatch(schema.get('pattern',r'[\s\S]+'),value):
            return
    if (kind=='integer' and type(value) is int or kind=='number' and type(value) in (int,float)):
        if schema['minimum']<=value<=schema['maximum'] and math.isfinite(value):
            return
    raise ValueError('INVALID '+path)
