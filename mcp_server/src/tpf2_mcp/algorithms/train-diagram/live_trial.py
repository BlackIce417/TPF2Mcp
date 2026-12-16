"""Continuously trial an offline diagram using existing MCP hold/release tools.

All game writes go through MCP and its permissions, confirmations and journal.
Native reads are cheap shared-memory frames; control-state reads use the existing
Loader command class. No new hooks, forced movement, or line changes are used.
"""
from __future__ import annotations
import argparse
import json
import math
import os
from pathlib import Path
import sys
import time
import urllib.request
from collections import Counter

ROOT=Path(__file__).resolve().parents[5]
sys.path.insert(0,str(ROOT/'mcp_server/src'))
from tpf2_mcp.transport.loader_telemetry import read_train_frame,read_train_footprints,read_train_identities
from tpf2_mcp.transport.lua_commands import LoaderLuaCommandClient


def write_json(path,value):
    tmp=path.with_suffix('.pending')
    tmp.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    tmp.replace(path)


def release_time(planned_departure,observed_arrival,minimum_dwell,lead):
    """The planned dwell includes door closing, rather than adding it twice."""
    if not 0<=lead<=10 or minimum_dwell<lead:raise ValueError('Invalid release lead')
    return max(planned_departure,observed_arrival+minimum_dwell)-lead


class Rpc:
    def __init__(self,url):self.url=url;self.sequence=0
    def call(self,name,args=None):
        self.sequence+=1
        request=urllib.request.Request(self.url,data=json.dumps(dict(jsonrpc='2.0',id=self.sequence,method='tools/call',params=dict(name=name,arguments=args or {}))).encode(),headers={'Content-Type':'application/json','Accept':'application/json, text/event-stream'})
        with urllib.request.urlopen(request,timeout=12) as response:body=response.read().decode()
        reply=json.loads(next((line[6:] for line in body.splitlines() if line.startswith('data: ')),body))
        if 'error' in reply:raise RuntimeError(f'{name}: {reply["error"]}')
        result=reply['result']
        if result.get('isError'):raise RuntimeError(f'{name}: {result}')
        value=result.get('structuredContent')
        if value is None:value=json.loads(next(item['text'] for item in result['content'] if item['type']=='text'))
        return value


class Diagram:
    def __init__(self,plan,epoch):
        self.plan=plan;self.epoch=epoch;self.claims={}
        self.period=plan['period_s']
        self.rotations={r['id']:r for r in plan['rotations']}
    def acquire(self,service,vehicle_id,ready):
        cycle=math.floor((ready-self.epoch)/self.period)
        candidates=[]
        for q in range(cycle-1,cycle+3):
            for r in self.plan['rotations']:
                if r['service']!=service:continue
                key=f'{q}:{r["id"]}'
                due=self.epoch+q*self.period+r['departure_s']
                if due>=ready-.01 and key not in self.claims:candidates.append((due,key,q,r))
        if not candidates:raise RuntimeError('NO_UNCLAIMED_SLOT')
        due,key,q,r=min(candidates,key=lambda item:(item[0],item[1]))
        self.claims[key]=dict(vehicle_id=vehicle_id,due=due,status='RESERVED')
        return dict(key=key,rotation_id=r['id'],cycle=q,base=self.epoch+q*self.period,departure_due=due)
    def call(self,assignment,index):
        r=self.rotations[assignment['rotation_id']]
        nodes=self.plan['event_graph']['nodes'];prefix=r['id']+f':{index}:'
        a=nodes.get(prefix+'A');d=nodes.get(prefix+'D')
        if not a and not d:raise RuntimeError('MISSING_EVENT')
        event=a or d
        return dict(station_name=event['station_name'],station_id=event['station_id'],
                    raw_stop_index=event['raw_stop_index'],arrival_due=assignment['base']+a['time_s'] if a else None,
                    departure_due=assignment['base']+d['time_s'] if d else None)


class Trial:
    def __init__(self,plan,output,url,*,write=False,interval=.5,resume_run=None):
        self.plan=plan;self.output=output;self.rpc=Rpc(url);self.write=write;self.interval=interval
        self.resume_run=resume_run;self.release_leads={i:3.6 for i in range(len(plan["profiles"]))}
        self.client=LoaderLuaCommandClient.for_simulation(timeout=8)
        self.session=plan['source_session'];self.profiles=plan['profiles']
        self.fleet={v['entity_id']:dict(display_name=v['display_name'],service=si,line_id=p['line_id'],
                                         assignment=None,next_index=0,visit=None,owned_hold=False,last_renew=0,
                                         stopped_since=None,last_state=None,completed=0)
                    for si,p in enumerate(self.profiles) for v in p['fleet_source']}
        self.counter=0;self.metrics=Counter();self.tick_no=0;self.last_frame_time=None;self.last_tick=0
        self.run_id=f'wxtrial-{int(time.time())}'
        self.diagram=None;self.epoch_fixed=False;self.last_game=None
        self.last_report=0;self.last_health=0;self.last_names=0;self.error_count=0
        self.observation_suspended_at=None;self.handoff_requested=False
        self.event_file=(output/'events.jsonl').open('a',encoding='utf-8',buffering=1)
        self.sample_file=(output/'samples.jsonl').open('a',encoding='utf-8',buffering=1)
    def event(self,kind,**data):
        row=dict(wall_time=time.time(),game_time_s=self.last_game,kind=kind,**data)
        self.event_file.write(json.dumps(row,ensure_ascii=False,allow_nan=False)+'\n')
        self.metrics[kind]+=1
        print(json.dumps(row,ensure_ascii=False),flush=True)
    def command(self,name,vid,reason,**params):
        train=self.fleet[vid];self.counter+=1
        cid=f'{self.run_id}-{self.counter:06}'
        args=dict(command_id=cid,display_name=train['display_name'],vehicle_id=vid,reason=reason,**params)
        # Preview on every action provides a fresh identity/line check through MCP.
        preview=self.rpc.call(name,dict(args,dry_run=True))
        if preview.get('session_id')!=self.session or preview.get('before',{}).get('line_id')!=train['line_id']:
            raise RuntimeError('COMMAND_IDENTITY_OR_SESSION_CHANGED')
        if not preview.get('write_enabled') or not preview.get('preconditions_met'):
            self.event('COMMAND_PRECONDITION_FAILED',display_name=train['display_name'],tool=name,preview=preview)
            return False
        if not self.write:
            self.event('DRY_RUN',tool=name,args=args,preview=preview);return True
        # Track ownership before sending, including an uncertain response.
        if name=='hold_train_at_station':train['owned_hold']=True
        self.event('COMMAND_SENT',tool=name,args=args,before=preview.get('before'))
        result=self.rpc.call(name,dict(args,dry_run=False,confirmation=f'{name.upper()}:{cid}'))
        self.event('COMMAND_RESULT',tool=name,display_name=train['display_name'],result=result)
        if result.get('status')!='POSTCONDITION_VERIFIED':
            raise RuntimeError(f'CONTROL_NOT_VERIFIED:{name}:{result.get("status")}')
        if name=='release_train_from_hold':train['owned_hold']=False
        train['last_renew']=time.monotonic()
        return True
    def control(self,vid):
        value=self.client.call('get_control_state',{'vehicle_id':vid},expected_session=self.session)
        if value.get('session_id')!=self.session or not 0<=time.time()-value.get('observed_at',0)<=3:
            raise RuntimeError('CONTROL_STATE_STALE')
        vehicle=value['vehicle'];f=self.fleet[vid]
        if vehicle['line_id']!=f['line_id'] or vehicle['name']!=f['display_name'] or vehicle['carrier']!=1:
            raise RuntimeError('TRAIN_CHANGED')
        return vehicle
    def preflight(self):
        health=self.rpc.call('get_bridge_status')
        if not health['loader']['connected'] or not health['controller']['connected']:
            raise RuntimeError('NATIVE_BRIDGE_OFFLINE')
        if health['lua_commands']['session_id']!=self.session:raise RuntimeError('SESSION_MISMATCH')
        if not health['lua_commands']['allow_write_operations']:raise RuntimeError('WRITE_DISABLED')
        if self.rpc.call('get_active_train_controls')['active_count']:
            raise RuntimeError('EXISTING_SPEED_CONTROLS_REQUIRE_REVIEW')
        original={}
        if self.resume_run is None:
            for vid in self.fleet:original[str(vid)]=self.control(vid)
        write_json(self.output/'original-control-state.json',original)
        clock=read_train_footprints()['simulation_clock']['game_time']/1000
        self.last_game=clock
        self.diagram=Diagram(self.plan,clock+90)
        self.event('START',run_id=self.run_id,mode='LIVE' if self.write else 'DRY_RUN',
                   provisional_epoch_s=self.diagram.epoch,session_id=self.session,
                   fleet=[f['display_name'] for f in self.fleet.values()],
                   note='Rolling entry at each line northbound Hankou origin; no initial vehicle reset')
        if self.resume_run is not None:self.resume(self.resume_run)
        write_json(self.output/'run.json',dict(pid=os.getpid(),run_id=self.run_id,plan_period_s=self.plan['period_s'],session_id=self.session,started_at=time.time(),resume_run=str(self.resume_run) if self.resume_run else None))
    def resume(self,source):
        events=[json.loads(line) for line in (source/'events.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]
        if not events or events[-1]['kind'] not in ('STOPPED','RUNNER_HANDOFF'):raise RuntimeError('PREVIOUS_DISPATCHER_STILL_ACTIVE')
        if (source/'checkpoint.json').exists():
            saved=json.loads((source/'checkpoint.json').read_text(encoding='utf-8'))
            if saved['session_id']!=self.session or time.time()-saved['wall_time']>30:raise RuntimeError('CHECKPOINT_STALE_OR_SESSION_CHANGED')
            self.diagram=Diagram(self.plan,saved['epoch']);self.diagram.claims=saved['claims']
            self.epoch_fixed=saved['epoch_fixed'];self.fleet={int(k):v for k,v in saved['fleet'].items()}
            self.release_leads={int(k):v for k,v in saved['release_leads'].items()}
            for f in self.fleet.values():f['last_renew']=0
            self.event('EPOCH_CONFIRMED',epoch_game_time_s=self.diagram.epoch,reason='RESUMED_CHECKPOINT',source_run=str(source))
            self.event('RESUMED',source_run=str(source),restored_claims=len(self.diagram.claims))
            return
        start=next(r for r in events if r['kind']=='START')
        if start['session_id']!=self.session:raise RuntimeError('RESUME_SESSION_CHANGED')
        epoch=next((r['epoch_game_time_s'] for r in reversed(events) if r['kind']=='EPOCH_CONFIRMED'),None)
        if epoch is None:raise RuntimeError('RESUME_REQUIRES_CONFIRMED_EPOCH')
        self.diagram=Diagram(self.plan,epoch);self.epoch_fixed=True
        last=None
        with (source/'samples.jsonl').open(encoding='utf-8') as stream:
            for line in stream:
                if line.strip():last=json.loads(line)
        if last is None or time.time()-last['wall_time']>30:raise RuntimeError('RESUME_SAMPLE_TOO_OLD')
        by_name={r['display_name']:r for r in last['trains']}
        for vid,f in self.fleet.items():
            old=by_name[f['display_name']]
            f['assignment']=old['assignment'];f['visit']=old['visit'];f['last_state']=old['state']
            f['owned_hold']=bool(old.get('owned_hold'));f['last_renew']=0
            f['completed']=sum(r['kind']=='FULL_ROTATION_RETURN' and r.get('display_name')==f['display_name'] for r in events)
            if f['assignment']:
                departed=[r for r in events if r['kind']=='DEPARTED' and r.get('display_name')==f['display_name'] and r['assignment']['key']==f['assignment']['key']]
                if departed:
                    raw=departed[-1]['raw_stop_index']
                    f['next_index']=next(i for i,s in enumerate(self.profiles[f['service']]['stops']) if s['raw_stop_index']==raw)+1
                if f['visit'] and not f['visit'].get('unmanaged') and not f['visit'].get('released'):
                    lead=self.release_leads[f['service']]
                    f['visit']['release_due']=max(f['visit']['planned_departure']-lead,f['visit']['arrival']+self.profiles[f['service']]['stops'][f['visit']['index']]['dwell_s']-lead)
        for r in events:
            if r['kind']=='ASSIGNED':
                a=r['assignment'];rotation=self.diagram.rotations[a['rotation_id']]
                self.diagram.claims[a['key']]=dict(vehicle_id=next(v for v,f in self.fleet.items() if f['display_name']==r['display_name']),due=epoch+a['cycle']*self.diagram.period+rotation['departure_s'],status='RESERVED')
            if r['kind']=='DEPARTED' and r['raw_stop_index']==self.profiles[self.fleet[next(v for v,f in self.fleet.items() if f['display_name']==r['display_name'])]['service']]['stops'][0]['raw_stop_index']:
                self.diagram.claims[r['assignment']['key']]['status']='DEPARTED'
        self.event('EPOCH_CONFIRMED',epoch_game_time_s=epoch,reason='RESUMED_WITHOUT_RESET',source_run=str(source))
        self.event('RESUMED',source_run=str(source),restored_claims=len(self.diagram.claims),release_leads_s=self.release_leads)
    def start_visit(self,vid,now):
        f=self.fleet[vid];c=self.control(vid)
        if c['raw_state']!=2:return
        p=self.profiles[f['service']];raw=c['stop_index'];minimum=p['stops'][0]['dwell_s']
        assignment=f['assignment'];index=None
        if assignment is not None:
            matches=[i for i in range(f['next_index'],len(p['stops'])+1)
                     if self.diagram.call(assignment,i)['raw_stop_index']==raw]
            if matches:index=matches[0]
            if index is not None and index>f['next_index']:
                self.event('MISSED_STOP_OBSERVATION',display_name=f['display_name'],expected=f['next_index'],observed=index)
            if index==len(p['stops']):
                f['completed']+=1;self.event('FULL_ROTATION_RETURN',display_name=f['display_name'],assignment=assignment)
                f['assignment']=None;assignment=None;index=None
        if assignment is None:
            if raw!=p['stops'][0]['raw_stop_index']:
                f['visit']=dict(raw_stop_index=raw,unmanaged=True,arrival=now)
                self.event('OBSERVED_UNMANAGED_ARRIVAL',display_name=f['display_name'],raw_stop_index=raw)
                return
            # Initial departure defines epoch; other vehicles join after it is confirmed.
            if not self.epoch_fixed and f['service']!=0:
                f['visit']=dict(raw_stop_index=raw,unmanaged=True,arrival=now)
                return
            assignment=self.diagram.acquire(f['service'],vid,now+minimum)
            f['assignment']=assignment;f['next_index']=0;index=0
            self.event('ASSIGNED',display_name=f['display_name'],assignment=assignment)
        if index is None:
            self.event('ROUTE_INDEX_MISMATCH',display_name=f['display_name'],raw_stop_index=raw,assignment=assignment)
            f['visit']=dict(raw_stop_index=raw,unmanaged=True,arrival=now);return
        call=self.diagram.call(assignment,index)
        minimum=p['stops'][index]['dwell_s']
        due=call['departure_due']
        if due is None:raise RuntimeError('MISSING_DEPARTURE_EVENT')
        lead=self.release_leads[f['service']]
        release=release_time(due,now,minimum,lead)
        visit=dict(raw_stop_index=raw,index=index,arrival=now,planned_departure=due,
                   release_due=release,station=call['station_name'],released=False,unmanaged=False)
        f['visit']=visit
        self.event('ARRIVED',display_name=f['display_name'],visit=visit,
                   arrival_delay_s=None if call['arrival_due'] is None else now-call['arrival_due'])
        if c.get('raw_userStopped'):
            self.event('USER_STOPPED_NOT_OVERRIDDEN',display_name=f['display_name']);visit['unmanaged']=True;return
        if release-now>.5:
            if self.command('hold_train_at_station',vid,
                            f"运行图试运营：{call['station_name']}等待计划发车；班次{assignment['rotation_id']}，到点放行，看门狗60秒",max_hold_seconds=60):
                f['owned_hold']=self.write
    def finish_visit(self,vid,now):
        f=self.fleet[vid];v=f['visit']
        if v is None:return
        if not v.get('unmanaged'):
            if v.get('release_game') is not None:
                measured=now-v['release_game']
                if 0<=measured<=10:
                    self.release_leads[f['service']]=.7*self.release_leads[f['service']]+.3*measured
                    self.event('RELEASE_LATENCY',display_name=f['display_name'],measured_s=measured,estimated_s=self.release_leads[f['service']])
            if not v['released']:self.event('DEPARTED_WITHOUT_RELEASE',display_name=f['display_name'],visit=v)
            if not self.epoch_fixed and f['assignment']['rotation_id']=='L1-R01' and v['index']==0:
                delta=now-self.diagram.epoch
                self.diagram.epoch=now;self.epoch_fixed=True
                for other in self.fleet.values():
                    if other['assignment']:
                        other['assignment']['base']+=delta;other['assignment']['departure_due']+=delta
                        if other['visit'] and not other['visit'].get('unmanaged'):
                            other['visit']['planned_departure']+=delta;other['visit']['release_due']+=delta
                for claim in self.diagram.claims.values():claim['due']+=delta
                self.event('EPOCH_CONFIRMED',epoch_game_time_s=now,display_name=f['display_name'],initial_release_lag_s=delta)
            assignment=f['assignment']
            if v['index']==0:self.diagram.claims[assignment['key']]['status']='DEPARTED'
            f['next_index']=v['index']+1
            self.event('DEPARTED',display_name=f['display_name'],station=v['station'],raw_stop_index=v['raw_stop_index'],
                       assignment=assignment,planned_departure=v['planned_departure'],departure_delay_s=now-v['planned_departure'],
                       dwell_observed_s=now-v['arrival'])
        if f['owned_hold']:
            self.command('release_train_from_hold',vid,'试运营清理：列车已离开等待状态，清除本次扣停标志')
        f['visit']=None
    def tick(self):
        wall=time.time();mono=time.monotonic()
        fp=read_train_footprints()
        if fp.get('session_id')!=self.session:raise RuntimeError('SESSION_CHANGED')
        if not 0<=wall-fp.get('generated_at',0)<=3:raise RuntimeError('STALE_TELEMETRY')
        frame=read_train_frame();now=frame.header.sample_time_us/1e6
        if abs(now-fp['simulation_clock']['game_time']/1000)>3:raise RuntimeError('CLOCK_CHANNEL_MISMATCH')
        if self.last_game is not None and now<self.last_game-.1:raise RuntimeError('SIMULATION_CLOCK_REWOUND')
        self.last_game=now
        actual={t.entity_id:t for t in frame.trains if t.entity_id in self.fleet}
        if set(actual)!=set(self.fleet):raise RuntimeError('FLEET_MISSING')
        if mono-self.last_names>10:
            names={v.entity_id:v.display_name for v in read_train_identities()}
            if any(names.get(vid)!=f['display_name'] for vid,f in self.fleet.items()):raise RuntimeError('IDENTITY_CHANGED')
            self.last_names=mono
        rows=[]
        for vid,t in actual.items():
            f=self.fleet[vid]
            if t.line_entity_id!=f['line_id']:raise RuntimeError('LINE_CHANGED')
            state=int(t.state);speed=float(t.current_speed_mps)*3.6
            if state==2:
                if f['visit'] is None:self.start_visit(vid,now)
                v=f['visit']
                if v and not v.get('unmanaged') and not v.get('released'):
                    if now>=v['release_due']-.1:
                        if self.command('release_train_from_hold',vid,
                                        f"运行图试运营：{v['station']}已到计划发车时刻，放行班次{f['assignment']['rotation_id']}；晚点{max(0,now-v['planned_departure']):.1f}秒"):
                            v['released']=True;v['release_wall']=wall;v['release_game']=now
                    elif mono-f['last_renew']>=20:
                        self.command('hold_train_at_station',vid,
                                     f"运行图试运营：{v['station']}距计划放行仍有{v['release_due']-now:.1f}仿真秒；续期扣停，看门狗60秒",max_hold_seconds=60)
                elif v and v.get('released') and wall-v.get('release_wall',wall)>30 and not v.get('release_delay_reported'):
                    self.event('RELEASE_NOT_DEPARTED',display_name=f['display_name'],visit=v);v['release_delay_reported']=True
            else:self.finish_visit(vid,now)
            if state!=2 and speed<.5:
                if f['stopped_since'] is None:f['stopped_since']=now
                if now-f['stopped_since']>=60 and not f.get('stop_reported'):
                    self.event('RUNNING_STATE_STATIONARY',display_name=f['display_name'],duration_s=now-f['stopped_since'],edge_id=int(t.center_edge.edge_entity_id));f['stop_reported']=True
            else:f['stopped_since']=None;f['stop_reported']=False
            f['last_state']=state
            rows.append(dict(display_name=f['display_name'],state=state,speed_kmh=round(speed,2),line_id=f['line_id'],
                             edge_id=int(t.center_edge.edge_entity_id),position01=float(t.center_edge.position01),
                             assignment=f['assignment'],visit=f['visit'],owned_hold=f['owned_hold']))
        self.sample_file.write(json.dumps(dict(wall_time=wall,game_time_s=now,sample_sequence=int(frame.header.sample_sequence),trains=rows),ensure_ascii=False)+'\n')
        self.tick_no+=1
        if mono-self.last_report>5:
            status=dict(run_id=self.run_id,pid=os.getpid(),status='RUNNING',last_observed_at=wall,game_time_s=now,
                        epoch_game_time_s=self.diagram.epoch,epoch_confirmed=self.epoch_fixed,
                        elapsed_simulation_s=now-self.diagram.epoch,metrics=dict(self.metrics),trains=rows,
                        release_leads_s=self.release_leads,completed_rotations={f['display_name']:f['completed'] for f in self.fleet.values()})
            write_json(self.output/'status.json',status)
            write_json(self.output/'checkpoint.json',dict(session_id=self.session,wall_time=wall,epoch=self.diagram.epoch,
                       epoch_fixed=self.epoch_fixed,claims=self.diagram.claims,fleet=self.fleet,release_leads=self.release_leads))
            self.last_report=mono
        if self.observation_suspended_at is not None:
            self.event('TELEMETRY_RESUMED',interruption_wall_s=time.time()-self.observation_suspended_at)
            self.observation_suspended_at=None
        self.error_count=0
    def cleanup(self):
        for vid,f in self.fleet.items():
            if f['owned_hold']:
                try:self.command('release_train_from_hold',vid,'试运营暂停/退出清理：解除本程序扣停，恢复游戏自动运行')
                except Exception as exc:self.event('CLEANUP_FAILED',display_name=f['display_name'],error=str(exc),watchdog_s=60)
    def run(self):
        self.preflight()
        try:
            while not (self.output/'STOP').exists():
                if (self.output/'HANDOFF').exists():
                    self.handoff_requested=True
                    write_json(self.output/'checkpoint.json',dict(session_id=self.session,wall_time=time.time(),epoch=self.diagram.epoch,
                               epoch_fixed=self.epoch_fixed,claims=self.diagram.claims,fleet=self.fleet,release_leads=self.release_leads))
                    self.event('RUNNER_HANDOFF',reason='Graceful handoff; existing holds retain 60-second watchdog')
                    break
                start=time.monotonic()
                try:self.tick()
                except Exception as exc:
                    if any(token in str(exc) for token in ['STALE_TELEMETRY','heartbeat missing or stale','CLOCK_CHANNEL_MISMATCH']):
                        if self.observation_suspended_at is None:
                            self.observation_suspended_at=time.time()
                            self.event('TELEMETRY_SUSPENDED',reason=str(exc),action='No new control; retain existing watchdog leases')
                        write_json(self.output/'status.json',dict(status='WAITING_FOR_FRESH_TELEMETRY',pid=os.getpid(),run_id=self.run_id,
                                   last_observed_at=time.time(),last_game_time_s=self.last_game,reason=str(exc)))
                        time.sleep(.5)
                        continue
                    self.error_count+=1;self.event('ERROR',error=repr(exc),consecutive=self.error_count)
                    self.cleanup()
                    write_json(self.output/'status.json',dict(status='OBSERVATION_ERROR',pid=os.getpid(),run_id=self.run_id,last_observed_at=time.time(),error=repr(exc)))
                    if any(s in str(exc) for s in ['SESSION_CHANGED','CLOCK_REWOUND','LINE_CHANGED','IDENTITY_CHANGED','FLEET_MISSING']):
                        # Remain alive observing, but require an explicit repaired configuration before new control.
                        while not (self.output/'STOP').exists():time.sleep(.5)
                        break
                    time.sleep(min(5,self.error_count))
                time.sleep(max(.05,self.interval-(time.monotonic()-start)))
        finally:
            if not self.handoff_requested:
                self.cleanup();self.event('STOPPED')
            write_json(self.output/'status.json',dict(status='HANDED_OFF' if self.handoff_requested else 'STOPPED',pid=os.getpid(),run_id=self.run_id,last_observed_at=time.time(),metrics=dict(self.metrics)))
            self.event_file.close();self.sample_file.close()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--plan',type=Path,default=ROOT/'diagnostics/wuxiao-fleet-periodic/timetable.json')
    parser.add_argument('--output',type=Path,default=ROOT/'diagnostics/wuxiao-live-trial/run-01')
    parser.add_argument('--url',default='http://127.0.0.1:8766/mcp')
    parser.add_argument('--execute',action='store_true')
    parser.add_argument('--resume-run',type=Path)
    args=parser.parse_args()
    output=args.output.resolve()
    if not output.is_relative_to(ROOT):raise ValueError('Trial output must stay inside project')
    output.mkdir(parents=True,exist_ok=True)
    if (output/'run.json').exists():raise RuntimeError('Use a new trial directory; do not duplicate a dispatcher')
    plan=json.loads(args.plan.read_text(encoding='utf-8'))
    if not plan.get('validation',{}).get('passed'):raise RuntimeError('PLAN_NOT_VALIDATED')
    Trial(plan,output,args.url,write=args.execute,resume_run=args.resume_run).run()


if __name__=='__main__':main()
