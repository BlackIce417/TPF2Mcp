"""Summarize actual timetable trial events without sending game commands."""
import argparse
from collections import Counter,defaultdict
import json
from pathlib import Path
import statistics

ROOT=Path(__file__).resolve().parents[2]


def summarize(run):
    chain=[];current=run;seen=set()
    while current not in seen:
        if not current.is_relative_to(ROOT):raise ValueError('Resume history must remain in project')
        seen.add(current);chain.append(current)
        meta=json.loads((current/'run.json').read_text(encoding='utf-8'))
        parent=meta.get('resume_run')
        if not parent:break
        current=Path(parent).resolve()
    rows=[]
    for directory in reversed(chain):
        rows.extend(json.loads(line) for line in (directory/'events.jsonl').read_text(encoding='utf-8').splitlines() if line.strip())
    status=json.loads((run/'status.json').read_text(encoding='utf-8'))
    results=[r for r in rows if r['kind']=='COMMAND_RESULT']
    departures=[r for r in rows if r['kind']=='DEPARTED']
    arrivals=[r for r in rows if r['kind']=='ARRIVED']
    gaps=[]
    previous={}
    for r in rows:
        name=r.get('display_name')
        if r['kind']=='DEPARTED':previous[name]=r
        elif r['kind']=='ARRIVED' and name in previous:
            d=previous.pop(name)
            gaps.append(dict(display_name=name,source=d['station'],target=r['visit']['station'],
                             run_s=round(r['game_time_s']-d['game_time_s'],2),
                             arrival_delay_s=None if r.get('arrival_delay_s') is None else round(r['arrival_delay_s'],2)))
    summary=dict(run_id=status.get('run_id'),status=status['status'],last_observed_at=status['last_observed_at'],
                 elapsed_simulation_s=status.get('elapsed_simulation_s'),epoch_confirmed=status.get('epoch_confirmed'),
                 event_counts=dict(Counter(r['kind'] for r in rows)),command_results=dict(Counter(r['result'].get('status') for r in results)),
                 command_tools=dict(Counter(r['tool'] for r in results)),
                 assigned_trains=sorted(set(r['display_name'] for r in rows if r['kind']=='ASSIGNED')),
                 departure_delay_s=dict(count=len(departures),median=statistics.median(r['departure_delay_s'] for r in departures) if departures else None,
                                        maximum=max((r['departure_delay_s'] for r in departures),default=None)),
                 observed_legs=gaps,
                 problems=[r for r in rows if r['kind'] in ['ERROR','DEPARTED_WITHOUT_RELEASE','RELEASE_NOT_DEPARTED','RUNNING_STATE_STATIONARY','MISSED_STOP_OBSERVATION','ROUTE_INDEX_MISMATCH','CLEANUP_FAILED']],
                 trains=status.get('trains',[]))
    (run/'summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2),encoding='utf-8')
    text=['# 武孝城际试运营观测','',f"运行状态：{summary['status']}；运行标识：{summary['run_id']}。",
          f"已接入：{'、'.join(summary['assigned_trains']) or '暂无'}。",
          f"命令回读：{summary['command_results']}；已观察计划内发车{len(departures)}次。",
          f"发车偏差（秒）：{summary['departure_delay_s']}。",'',
          '## 已观察区段','', '| 列车 | 出发站 | 到达站 | 实测运行秒 | 到达偏差秒 |','|---|---|---|---:|---:|']
    for leg in gaps:text.append(f"| {leg['display_name']} | {leg['source']} | {leg['target']} | {leg['run_s']} | {leg['arrival_delay_s']} |")
    text+=['','## 需要跟踪的问题','']
    for r in summary['problems']:text.append('- '+json.dumps(r,ensure_ascii=False))
    if not summary['problems']:text.append('当前日志尚无被监控器标记的异常；不代表整个周期已验证。')
    text+=['','运行中自动刷新status.json和原始事件日志；本摘要为本次执行汇总工具时的快照。',
           '所有控制经已有MCP工具发送。原始命令回执见events.jsonl，半秒观测见samples.jsonl。']
    (run/'summary.md').write_text('\n'.join(text),encoding='utf-8')
    return {k:v for k,v in summary.items() if k not in ['trains','problems','observed_legs']}|dict(problem_count=len(summary['problems']),observed_legs=gaps[-5:])


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('run',type=Path)
    args=parser.parse_args();run=args.run.resolve()
    if not run.is_relative_to(ROOT):raise ValueError('Must remain in project')
    print(json.dumps(summarize(run),ensure_ascii=False,indent=2))
