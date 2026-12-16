"""Offline periodic event graph, with fleet counts taken from a world snapshot.

No vehicle is assigned to a trip. Circulation arcs reserve anonymous vehicles;
the period on an arc is explicit, so vehicles never reset at the chart boundary.
The small difference-constraint solver uses only the Python standard library.
"""
from __future__ import annotations
import argparse
import json
import math
import random
import statistics
from collections import Counter, defaultdict
from pathlib import Path
from timetable import load_topology, extract_station_topology, WUXIAO_STATION_IDS

LINE_NAMES = ('汉口-孝感东', '孝感东-花湖机场', '孝感东-乌龙泉东')
PERIOD = 7200
GAP = 45  # illustrative trajectory separation, NOT a verified signalling headway


def build_profiles(state, topology):
    if state.get('metadata', {}).get('session_id') != topology.get('session_id'):
        raise ValueError('World snapshot and topology belong to different sessions')
    graph = extract_station_topology(topology)
    order = list(WUXIAO_STATION_IDS)
    km = {order[0]: 0.0}
    lengths = {(e.from_station_id, e.to_station_id): e.length_m for e in graph.edges}
    for a, b in zip(order, order[1:]):
        km[b] = km[a] + lengths[a, b] / 1000
    names = {s['entity_id']: s.get('name', str(s['entity_id'])) for s in state['stations']}
    profiles = []
    for name in LINE_NAMES:
        matches = [line for line in state['lines'] if line['name'] == name]
        if len(matches) != 1:
            raise ValueError(f'Line name is absent or ambiguous: {name}')
        line = matches[0]
        vehicles = [v for v in state['vehicles'] if v.get('line_id') == line['entity_id']]
        if not vehicles or len({v['entity_id'] for v in vehicles}) != len(vehicles):
            raise ValueError(f'Invalid fleet for {name}')
        raw = line['raw_stops']
        starts = [i for i, stop in enumerate(raw) if stop['station_id'] == order[0]
                  and raw[(i + 1) % len(raw)]['station_id'] in order[1:]]
        if len(starts) != 1:
            raise ValueError(f'Cannot uniquely orient corridor for {name}')
        indices = [(starts[0] + i) % len(raw) for i in range(len(raw))]
        stops = []
        for i in indices:
            samples = []
            for v in vehicles:
                array = v.get('raw_sectionTimes', [])
                value = array[i] if i < len(array) else None
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0:
                    samples.append(value)
            if not samples:
                raise ValueError(f'No sectionTimes for {name}, raw stop {i}')
            median = statistics.median(samples)
            sid = raw[i]['station_id']
            is_turn = raw[(i - 1) % len(raw)]['station_id'] == raw[(i + 1) % len(raw)]['station_id']
            policy_min = raw[i].get('policy', {}).get('min_waiting_time', 0)
            dwell = max(60 if is_turn else 20, math.ceil(policy_min))
            stops.append(dict(station_id=sid, station_name=names[sid], km=km.get(sid),
                              raw_stop_index=i, run_s=math.ceil(median - 1e-4),
                              median_section_time_s=median, valid_samples=len(samples),
                              sample_range_s=[min(samples), max(samples)], dwell_s=dwell,
                              terminal_id=raw[i].get('terminal_id')))
        peak = next(i for i, s in enumerate(stops) if s['station_id'] == order[-1])
        home = next((i for i in range(peak + 1, len(stops)) if stops[i]['station_id'] == order[0]), len(stops))
        # Add the next outbound-origin call for the closing segment, without losing its dwell.
        extended = stops + [dict(stops[0])]
        templates = []
        for left, right in ((0, peak), (peak, home)):
            calls = []
            clock = 0
            for j in range(left, right + 1):
                stop = extended[j]
                if stop['station_id'] not in km:
                    raise ValueError('Unexpected off-corridor stop inside corridor traversal')
                arrival = clock
                departure = arrival + (stop['dwell_s'] if left < j < right else 0)
                calls.append(dict(stop, arrival_s=arrival, departure_s=departure))
                if j < right:
                    clock = departure + stop['run_s']
            if any((b['km'] - a['km']) * (1 if left == 0 else -1) <= 0 for a, b in zip(calls, calls[1:])):
                raise ValueError('Corridor traversal is not monotone')
            templates.append(calls)
        # Ready to depart Hankou again: inbound arrival + whole off-corridor loop + origin dwell.
        external_ready = sum(s['run_s'] + s['dwell_s'] for s in stops[home:]) + stops[0]['dwell_s']
        base = sum(s['run_s'] + s['dwell_s'] for s in stops)
        profiles.append(dict(name=name, line_id=line['entity_id'], fleet_size=len(vehicles),
                             fleet_source=[dict(entity_id=v['entity_id'], display_name=v.get('display_name') or v['name'],
                                                valid_section_count=sum(isinstance(t, (int, float)) and t > 0 for t in v.get('raw_sectionTimes', [])))
                                           for v in vehicles],
                             stops=stops, peak_index=peak, home_index=home, templates=templates,
                             base_rotation_s=base, external_ready_s=external_ready,
                             outbound_s=templates[0][-1]['arrival_s'], inbound_s=templates[1][-1]['arrival_s']))
    return profiles, [dict(station_id=sid, name=names[sid], km=km[sid]) for sid in order], graph.warnings


def passage_intervals(calls, points):
    """Earliest/latest passage at each station coordinate, including intermediate dwell."""
    result = []
    for point in points:
        times = []
        for a, b in zip(calls, calls[1:]):
            if min(a['km'], b['km']) - 1e-8 <= point <= max(a['km'], b['km']) + 1e-8:
                ratio = (point - a['km']) / (b['km'] - a['km'])
                times.append(a['departure_s'] + ratio * (b['arrival_s'] - a['departure_s']))
        if not times:
            raise ValueError('Missing passage checkpoint')
        result.append((min(times), max(times)))
    return result


def separation(first, second, gap):
    return math.ceil(max(a[1] + gap - b[0] for a, b in zip(first, second)) - 1e-7)


def solve_bounds(size, arcs):
    """Solve x[v] >= x[u]+weight. Positive cycles mean infeasible; x[0] is the origin."""
    values = [0] * size
    for _ in range(size):
        changed = False
        for u, v, weight in arcs:
            candidate = values[u] + weight
            if candidate > values[v]:
                values[v] = candidate
                changed = True
        if not changed:
            return [x - values[0] for x in values]
    return None


def schedule(profiles, stations, period=PERIOD, gap=GAP, attempts=1200):
    """Try deterministic phased orders; solve exact integer difference constraints.

    A 10% fleet-time reserve sets the demonstration service count, not a claim of
    maximum capacity. Each line's n-th trip connects to its (n+fleet_size)-th trip.
    Departures can move up to 150s around the proposed evenly spaced times.
    No additional package or unconstrained optimisation is needed.
    """
    counts = [math.floor(.9 * p['fleet_size'] * period / p['base_rotation_s']) for p in profiles]
    if any(k < p['fleet_size'] for k, p in zip(counts, profiles)):
        raise ValueError('This demonstration requires at least one rotation per vehicle per period')
    points = [s['km'] for s in stations]
    samples = [[passage_intervals(t, points) for t in p['templates']] for p in profiles]
    jobs = [(si, j) for si, k in enumerate(counts) for j in range(k)]
    out = {job: 1 + 2 * i for i, job in enumerate(jobs)}
    ret = {job: 2 + 2 * i for i, job in enumerate(jobs)}
    rng = random.Random(20261127)
    best = None
    for attempt in range(attempts):
        phases = [0] + [rng.randrange(max(1, period // counts[si])) for si in range(1, len(profiles))]
        targets = {job: round(phases[job[0]] + job[1] * period / counts[job[0]]) for job in jobs}
        ordered = sorted(jobs, key=lambda job: (targets[job], job))
        if ordered[0] != (0, 0):
            continue
        arcs = []
        for job in jobs:
            si, j = job
            p = profiles[si]
            arcs.extend([(0, out[job], max(0, targets[job] - 150)),
                         (out[job], 0, -min(period - 1, targets[job] + 150)),
                         (out[job], ret[job], p['outbound_s'] + p['stops'][p['peak_index']]['dwell_s'])])
            nxt = (si, (j + p['fleet_size']) % counts[si])
            offset = (j + p['fleet_size']) // counts[si]
            arcs.append((ret[job], out[nxt], p['inbound_s'] + p['external_ready_s'] - offset * period))
        arcs.append((out[0, 0], 0, 0))  # outbound at phase zero, and again at period
        for i, a in enumerate(ordered):
            b = ordered[(i + 1) % len(ordered)]
            shift = period if i == len(ordered) - 1 else 0
            for direction, variables in ((0, out), (1, ret)):
                arcs.append((variables[a], variables[b], separation(samples[a[0]][direction], samples[b[0]][direction], gap) - shift))
        values = solve_bounds(1 + 2 * len(jobs), arcs)
        if values is None:
            continue
        score = sum(abs(values[out[job]] - targets[job]) for job in jobs)
        if best is None or score < best[0]:
            best = (score, values, arcs, ordered, attempt)
        if score == 0:
            break
    if best is None:
        raise ValueError(f'No feasible order found in {attempts} attempts for counts {counts}; do not publish a broken cycle')
    score, values, arcs, ordered, found_at = best
    assert all(values[v] >= values[u] + w for u, v, w in arcs)
    rotations = []
    for si, j in jobs:
        p = profiles[si]
        nxt = (si, (j + p['fleet_size']) % counts[si])
        offset = (j + p['fleet_size']) // counts[si]
        departure, returning = values[out[si, j]], values[ret[si, j]]
        next_start = values[out[nxt]] + offset * period
        rotations.append(dict(id=f'L{si+1}-R{j+1:02}', service=si, index=j,
                              departure_s=departure, return_departure_s=returning,
                              hankou_return_s=returning+p['inbound_s'],
                              next_rotation_id=f'L{si+1}-R{nxt[1]+1:02}', next_period_offset=offset,
                              next_departure_s=next_start, rotation_s=next_start-departure,
                              xiaogan_dwell_s=returning-departure-p['outbound_s'],
                              hankou_dwell_s=next_start-returning-p['inbound_s']-p['external_ready_s']+p['stops'][0]['dwell_s']))
    return rotations, dict(service_counts=counts, candidate_orders_checked=attempt+1,
                          selected_candidate=found_at, objective_deviation_s=score,
                          method='fixed-order periodic difference constraints', phase_jitter_bound_s=150,
                          minimum_same_direction_gap_s=gap)


def compile_graph(profiles, rotations, period):
    nodes, edges, adjacency = {}, [], defaultdict(list)
    def event(key, service, stop, kind, time):
        nodes[key] = dict(id=key, service=service, station_id=stop['station_id'],
                          station_name=stop['station_name'], raw_stop_index=stop['raw_stop_index'],
                          terminal_id=stop.get('terminal_id'), kind=kind, time_s=time,
                          phase_s=time % period, period_offset=time // period)
        return key
    def arc(source, target, kind, duration, minimum, offset=0):
        key = f'E{len(edges)+1}'
        edges.append(dict(id=key, source=source, target=target, kind=kind, duration_s=duration,
                          minimum_s=minimum, target_period_offset=offset))
        adjacency[source].append(key)
    for r in rotations:
        p = profiles[r['service']]
        clock = r['departure_s']
        stops = p['stops'] + [p['stops'][0]]
        previous_departure = event(r['id']+':0:D',r['service'],stops[0],'DEPARTURE',clock)
        for i in range(1,len(stops)):
            clock += stops[i-1]['run_s']
            arrival = event(f"{r['id']}:{i}:A",r['service'],stops[i],'ARRIVAL',clock)
            arc(previous_departure,arrival,'RUN',stops[i-1]['run_s'],stops[i-1]['run_s'])
            if i == len(stops)-1:
                arc(arrival,r['next_rotation_id']+':0:D','CIRCULATION',r['next_departure_s']-clock,
                    stops[0]['dwell_s'],r['next_period_offset'])
            else:
                dwell = r['xiaogan_dwell_s'] if i == p['peak_index'] else stops[i]['dwell_s']
                clock += dwell
                departure = event(f"{r['id']}:{i}:D",r['service'],stops[i],'DEPARTURE',clock)
                arc(arrival,departure,'TURNAROUND' if i==p['peak_index'] or stops[i]['dwell_s']>=60 else 'DWELL',dwell,stops[i]['dwell_s'])
                previous_departure = departure
    return dict(nodes=nodes, edges=edges, adjacency=dict(adjacency))


def verify(profiles, stations, rotations, graph, period, gap):
    """Independent expanded timeline audit, including the 120-minute seam."""
    nodes = graph['nodes']
    for edge in graph['edges']:
        a,b = nodes[edge['source']],nodes[edge['target']]
        actual = b['time_s'] + edge['target_period_offset']*period - a['time_s']
        if actual != edge['duration_s'] or actual < edge['minimum_s']:
            raise AssertionError(('Broken event edge',edge))
    trip_samples = [[],[]]
    for r in rotations:
        for direction,start in enumerate((r['departure_s'],r['return_departure_s'])):
            base = passage_intervals(profiles[r['service']]['templates'][direction],[s['km'] for s in stations])
            for q in range(-2,4):
                trip_samples[direction].append((start+q*period,r['id'],[(a+start+q*period,b+start+q*period) for a,b in base]))
    minimum = math.inf
    for trips in trip_samples:
        trips.sort()
        for a,b in zip(trips,trips[1:]):
            if 0 <= b[0] < 2*period:
                actual = min(y[0]-x[1] for x,y in zip(a[2],b[2]))
                if actual < gap-1e-6:
                    raise AssertionError(('Trajectory conflict',a[1],b[1],actual))
                minimum=min(minimum,actual)
    balances=[]
    occupancy_edges=[e for e in graph['edges'] if e['kind']!='RUN']
    for si,p in enumerate(profiles):
        rows=[r for r in rotations if r['service']==si]
        if sum(r['rotation_s'] for r in rows) != p['fleet_size']*period:
            raise AssertionError('Fleet time is not conserved')
        if Counter(r['next_rotation_id'] for r in rows) != Counter(r['id'] for r in rows):
            raise AssertionError('Circulation does not form a permutation')
        # Anonymous circulation cycles must have positive winding numbers adding to fleet count.
        lookup={r['id']:r for r in rows}; unseen=set(lookup); winds=[]
        while unseen:
            current=next(iter(unseen)); total=0
            while current in unseen:
                unseen.remove(current);r=lookup[current];total+=r['next_period_offset'];current=r['next_rotation_id']
            if total<=0:raise AssertionError('Zero-period circulation cycle')
            winds.append(total)
        if sum(winds)!=p['fleet_size']:raise AssertionError('Wrong circulation fleet')
        def station_stock(t):
            stock=Counter()
            for e in occupancy_edges:
                a=nodes[e['source']]
                if a['service']!=si:continue
                for q in range(-3,4):
                    begin=a['time_s']+q*period
                    if begin<=t<begin+e['duration_s']:stock[a['station_name']]+=1
            return dict(sorted(stock.items()))
        def active(t):
            return sum(r['departure_s']+q*period<=t<r['next_departure_s']+q*period for r in rows for q in range(-3,4))
        for t in sorted({0,period,2*period} | {r['departure_s']+q*period for r in rows for q in (0,1)}):
            if active(t)!=p['fleet_size']:raise AssertionError('Active fleet changed at a dispatch event')
        if station_stock(0)!=station_stock(period):raise AssertionError('Station stock does not close')
        balances.append(dict(line=p['name'],fleet_size=p['fleet_size'],rotation_count=len(rows),
                             circulation_winding_numbers=winds,stock_at_zero=station_stock(0),stock_at_period=station_stock(period),
                             active_at_zero=active(0),active_at_period=active(period)))
    if not any(r['departure_s']==0 for r in rotations):raise AssertionError('Missing departure at cycle zero')
    return dict(passed=True,minimum_same_direction_gap_s=minimum,fleet_balances=balances,
                graph_edges_checked=len(graph['edges']),next_cycle_hankou_departure_s=period,
                scope='Piecewise-linear same-direction trajectories and anonymous full-route circulation only')


def build_plan(state, topology, period=PERIOD):
    profiles,stations,warnings=build_profiles(state,topology)
    rotations,search=schedule(profiles,stations,period)
    graph=compile_graph(profiles,rotations,period)
    validation=verify(profiles,stations,rotations,graph,period,GAP)
    return dict(schema_version=1,status='OFFLINE_PERIODIC_DEMONSTRATION',applied_to_game=False,
                period_s=period,time_unit='SIMULATION_SECONDS',source_session=state['metadata']['session_id'],
                snapshot_timestamp=state['timestamp'],topology_id=topology.get('topology_id'),
                profiles=profiles,stations=stations,rotations=rotations,event_graph=graph,
                search=search,validation=validation,warnings=warnings,
                assumptions=['sectionTimes: positive per-leg median across assigned vehicles, rounded to seconds; zero is missing.',
                             'Observed running time already includes throat travel; no duplicate throat allowance.',
                             'Dwell: 20s intermediate, 60s at route turnbacks, at least existing minimum; extra holding at endpoints.',
                             'Service count=floor(0.9*fleet_size*period/base_rotation); heuristic reserve, not maximum throughput.',
                             'Vehicle identities are provenance only. Circulation arcs use anonymous resources; initial positions are not matched.',
                             'Interpolated pass times between timed stops are estimates; block, platform and opposing throat conflicts are unverified.',
                             'Fleet is assumed interchangeable within each line; one zero-record vehicle borrows line timing statistics.',
                             'Airport-named line actually turns at Ezhou East in this snapshot.',
                             'Saved topology has disputed Hankou/Houhu boundaries; distances are schematic, timings come from sectionTimes.'])


def main():
    root=Path(__file__).resolve().parents[5]
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot',type=Path,default=root/'diagnostics/wuxiao-fleet-periodic/source-snapshot.json')
    parser.add_argument('--output',type=Path,default=root/'diagnostics/wuxiao-fleet-periodic')
    args=parser.parse_args()
    plan=build_plan(json.loads(args.snapshot.read_text(encoding='utf-8')),load_topology())
    args.output.mkdir(parents=True,exist_ok=True)
    (args.output/'timetable.json').write_text(json.dumps(plan,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')
    print(json.dumps(dict(validation=plan['validation'],search=plan['search'],
                         lines=[dict(name=p['name'],fleet=p['fleet_size'],base_s=p['base_rotation_s']) for p in plan['profiles']]),ensure_ascii=False,indent=2))
    from plot_periodic_schedule import render,write_report
    render(plan,args.output);write_report(plan,args.output)


if __name__=='__main__':main()
