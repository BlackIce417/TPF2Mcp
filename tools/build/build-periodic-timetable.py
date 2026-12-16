"""Compile an offline periodic timetable, tables and plots from saved inputs."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'mcp_server/src'))
from tpf2_mcp.algorithms.generate_timetable.generate_timetable import compile_plan, expand_window, validate_plan


def write_json(path, value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')


def build_tables(plan):
    period=plan['period_seconds']
    view=expand_window(plan,0,period)
    departures=[t for t in view['trips'] if 0 <= t['departure_s'] < period]
    # Tables contain references and derived times; the canonical plan owns timings.
    trip_rows=[]
    for t in departures:
        trip_rows.append({k:t[k] for k in ('trip_instance_id','trip_id','duty_instance_id','line_id','line_name',
                                         'direction','departure_s','arrival_s','departure_period','departure_offset_s',
                                         'vehicle_id','display_name','carry_in','carries_out','calls')})
    rotation_by_id={r['rotation_id']:r for r in plan['rotations']}
    assignment_by_duty={a['duty_id']:a for a in plan['assignments']}
    duties=[]
    for duty in sorted(plan['duties'],key=lambda d:d['start_s']):
        r=rotation_by_id[duty['rotation_id']]
        a=assignment_by_duty[duty['duty_id']]
        duties.append(dict(**duty, **{k:v for k,v in a.items() if k!='duty_id'},
                           line_name=r['line_name'], end_s=duty['start_s']+r['duration_s'],
                           full_rotation_duration_s=r['duration_s'],
                           return_to_anchor_s=duty['start_s']+r['calls'][-1]['arrival_s'],
                           trip_ids=[t['trip_id'] for t in plan['trips'] if t['duty_id']==duty['duty_id']]))
    return trip_rows,duties


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--proposal',type=Path,required=True)
    parser.add_argument('--snapshot',type=Path,required=True)
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--no-plots',action='store_true')
    args=parser.parse_args()
    output=args.output.resolve()
    if not output.is_relative_to(ROOT):
        parser.error('output must be inside the project or installed Mod root')
    proposal=json.loads(args.proposal.read_text(encoding='utf-8-sig'))
    snapshot=json.loads(args.snapshot.read_text(encoding='utf-8-sig'))
    plan=compile_plan(proposal,snapshot)
    output.mkdir(parents=True,exist_ok=True)
    write_json(output/'timetable.json',plan)
    # Round-trip through JSON: tables and plots use the saved canonical artifact.
    plan=json.loads((output/'timetable.json').read_text(encoding='utf-8'))
    validate_plan(plan)
    trip_rows,duties=build_tables(plan)
    write_json(output/'trip-table.json',dict(plan_id=plan['plan_id'],window_s=[0,plan['period_seconds']],trips=trip_rows))
    write_json(output/'vehicle-circulation.json',dict(plan_id=plan['plan_id'],duties=duties))
    write_json(output/'two-period-instances.json',expand_window(plan,0,2*plan['period_seconds']))
    # Keep diagnostics outside user profiles and other projects.
    os.environ['MPLCONFIGDIR']=str(output/'.mplconfig')
    from tpf2_mcp.algorithms.generate_timetable.plotting import format_time, render_timetable
    lines=['# 班次表与车辆周转','',f"计划：{plan['plan_id']}。全部时间为游戏仿真秒，计划起点尚未绑定游戏时钟。",'',
           '## 0—120分钟发车班次','',
           '| 班次实例 | 线路 | 方向 | 发车 | 到达 | 担当列车 |','|---|---|---|---:|---:|---|']
    for t in trip_rows:
        direction=f"{t['calls'][0]['station_name']}→{t['calls'][-1]['station_name']}"
        lines.append(f"| {t['trip_instance_id'].split('/',1)[1]} | {t['line_name']} | {direction} | {format_time(t['departure_s'])} | {format_time(t['arrival_s'])} | {t['display_name']} |")
    lines += ['', '## 车辆完整交路','',
              '| 交路任务 | 列车 | 汉口发车 | 返回汉口 | 可接续时刻 | 下一任务 | 跨周期数 |',
              '|---|---|---:|---:|---:|---|---:|']
    for d in duties:
        lines.append(f"| {d['duty_id']} | {d['display_name']} | {format_time(d['start_s'])} | {format_time(d['return_to_anchor_s'])} | {format_time(d['end_s'])} | {d['next_duty_id']} | {d['next_cycle_delta']} |")
    lines += ['', '## 使用边界','',
              'timetable.json为唯一计划源。班次通过交路任务引用停站时刻，车辆绑定独立保存。其余JSON和图片均由它派生。',
              '实例的@周期号指交路发车所属周期。上一周期交路的返程班次可能在当前周期发车，以departure_period判断实际发车周期。',
              '输出包含跨周期在途班次，任务实例ID保持连续，不在周期切换时重建列车。',
              '本次只建立离线计划，未修改线路、站台、停站策略或游戏车辆。列车104沿用原计划可恢复运营的假设。',
              '完整交路和车辆接续已验证；站台占用、信号闭塞和咽喉冲突未验证，不能直接视作自动调度许可。']
    (output/'tables.md').write_text('\n'.join(lines),encoding='utf-8')
    if not args.no_plots:
        render_timetable(plan,output/'timetable-120min.png')
        render_timetable(plan,output/'boundary-100-140min.png',6000,8400)
    print(json.dumps(dict(plan_id=plan['plan_id'],period_seconds=plan['period_seconds'],
                         trips_per_period=len(trip_rows),duties_per_period=len(duties),
                         vehicles=plan['validation']['vehicle_count'],
                         cross_period_links=plan['validation']['cross_period_links'],
                         output=str(output),status=plan['validation']['status']),ensure_ascii=False))


if __name__=='__main__':
    main()
