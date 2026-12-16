"""Compact fixed resource orders with periodic difference constraints."""
from collections import defaultdict


def tighten(plan, fixed):
    # One phase variable per line preserves exact headways, vehicle links and dwell.
    T = plan['period_s']
    offsets, resources = {}, defaultdict(list)
    orders = defaultdict(list)
    for line in plan['lines']:
        lid = line['line_id']
        offsets[lid] = 0 if str(lid) in fixed else -line['phase_s']
    for e in plan['events']:
        lid,n = e['line_id'],e['node_id']
        a,d = e['planned_arr']-e['entry'],e['planned_dep']+e['exit']
        def reserve(k,start,width):
            resources[k].append((start%T,lid,width))
        reserve(('p',n,e['planned_platform']),a,d-a+plan['clear_s'])
        reserve(('i',n,e['in_port']),a,plan['throat_s'])
        reserve(('i',n,e['out_port']),d,plan['throat_s'])
        track = (n,e['next_node'])
        reserve(('start',track),d,e['section']['gap'])
        reserve(('end',track),e['planned_dep']+e['run_s']-e['next_entry'],e['section']['gap'])
        if e['previous'] != e['next_node'] and not e['can_pass']:
            orders[e['previous'], n, e['next_node']].append(
                (e['planned_arr'] % T, lid, e['planned_dep'] - e['planned_arr']))
        if e['yield_to']:
            offsets[lid] = 0
            offsets[int(e['yield_to'].split('.')[0])] = 0
    constraints = []
    for rows in resources.values():
        rows.sort()
        for i,(start,lid,width) in enumerate(rows):
            after,other,_ = rows[(i+1)%len(rows)]
            if i==len(rows)-1:
                after += T
            constraints.append((lid,other,start+width-after))
    # Preserve both arrival and departure order at stations without passing tracks.
    for rows in orders.values():
        rows.sort(key=lambda row: row[0])
        for i, (start, lid, dwell) in enumerate(rows):
            after, other, following = rows[(i + 1) % len(rows)]
            gap = after - start + (T if i + 1 == len(rows) else 0)
            constraints.append((lid, other, max(min(1, gap), dwell - following) - gap))
    for _ in range(len(offsets)):
        changed = False
        for u,v,w in constraints:
            if offsets[u]+w>offsets[v]:
                offsets[v] = offsets[u]+w
                changed = True
        if not changed:
            break
    if any(offsets[u]+w>offsets[v] for u,v,w in constraints) or any(v>0 for v in offsets.values()):
        raise ValueError('INFEASIBLE_PERIODIC_BOUNDS')
    for e in plan['events']:
        e['planned_arr'] += offsets[e['line_id']]
        e['planned_dep'] += offsets[e['line_id']]
    for line in plan['lines']:
        line['phase_s'] += offsets[line['line_id']]
    plan['difference_constraints'] = len(constraints)
