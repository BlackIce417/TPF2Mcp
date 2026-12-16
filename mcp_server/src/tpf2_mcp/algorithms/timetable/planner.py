"""Priority-first periodic allocation with anonymous circulation."""
from collections import Counter
from statistics import median
from math import isfinite
from math import ceil
from typing import TypedDict
from .bounds import tighten
from .network import Network, key, positive
from .validation import validate


class StationPlan(TypedDict):
    node_id: int
    events: list
    period_s: int
    epoch_game_time_s: float


def template(net, route, profile):
    line = route['line']
    lid = line['line_id']
    cls = line.get('vehicle_class','passenger')
    speed = positive(line.get('max_speed_kmh') or 160)
    calls = net.expand(route,speed)
    rows = []
    direction = 1
    for i,(n,stop,sec) in enumerate(calls):
        prev,_,incoming = calls[i-1]
        turn = prev==sec['target'] and bool(stop)
        if turn and i:
            direction = 3-direction
        mode = 'STOP' if stop else 'PASS'
        station = net.stations[n]
        independent = station['independent_tracks'].get(f"{prev}>{sec['target']}",[])
        pool = [f"{stop['station_id']}:{t.get('station_index',0)}:{t['terminal_index']}"
                for t in (stop.get('allowed_terminals') or [stop['primary_terminal']]) if t.get('terminal_index') is not None] if stop else ['MAIN']
        if not pool:
            raise ValueError(f'NO_PLATFORM {lid}/{n}')
        minimum = max(60 if turn else 20,(stop.get('policy') or {}).get('min_waiting_time_seconds') or 0) if stop else 0
        def timing(metric):
            return ceil(profile.get(key(n,direction,mode,cls,metric), (15 if stop else 3)))
        ports = station['throats']
        rows.append(dict(node_id=n,previous=prev,next_node=sec['target'],section=sec,
            line_id=lid,direction=direction,vehicle_class=cls,mode=mode,
            event_kind='TURNAROUND' if turn else mode,stop_index=stop and stop['stop_index'],
            policy=stop and stop.get('policy'),terminals=stop and stop.get('allowed_terminals'),
            min_dwell=ceil(minimum),dwell_buffer=net.options.get('dwell_buffer_s',7) if stop else 0,
            entry=timing('entry'),exit=timing('exit'),pool=pool,planned_platform=pool[0],
            turnaround_slack_s=0,can_pass=len(set(independent))>=2 and not turn,yield_to=None,
            in_port=ports.get(str(incoming['edges'][-1]),prev),
            out_port=ports.get(str(sec['edges'][0]),sec['target'])))
    for i,e in enumerate(rows):
        nxt = rows[(i+1)%len(rows)]
        loc = f"{e['node_id']}>{nxt['node_id']}"
        k = key(loc,e['direction'],e['mode']+'-'+nxt['mode'],cls,'run')
        run = ceil(profile.get(k,e['section']['run']))
        if e['stop_index'] is not None:
            j = e['stop_index']
            samples = [a[j] for a in line.get('section_samples',[]) if 0<=j<len(a)
                       and type(a[j]) in (float,int) and isfinite(a[j]) and a[j]>0]
            e['section_time_reference_s'] = median(samples) if samples else None
            # A stop-pair measurement must never be charged again at every PASS.
            if samples and nxt['mode']=='STOP' and k not in profile and net.options.get('use_section_times'):
                run = max(run,ceil(median(samples))-e['exit']-nxt['entry'])
        e.update(run_key=k,run_source='CALIBRATION' if k in profile else (
            'SECTION_TIME' if run!=e['section']['run'] else 'TOPOLOGY'),next_entry=nxt['entry'],minimum_run=run+e['exit']+nxt['entry'],
                 buffer_s=ceil(run*net.options.get('buffer_ratio',.05)))
    return rows


def compact(rows):
    # Longest paths on the ordered chain of arrival/departure difference bounds.
    clock = 0
    for e in rows:
        e['planned_arr'] = clock
        clock += (e['min_dwell'] + e['dwell_buffer'] + e.get('extra', 0)
                  + e.get('turnaround_slack_s', 0))
        e['planned_dep'] = clock
        e['run_s'] = e['minimum_run']+e['buffer_s']
        clock += e['run_s']
    return clock


def allocate_slack(rows, seconds, shift=0):
    turns = [r for r in rows if r['event_kind'] == 'TURNAROUND'] or [rows[0]]
    share, remainder = divmod(seconds, len(turns))
    for i, r in enumerate(turns):
        r['turnaround_slack_s'] = share + (i < remainder)
    if len(turns) == 2 and shift:
        delta = max(-turns[1]['turnaround_slack_s'], min(turns[0]['turnaround_slack_s'], shift))
        turns[0]['turnaround_slack_s'] += delta
        turns[1]['turnaround_slack_s'] -= delta


def materialize(rows, phase, line, T, clear_s=5):
    count,fleet = line['count'],line['fleet']
    lid = line['line_id']
    events,arcs = [],[]
    turns = {}
    for j in range(count):
        start = phase+j*line['interval_s']-rows[0]['planned_dep']
        def slot(j,i):
            return f'{lid}.{j}.{i}'
        for i,r in enumerate(rows):
            sid = slot(j,i)
            e = dict(r,slot_id=sid,planned_arr=start+r['planned_arr'],planned_dep=start+r['planned_dep'],
                     train_number=f"{lid}-{2*j+r['direction']}")
            occupation = e['planned_dep'] - e['planned_arr'] + e['entry'] + e['exit'] + clear_s
            if (r['event_kind'] == 'TURNAROUND' or i == 0 and r.get('turnaround_slack_s')) and len(r['pool']) > 1:
                if occupation >= line['interval_s'] * .9:
                    pool = r['pool']
                    start_index = pool.index(r['planned_platform'])
                    # Check the wrap to trip zero as well as the preceding trips.
                    for k in range(len(pool)):
                        candidate = pool[(start_index + j + k) % len(pool)]
                        uses = turns.get((i, candidate))
                        if uses and min(j - uses[1], count - j + uses[0]) * line['interval_s'] < occupation:
                            continue
                        e['planned_platform'] = candidate
                        turns[i, candidate] = (uses[0] if uses else j, j)
                        break
            events.append(e)
            last = i+1==len(rows)
            target = slot((j+fleet)%count,0) if last else slot(j,i+1)
            arcs.append(dict(source=sid,target=sid,kind='CIRCULATION' if i==0 else
                ('TURNAROUND' if r['event_kind']=='TURNAROUND' else 'DWELL'),
                duration_s=r['planned_dep']-r['planned_arr'],minimum_s=r['min_dwell'],target_period_offset=0))
            arcs.append(dict(source=sid,target=target,kind='EXTERNAL_RUN' if r.get('external') else 'RUN',
                duration_s=r['run_s'],minimum_s=r['minimum_run'],target_period_offset=(j+fleet)//count if last else 0))
    return events,arcs


def line_priority(route):
    """CR priority: all passenger > all freight; within passenger, ordered strictly by
    the fleet's maximum operating speed (350 > 310 > 250 > 200 > 160 > 140 > 120 > freight)."""
    l = route['line']
    vc = str(l.get('vehicle_class') or 'passenger').lower()
    is_passenger = 0 if vc == 'freight' else 1
    speed = float(l.get('priority_speed_kmh') or l.get('max_speed_kmh') or (120 if vc == 'freight' else 160))
    return (is_passenger, speed)


def build(topology,routes,options=None,profile=None):
    opt = options or {}
    T = opt.get('period_s',3600)
    net = Network(topology,opt)
    plan = dict(period_s=T,epoch_game_time_s=opt.get('epoch_game_time_s',0),
        session_id=topology['session_id'],topology_id=topology['topology_id'],events=[],arcs=[],
        buffer_ratio=opt.get('buffer_ratio',.05),lines=[],excluded_lines=[],clear_s=opt.get('clear_s',5),throat_s=opt.get('throat_s',10))
    if not routes or len({r['line']['line_id'] for r in routes})!=len(routes):
        raise ValueError('EMPTY_OR_DUPLICATE_LINES')
    ordered = sorted(routes,key=line_priority,reverse=True)
    prepared = []
    for route in ordered:
        if any(not plan[k] or route[k]!=plan[k] for k in ('topology_id','session_id')):
            raise ValueError('SNAPSHOT_MISMATCH')
        l = route['line']
        lid = l['line_id']
        rows = template(net,route,profile or {})
        base = compact(rows)
        fleet = len(set(l['vehicle_ids']))
        target = opt.get('intervals',{}).get(str(lid))
        if target:
            if T%target:
                raise ValueError('INTERVAL_MUST_DIVIDE_PERIOD')
            fleet = ceil(base/target)
        if not fleet or base>fleet*T:
            raise ValueError(f'FLEET_INSUFFICIENT {lid} minimum={base} available={fleet*T}')
        interval = target or next((h for h in range(60,T+1,60) if T%h==0 and h*fleet>=min(fleet*T,ceil(base/.9))),T)
        line = dict(line_id=lid,fleet=fleet,available=len(l['vehicle_ids']),vehicle_ids=l['vehicle_ids'],
                    count=T//interval,interval_s=interval,base_s=base,slack_s=fleet*interval-base,
                    vehicle_class=str(l.get('vehicle_class') or 'passenger'),
                    max_speed_kmh=float(l.get('max_speed_kmh') or 160),
                    priority_speed_kmh=float(l.get('priority_speed_kmh') or l.get('max_speed_kmh') or 160))
        slack = fleet*interval-base
        core = opt.get('corridor',[])
        for r in rows:
            r['external'] = bool(core and (r['node_id'] not in core or r['next_node'] not in core))
        fixed = opt.get('phases',{}).get(str(lid))
        if fixed is not None and fixed>=interval:
            raise ValueError('PHASE_OUTSIDE_INTERVAL')
        phases = [fixed] if fixed is not None else list(range(0,interval,opt.get('step_s',5)))
        prepared.append((lid,rows,line,interval,slack,fixed,phases))

    allow_partial = bool(opt.get('allow_partial', False))
    last_error = [None]
    def place(depth, current):
        if depth == len(prepared):
            return current
        lid,rows,line,interval,slack,fixed,phases = prepared[depth]
        def variants():
            yield None,0,None
            for i,r in enumerate(rows):
                if r['can_pass'] and r['mode']=='STOP' and i:
                    for wait in range(5,min(slack,300)+1,5):
                        yield i,wait,None
            for i,r in enumerate(rows):
                for platform in r['pool'][1:]:
                    yield i,0,platform
        def attempts():
            shifts = (15, -15, 30, -30, 60, -60) if slack >= 30 else ()
            yield (None, 0, None, 0, phases)
            for shift in shifts:
                yield (None, 0, None, shift, phases)
            for variant in list(variants())[1:]:
                yield (*variant, 0, phases)
            if fixed is None and current['events'] and opt.get('step_s',5)>1:
                fine = [s for s in range(interval) if s not in phases]
                yield (None, 0, None, 0, fine)

        is_last = depth == len(prepared) - 1
        max_branches = 1 if (is_last or not current['events']) else 4
        min_gap = max(1, interval // 6)
        tried_phases = []
        branches = 0
        report = {'conflicts': []}
        used_platforms = Counter((e['node_id'], e['planned_platform']) for e in current['events'])
        for idx,wait,platform,shift,grid in attempts():
            trial = [dict(r) for r in rows]
            for r in trial:
                if len(r['pool']) > 1:
                    r['planned_platform'] = min(
                        r['pool'], key=lambda p: (used_platforms[r['node_id'], p], r['pool'].index(p))
                    )
            if platform:
                trial[idx]['planned_platform'] = platform
            if wait:
                trial[idx]['extra'] = wait
            allocate_slack(trial, slack - wait, shift)
            compact(trial)
            for phase in (grid if current['events'] else [grid[0]]):
                if branches and any(min((phase-p)%interval,(p-phase)%interval) < min_gap for p in tried_phases):
                    continue
                events,arcs = materialize(trial,phase,line,T,current['clear_s'])
                if wait:
                    for e in events[idx::len(rows)]:
                        fast = next((x for x in current['events'] if x['node_id']==e['node_id']
                            and x['next_node']==e['next_node'] and x['previous']==e['previous']
                            and x['planned_platform']!=e['planned_platform']
                            and (x['planned_dep']-e['planned_arr'])%T < e['planned_dep']-e['planned_arr']),None)
                        if fast:
                            e['yield_to'] = fast['slot_id']
                    if not all(x['yield_to'] for x in events[idx::len(rows)]):
                        continue
                chosen_line = dict(line, phase_s=phase)
                candidate = dict(current,events=current['events']+events,arcs=current['arcs']+arcs,
                                 lines=current['lines']+[chosen_line])
                report = validate(candidate,True)
                if report['valid']:
                    solved = place(depth + 1, candidate)
                    if solved is not None:
                        return solved
                    tried_phases.append(phase)
                    branches += 1
                    if branches >= max_branches:
                        break
            if branches >= max_branches:
                break
        err_msg = f"NO_FEASIBLE_PHASE line={lid} {report['conflicts'][:2]}"
        if last_error[0] is None:
            last_error[0] = err_msg
        if allow_partial:
            skipped = dict(current, excluded_lines=current['excluded_lines'] + [dict(line_id=lid, reason=err_msg)])
            return place(depth + 1, skipped)
        return None

    base_events = [dict(e, _locked=True) for e in (opt.get('base_events') or [])]
    initial = dict(plan, events=list(base_events))
    solved = place(0, initial)
    if solved is None or not solved['lines']:
        raise ValueError(last_error[0] or 'NO_FEASIBLE_PHASE')
    plan = solved
    if not base_events:
        tighten(plan,opt.get('phases',{}))
    combined_validation = validate(plan)
    if not combined_validation['valid']:
        raise ValueError(str(combined_validation))
    if base_events:
        plan['events'] = [e for e in plan['events'] if not e.get('_locked')]
        plan['locked_plans'] = list(opt.get('locked_plans') or [])
    plan['validation'] = validate(plan)
    if not plan['validation']['valid']:
        raise ValueError(str(plan['validation']))
    stations = {}
    for e in plan['events']:
        n = e['node_id']
        station = stations.setdefault(str(n),StationPlan(**net.stations[n],events=[],period_s=T,
            epoch_game_time_s=plan['epoch_game_time_s'],platforms=[],neighbors=[]))
        station['events'].append(e)
        station['neighbors'] = sorted(set(station['neighbors']+[e['previous'],e['next_node']]))
        station['platforms'] = sorted(set(station['platforms']+e['pool']))
    for station in stations.values():
        station['events'].sort(key=lambda e:e['planned_arr']%T)
    plan['stations'] = stations
    plan['inferred_sections'] = sum(e['section']['provenance']=='INFERRED' for e in plan['events'])
    return plan
