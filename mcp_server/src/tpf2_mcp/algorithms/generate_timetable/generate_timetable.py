"""Compile periodic trips and vehicle duties from an offline timing proposal.

No transport, wall-clock time, or game writes. One canonical set of stop times
feeds trip instances, circulation tables and charts. Source platforms are copied
without changing the user's existing line configuration.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import asdict
import hashlib
import json
import math

from .models import StopCall, Rotation, Duty, Trip, VehicleAssignment


class TimetableError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise TimetableError(message)


def number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def unique(rows, key):
    result = {}
    for row in rows:
        require(row[key] not in result, f'DUPLICATE_{key}: {row[key]}')
        result[row[key]] = row
    return result


def exactly_one(rows, description):
    require(len(rows) == 1, f'AMBIGUOUS_OR_MISSING_{description}')
    return rows[0]


def compile_plan(proposal: dict, snapshot: dict) -> dict:
    session = snapshot.get('metadata', {}).get('session_id')
    require(bool(session) and session == proposal.get('source_session'), 'SOURCE_SESSION_MISMATCH')
    period = proposal['period_seconds']
    require(number(period) and period > 0, 'INVALID_PERIOD')
    rotations, duties, trips, assignments = [], [], [], []
    for service in proposal['services']:
        line = exactly_one([s for s in snapshot['lines'] if s['name'] == service['name']], 'LINE_NAME')
        rid = f"L{line['entity_id']}"
        fleet = [exactly_one([v for v in snapshot['vehicles']
                             if (v.get('display_name') or v.get('name')) == name
                             and v.get('line_id') == line['entity_id']], 'TRAIN_NAME')
                 for name in service['fleet']]
        duration, headway = service['cycle_s'], service['headway_s']
        require(fleet and number(duration) and duration > 0, 'INVALID_ROTATION')
        require(number(headway) and headway > 0, 'INVALID_HEADWAY')
        require(math.isclose(duration, headway * len(fleet)), 'FLEET_HEADWAY_MISMATCH')
        require(math.isclose(period / duration, round(period / duration)), 'NONREPEATING_VEHICLE_CYCLE')
        require(0 <= service['phase_s'] < headway, 'PHASE_OUTSIDE_HEADWAY')
        calls = []
        for event in service['events']:
            seq = event['sequence_index']
            require(isinstance(seq, int) and 0 <= seq < len(line['raw_stops']), 'INVALID_STOP_INDEX')
            raw = line['raw_stops'][seq]
            require(raw['station_id'] == event['station_id'], 'SOURCE_STOP_MISMATCH')
            calls.append(StopCall(seq, event['station_id'], event['station'],
                                  event['arrival_s'], event['departure_s'], event['km'],
                                  raw['station_index'], raw['terminal_id'],
                                  deepcopy(raw.get('alternative_terminals', [])),
                                  deepcopy(raw.get('policy', {}))))
        require(len(calls) == len(line['raw_stops']) + 1, 'INCOMPLETE_FULL_LINE_ROTATION')
        require(len({c.sequence_index for c in calls[:-1]}) == len(line['raw_stops']), 'MISSING_LINE_STOP')
        rotations.append(asdict(Rotation(rid, line['entity_id'], line['name'], service['color'], duration, calls)))
        # Consecutive corridor legs with the same direction form one passenger trip.
        spans = []
        first, last, direction = None, None, None
        for i, (a, b) in enumerate(zip(calls, calls[1:])):
            sign = None
            if a.distance_km is not None and b.distance_km is not None:
                delta = b.distance_km - a.distance_km
                if abs(delta) > 1e-9:
                    sign = 'OUTBOUND' if delta > 0 else 'INBOUND'
            if sign is None or sign != direction:
                if first is not None:
                    spans.append((first, last, direction))
                first, last, direction = None, None, sign
            if sign is not None:
                if first is None:
                    first = i
                last = i + 1
        if first is not None:
            spans.append((first, last, direction))
        require(len(spans) == 2 and {s[2] for s in spans} == {'OUTBOUND', 'INBOUND'},
                'EXPECTED_ONE_CORRIDOR_ROUND_TRIP_PER_ROTATION')
        service_duties = []
        for slot in range(round(period / headway)):
            duty_id = f'{rid}-D{slot+1:03}'
            duties.append(asdict(Duty(duty_id, rid, service['phase_s'] + slot * headway)))
            vehicle = fleet[slot % len(fleet)]
            service_duties.append((duty_id, vehicle))
            for a, b, direction in spans:
                suffix = 'O' if direction == 'OUTBOUND' else 'I'
                trips.append(asdict(Trip(f'{rid}-{suffix}{slot+1:03}', duty_id, direction, a, b)))
        for slot, (duty_id, vehicle) in enumerate(service_duties):
            next_slot = slot + len(fleet)
            next_duty = service_duties[next_slot % len(service_duties)][0]
            assignments.append(asdict(VehicleAssignment(
                duty_id, vehicle['entity_id'], vehicle.get('display_name') or vehicle['name'],
                next_duty, next_slot // len(service_duties))))
    plan = dict(schema_version=1, status='OFFLINE_DRAFT', applied_to_game=False,
                period_seconds=period, time_unit='SIMULATION_SECONDS', epoch_game_time_s=None,
                source_session=session, source_snapshot_timestamp=snapshot.get('timestamp'),
                rotations=rotations, duties=duties, trips=trips, assignments=assignments,
                stations=deepcopy(proposal['stations']), station_regions=deepcopy(proposal['station_regions']),
                assumptions=deepcopy(proposal.get('assumptions', [])),
                limitations=['Current-position startup transition is not planned.',
                             'Signal blocks, opposing throat conflicts and platform occupancy are not validated.',
                             'Repeated fixed vehicle assignment is the initial strategy; no automatic reassignment.'])
    canonical = json.dumps(plan, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)
    plan['plan_id'] = 'tt-' + hashlib.sha256(canonical.encode()).hexdigest()[:16]
    plan['validation'] = validate_plan(plan)
    return plan


def validate_plan(plan: dict) -> dict:
    period = plan['period_seconds']
    require(number(period) and period > 0, 'INVALID_PERIOD')
    rotations = unique(plan['rotations'], 'rotation_id')
    duties = unique(plan['duties'], 'duty_id')
    unique(plan['trips'], 'trip_id')
    assignments = unique(plan['assignments'], 'duty_id')
    require(duties and set(assignments) == set(duties), 'UNASSIGNED_OR_UNKNOWN_DUTY')
    for rotation in rotations.values():
        calls, duration = rotation['calls'], rotation['duration_s']
        require(number(duration) and duration > 0 and len(calls) >= 3, 'INVALID_ROTATION')
        for call in calls:
            require(all(number(call[k]) for k in ('arrival_s', 'departure_s')), 'INVALID_TIME')
            require(call['arrival_s'] <= call['departure_s'], 'NEGATIVE_DWELL')
            require(call['distance_km'] is None or number(call['distance_km']), 'INVALID_DISTANCE')
        require(calls[0]['departure_s'] == 0 and calls[-1]['departure_s'] == duration, 'ROTATION_TIME_NOT_CLOSED')
        require(all(calls[0][k] == calls[-1][k] for k in ('station_id', 'sequence_index', 'station_index', 'terminal_id')),
                'ROTATION_LOCATION_NOT_CLOSED')
        require(math.isclose(calls[0]['departure_s']-calls[0]['arrival_s'],
                             calls[-1]['departure_s']-calls[-1]['arrival_s']), 'ANCHOR_DWELL_MISMATCH')
        for a, b in zip(calls, calls[1:]):
            require(a['departure_s'] < b['arrival_s'], 'NONPOSITIVE_RUNNING_TIME')
    for duty in duties.values():
        require(duty['rotation_id'] in rotations, 'UNKNOWN_ROTATION')
        require(number(duty['start_s']) and 0 <= duty['start_s'] < period, 'DUTY_START_OUTSIDE_PERIOD')
    coverage = defaultdict(set)
    for trip in plan['trips']:
        require(trip['duty_id'] in duties, 'UNKNOWN_TRIP_DUTY')
        calls = rotations[duties[trip['duty_id']]['rotation_id']]['calls']
        a, b = trip['first_call'], trip['last_call']
        require(type(a) is int and type(b) is int and 0 <= a < b < len(calls), 'INVALID_TRIP_CALLS')
        require(trip['direction'] in ('OUTBOUND', 'INBOUND'), 'INVALID_DIRECTION')
        sign = 1 if trip['direction'] == 'OUTBOUND' else -1
        for i in range(a, b):
            x, y = calls[i]['distance_km'], calls[i+1]['distance_km']
            require(x is not None and y is not None and (y-x)*sign > 0, 'TRIP_DIRECTION_MISMATCH')
            require(i not in coverage[trip['duty_id']], 'DUPLICATE_CORRIDOR_LEG')
            coverage[trip['duty_id']].add(i)
    by_vehicle = defaultdict(list)
    for duty in duties.values():
        r = rotations[duty['rotation_id']]
        expected = {i for i, (a, b) in enumerate(zip(r['calls'], r['calls'][1:]))
                    if a['distance_km'] is not None and b['distance_km'] is not None
                    and a['distance_km'] != b['distance_km']}
        require(coverage[duty['duty_id']] == expected, 'MISSING_CORRIDOR_TRIP')
        by_vehicle[assignments[duty['duty_id']]['vehicle_id']].append(duty)
    links = []
    for vehicle_id, rows in by_vehicle.items():
        rows.sort(key=lambda d: d['start_s'])
        require(len({assignments[d['duty_id']]['display_name'] for d in rows}) == 1, 'VEHICLE_NAME_MISMATCH')
        for i, duty in enumerate(rows):
            nxt = rows[(i+1) % len(rows)]
            delta = int(i == len(rows)-1)
            binding = assignments[duty['duty_id']]
            require(binding['next_duty_id'] == nxt['duty_id'] and binding['next_cycle_delta'] == delta,
                    'INVALID_NEXT_DUTY_LINK')
            current_r, next_r = rotations[duty['rotation_id']], rotations[nxt['rotation_id']]
            ready = duty['start_s'] + current_r['duration_s']
            next_start = nxt['start_s'] + delta * period
            require(next_start >= ready, 'VEHICLE_DUTY_OVERLAP')
            require(current_r['calls'][-1]['station_id'] == next_r['calls'][0]['station_id'], 'VEHICLE_TELEPORT')
            require(current_r['line_id'] == next_r['line_id'], 'UNPLANNED_LINE_CHANGE')
            links.append(dict(duty_id=duty['duty_id'], next_duty_id=nxt['duty_id'],
                              next_cycle_delta=delta, vehicle_id=vehicle_id,
                              ready_s=ready, next_departure_s=next_start, slack_s=next_start-ready))
    return dict(status='PASS', duty_count=len(duties), trip_count=len(plan['trips']),
                vehicle_count=len(by_vehicle), cross_period_links=sum(l['next_cycle_delta'] for l in links),
                circulation_links=links, operational_conflicts='NOT_CHECKED')


def expand_window(plan: dict, start_s: float, end_s: float) -> dict:
    """Expand continuous instances intersecting [start_s, end_s), including carry-in.

    Instance cycle numbers identify the duty's anchor period. A trip's departure
    period may differ (e.g. a return trip departing after the 120-minute seam).
    Complete event times are retained; callers clip only the drawing viewport.
    """
    require(number(start_s) and number(end_s) and start_s < end_s, 'INVALID_WINDOW')
    validate_plan(plan)
    period = plan['period_seconds']
    rotations = unique(plan['rotations'], 'rotation_id')
    assignments = unique(plan['assignments'], 'duty_id')
    trips_by_duty = defaultdict(list)
    for trip in plan['trips']:
        trips_by_duty[trip['duty_id']].append(trip)
    duty_instances, trip_instances = [], []
    for duty in plan['duties']:
        rotation = rotations[duty['rotation_id']]
        binding = assignments[duty['duty_id']]
        duration = rotation['duration_s']
        lower = math.floor((start_s-duty['start_s']-duration)/period)+1
        upper = math.ceil((end_s-duty['start_s'])/period)
        for cycle in range(lower, upper):
            base = cycle*period + duty['start_s']
            instance_id = f"{plan['plan_id']}/{duty['duty_id']}@{cycle}"
            calls = [{**deepcopy(call), 'arrival_s':base+call['arrival_s'],
                      'departure_s':base+call['departure_s']} for call in rotation['calls']]
            common = dict(duty_instance_id=instance_id, duty_id=duty['duty_id'], cycle_number=cycle,
                          line_id=rotation['line_id'], line_name=rotation['line_name'], color=rotation['color'],
                          vehicle_id=binding['vehicle_id'], display_name=binding['display_name'])
            duty_instances.append(dict(**common, start_s=base, end_s=base+duration, calls=calls,
                                       next_duty_instance_id=f"{plan['plan_id']}/{binding['next_duty_id']}@{cycle+binding['next_cycle_delta']}"))
            for trip in trips_by_duty[duty['duty_id']]:
                selected = calls[trip['first_call']:trip['last_call']+1]
                departure, arrival = selected[0]['departure_s'], selected[-1]['arrival_s']
                if departure < end_s and arrival > start_s:
                    trip_instances.append(dict(**common, trip_id=trip['trip_id'],
                                               trip_instance_id=f"{plan['plan_id']}/{trip['trip_id']}@{cycle}",
                                               direction=trip['direction'], departure_s=departure, arrival_s=arrival,
                                               departure_period=math.floor(departure/period),
                                               departure_offset_s=departure % period,
                                               carry_in=departure < start_s,
                                               carries_out=arrival > end_s, calls=selected))
    duty_instances.sort(key=lambda d:(d['start_s'],d['duty_id']))
    trip_instances.sort(key=lambda t:(t['departure_s'],t['trip_id']))
    return dict(plan_id=plan['plan_id'], start_s=start_s, end_s=end_s,
                duties=duty_instances, trips=trip_instances)
