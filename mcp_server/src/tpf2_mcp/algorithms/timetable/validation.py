"""Independent two-period resource sweep, including windows crossing phase zero."""
from collections import Counter, defaultdict
from typing import TypedDict
from math import ceil


class ValidationReport(TypedDict):
    valid: bool
    conflicts: list


def validate(plan, quick=False):
    T = plan['period_s']
    events = plan['events']
    slots = {e['slot_id']:e for e in events}
    errors = []
    pools = defaultdict(list)
    totals, wraps, visits = Counter(), Counter(), Counter()
    def fail(rule, resource, a, b=None):
        errors.append(dict(rule=rule, resource=str(resource), slot=a['slot_id'],
                           other=b and b['slot_id']))
    for arc in plan['arcs']:
        a,b = slots[arc['source']],slots[arc['target']]
        offset = arc['target_period_offset']
        run = arc['kind'] in ('RUN','EXTERNAL_RUN')
        duration = (b['planned_arr']-a['planned_dep'] if run else
                    b['planned_dep']-a['planned_arr']) + T*offset
        if (offset<0 or (run and duration!=a['run_s']) or duration != arc['duration_s'] or duration < max(0,arc['minimum_s'])
                or duration < (a['minimum_run'] if run else a['min_dwell'])
                or a['line_id'] != b['line_id'] or (run and a['next_node'] != b['node_id'])
                or (not run and a != b)):
            fail('ARC',arc['kind'],a,b)
        visits[a['slot_id'],run] += 1
        visits[b['slot_id'],'in' if run else 'dwell'] += 1
        totals[a['line_id']] += duration
        wraps[a['line_id']] += offset
    for line in plan['lines']:
        lid = line['line_id']
        if totals[lid] != T*line['fleet'] or wraps[lid] != line['fleet']:
            errors.append(dict(rule='CIRCULATION',resource=lid))
    turning = {e['line_id'] for e in events if e['event_kind']=='TURNAROUND'}
    for e in events:
        a,d,n = e['planned_arr'],e['planned_dep'],e['node_id']
        if not e.get('_locked'):
            if any(visits[e['slot_id'],k]!=1 for k in (True,False,'in','dwell')):
                fail('FLOW',e['node_id'],e)
            if 'buffer_ratio' in plan:
                pure = e['minimum_run'] - e['exit'] - e['next_entry']
                if e['buffer_s'] != ceil(pure * plan['buffer_ratio']) or e['run_s'] != e['minimum_run'] + e['buffer_s']:
                    fail('RUN_BUFFER', n, e)
                slack = e.get('turnaround_slack_s', 0)
                anchor = e['line_id'] not in turning and e['slot_id'].endswith('.0')
                if slack < 0 or (slack and not anchor and e['event_kind'] != 'TURNAROUND'):
                    fail('TURNAROUND_SLACK', n, e)
                wait = e.get('extra', 0)
                if (wait and not e.get('yield_to')) or d-a != e['min_dwell']+e['dwell_buffer']+slack+wait:
                    fail('DWELL_ALLOCATION', n, e)
            if d-a < e['min_dwell'] or (e['event_kind']=='PASS' and d!=a):
                fail('DWELL',n,e)
            if e.get('yield_to'):
                fast = slots.get(e['yield_to'])
                if (not e['can_pass'] or e['mode']!='STOP' or not fast or fast['node_id']!=n
                        or fast['planned_platform']==e['planned_platform']
                        or (fast['planned_dep']-a)%T>=d-a):
                    fail('ILLEGAL_YIELD',n,e,fast)
            if e['planned_platform'] not in e['pool']:
                fail('PLATFORM_POOL',n,e)
        def window(resource,start,end):
            for cycle in (0,1):
                t = start%T + cycle*T
                pools[resource].append((t,t+end-start,e))
        window(('PLATFORM',n,e['planned_platform']),a-e['entry'],d+e['exit']+plan['clear_s'])
        for port,t in ((e['in_port'],a-e['entry']),(e['out_port'],d+e['exit'])):
            window(('THROAT',n,port),t,t+plan['throat_s'])
        window(('TRACK',n,e['next_node']),d+e['exit'],d+e['run_s']-e['next_entry'])
        if e['previous']!=e['next_node'] and not e['can_pass']:
            window(('ORDER',e['previous'],n,e['next_node']),a,d)
    for resource, rows in pools.items():
        rows.sort(key=lambda r:r[0])
        for (s,t,a),(u,v,b) in zip(rows,rows[1:]):
            if a.get('_locked') and b.get('_locked'):
                continue
            if resource[0]=='TRACK':
                conflict = u-s < a['section']['gap'] or v-t < a['section']['gap']
            elif resource[0]=='ORDER':
                conflict = v<t
            else:
                conflict = u<t
            if conflict:
                fail(resource[0],resource[1:],a,b)
                if quick:
                    return ValidationReport(valid=False,conflicts=errors)
    return ValidationReport(valid=not errors, conflicts=errors)
