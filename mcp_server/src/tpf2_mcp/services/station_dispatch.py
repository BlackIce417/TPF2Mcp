"""Station-scoped rolling timetable dispatcher. No raw game writes."""
import copy
import threading
import time
from uuid import uuid4
from tpf2_mcp.algorithms.timetable.network import key
from tpf2_mcp.repositories.timetable import CalibrationProfile
from tpf2_mcp.common import dispatch_log

HOLD = 'hold_train_at_station'
RELEASE = 'release_train_from_hold'


class VehicleControlRegistry:
    """Process-wide vehicle control ownership registry across concurrent plans."""
    def __init__(self):
        self._lock = threading.Lock()
        self._owners = {}

    def owner(self, vehicle_id):
        with self._lock:
            return self._owners.get(vehicle_id)

    def claim(self, vehicle_id, plan_name):
        with self._lock:
            cur = self._owners.get(vehicle_id)
            if cur is not None and cur != plan_name:
                return False
            self._owners[vehicle_id] = plan_name
            return True

    def release(self, vehicle_id, plan_name):
        with self._lock:
            if self._owners.get(vehicle_id) == plan_name:
                del self._owners[vehicle_id]

    def clear_plan(self, plan_name):
        with self._lock:
            for vid in [v for v, p in self._owners.items() if p == plan_name]:
                del self._owners[vid]


CONTROL_REGISTRY = VehicleControlRegistry()


def metric(event, name):
    return key(event['node_id'],event['direction'],event['mode'],event['vehicle_class'],name)


class StationDispatcher:
    def __init__(self, plan):
        self.plan = plan
        self.claims = {}
        self.visits = {}
        self.cleared = {}
        self.occupants = {}

    def claim(self, train, now, index, expected=None):
        T = self.plan['period_s']
        epoch = self.plan['epoch_game_time_s']
        options = []
        for e in self.plan['events']:
            if e['line_id']!=train['line_id'] or e['stop_index']!=index:
                continue
            base = epoch+e['planned_dep']
            cycle = round((now+e['min_dwell']-base)/T)
            if expected and expected[0]==e['slot_id'] and expected not in self.claims:
                cycle = expected[1]
                due = base+cycle*T
                self.claims[expected] = due
                return dict(event=e,due=due,arrival=now,cycle=cycle)
            while (e['slot_id'],cycle) in self.claims:
                cycle += 1
            due = base+cycle*T
            options.append((abs(due-now-e['min_dwell']),due,e['slot_id'],cycle,e))
        if not options:
            return None
        _,due,sid,cycle,e = min(options)
        self.claims[sid,cycle] = due
        return dict(event=e,due=due,arrival=now,cycle=cycle)

    def report(self):
        allocated = {str(k):v['event']['planned_platform'] for k,v in self.visits.items() if 'event' in v}
        real_platforms = [p for p in self.plan['platforms'] if p != 'MAIN']
        managed = [k for k in self.occupants if k in self.visits]
        available = max(0, len(real_platforms) - len(managed)) if real_platforms else None
        return dict(occupants=self.occupants,planned_platforms=allocated,actual_platforms='UNKNOWN',
                    available=available,
                    visits={str(k):v.get('slot') for k,v in self.visits.items()},
                    claims=[dict(slot_id=s,cycle=c,due=t) for (s,c),t in self.claims.items()])


class Runtime:
    def __init__(self, service, store, active, top, args):
        self.service,self.store,self.active = service,store,active
        self.live = not args.get('dry_run',True)
        self.smooth = args.get('smooth',False)
        self.plan_name = getattr(store, 'plan_name', 'default')
        self.control_scope = args.get('control_scope','hub_only')
        self.deadband_s = float(args.get('deadband_s',0))
        self.sync_policies = bool(args.get('sync_stop_policies',False))
        self.load_mode_override = args.get('load_mode')
        self.yield_freight = bool(args.get('yield_freight',False))
        self.freight_yield_window_s = float(args.get('freight_yield_window_s',45))
        self.freight_holds = {}
        self.synced_policies = []
        self.lock = threading.RLock()
        self.done = threading.Event()
        self.thread = None
        self.error = None
        self.running = False
        self.last = None
        self.last_seq = None
        self.seq_wall = 0
        self.owned = {}
        self.limits = {}
        self.departures = {}
        self.expected = {}
        self.links = {a['source']:a for a in active['plan']['arcs'] if a['kind'] in ('RUN','EXTERNAL_RUN')}
        self.slots = {e['slot_id']:e for e in active['plan']['events']}
        self.leads = {}
        self.decisions = []
        self.control_conflicts = {}
        self.last_save = 0
        self._profile_version = 0
        self._saved_profile_version = 0
        self._checkpoint_dirty = True
        self.plan = active['plan']
        self.profile = CalibrationProfile(active['profile'])
        stations = self.plan['stations']
        nodes = args.get('node_ids',list(map(int,stations)))
        if any(str(n) not in stations for n in nodes):
            raise ValueError('UNKNOWN_STATION')
        self.stations = {n:StationDispatcher(stations[str(n)]) for n in nodes}
        self.members = {v:l['line_id'] for l in self.plan['lines'] for v in l['vehicle_ids']}
        if self.live and any(l['fleet']!=l['available'] for l in self.plan['lines']):
            raise ValueError('FLEET_MISMATCH')

    def profile_snapshot(self):
        with self.lock:
            return copy.deepcopy(self.profile.data)

    def refresh(self, active):
        with self.lock:
            plan = active['plan']
            updated = {e['slot_id']:e for e in plan['events']}
            if any((l['count'],l['fleet'])!=(r['count'],r['fleet']) for l,r in zip(plan['lines'],self.plan['lines'])):
                raise ValueError('RESTART_REQUIRED_FOR_NEW_CIRCULATION')
            active['profile']['samples'] = self.profile.data['samples']
            self.store.write(active)
            self.active,self.plan = active,plan
            self.slots = updated
            self.profile = CalibrationProfile(active['profile'])
            for n,station in self.stations.items():
                station.plan = plan['stations'][str(n)]
                for visit in station.visits.values():
                    if visit.get('slot') and 'cycle' in visit:
                        e = updated[visit['slot']]
                        visit.update(event=e,due=plan['epoch_game_time_s']+e['planned_dep']+
                                     visit['cycle']*plan['period_s'])

    def start(self):
        try:
            if self.live:
                for line in self.plan['lines']:
                    observed = self.service.exporter(self.service.world,line['line_id'])
                    original = next(r for r in self.active['routes'] if r['line']['line_id']==line['line_id'])
                    if (observed['session_id']!=self.plan['session_id'] or observed['topology_id']!=self.plan['topology_id']
                            or observed['line']['stops']!=original['line']['stops']
                            or set(observed['line']['vehicle_ids'])!=set(line['vehicle_ids'])):
                        raise RuntimeError('LINE_PLAN_CHANGED')
            if self.sync_policies:
                self.sync_line_stop_policies()
            self.tick()
        except Exception:
            self.cleanup()
            raise
        self.running = True
        self.thread = threading.Thread(target=self.loop,daemon=True,name='station-dispatch')
        try:
            self.thread.start()
        except Exception:
            self.cleanup()
            raise

    def loop(self):
        interval = 0.2
        next_at = time.monotonic() + interval
        try:
            while not self.done.is_set():
                wait_s = next_at - time.monotonic()
                if wait_s > 0 and self.done.wait(wait_s):
                    break
                self.tick()
                now_m = time.monotonic()
                next_at += interval
                if next_at < now_m:
                    # Skip missed slots without accumulating backlog.
                    next_at = now_m + interval
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.cleanup()

    def stop(self):
        self.done.set()
        if self.thread:
            self.thread.join()
        elif self.owned or self.limits:
            self.cleanup()

    def status(self):
        with self.lock:
            return dict(status='RUNNING' if self.running else 'STOPPED',error=self.error,
                plan_name=self.plan_name,
                dry_run=not self.live,control_scope=self.control_scope,deadband_s=self.deadband_s,
                yield_freight=self.yield_freight,yielded_freight=list(self.freight_holds),
                synced_policies=list(self.synced_policies),
                game_time_s=self.last,owned_hold=list(self.owned),
                speed_limits=list(self.limits),release_leads=self.leads.copy(),
                control_conflicts=dict(self.control_conflicts),
                stations={str(n):s.report() for n,s in self.stations.items()},
                announcements=[dict(vehicle_id=vid,next_node=e['next_node'],departed_at=when,
                    expected_entry=when+e['run_s']-e['exit']-e['next_entry'])
                    for vid,(e,when) in self.departures.items()],recent=self.decisions[-20:])

    def sync_line_stop_policies(self):
        seen = {}
        for e in self.plan['events']:
            if e['stop_index'] is None:
                continue
            k = (e['line_id'], e['stop_index'])
            if k in seen:
                continue
            seen[k] = e
        results = []
        for (lid, idx), e in sorted(seen.items()):
            current = e.get('policy') or {}
            mode = self.load_mode_override or current.get('load_mode') or 'LOAD_IF_AVAILABLE'
            minimum = int(e['min_dwell'])
            if e['event_kind'] == 'TURNAROUND':
                maximum = max(minimum + int(e['dwell_buffer']) + int(e.get('turnaround_slack_s', 0)) + 30, 180)
            else:
                maximum = max(minimum + int(e['dwell_buffer']) + 15, minimum + 15)
            changed = (
                current.get('load_mode') != mode
                or current.get('min_waiting_time_seconds') != minimum
                or current.get('max_waiting_time_seconds') != maximum
            )
            entry = dict(line_id=lid, stop_index=idx, node_id=e['node_id'], event_kind=e['event_kind'],
                         load_mode=mode, min_waiting_time_seconds=minimum, max_waiting_time_seconds=maximum,
                         changed=changed, status='UNCHANGED' if not changed else ('PREVIEW' if not self.live else 'PENDING'))
            if changed and self.live:
                cid = 'tt-pol-' + uuid4().hex[:16]
                res = self.service.stops.call('set_line_stop_policy', dict(
                    command_id=cid,
                    reason=f"运行图静态停站策略打底：{e['event_kind']} min={minimum}s max={maximum}s",
                    dry_run=False,
                    confirmation='SET_LINE_STOP_POLICY:' + cid,
                    line_id=lid,
                    stop_index=idx,
                    load_mode=mode,
                    min_waiting_time_seconds=minimum,
                    max_waiting_time_seconds=maximum,
                ))
                entry['status'] = res.get('status')
                if res.get('status') != 'POSTCONDITION_VERIFIED':
                    raise RuntimeError(f"POLICY_SYNC_FAILED:{lid}:{idx}:{res.get('status')}")
            results.append(entry)
        self.synced_policies = results

    def control_state(self, train):
        reply = self.service.stops.client.call('get_control_state',{'vehicle_id':train['vehicle_id']},
                                               expected_session=self.plan['session_id'])
        v = reply['vehicle']
        if (reply.get('session_id')!=self.plan['session_id'] or not 0<=time.time()-reply['observed_at']<=3
                or v['name']!=train['display_name'] or v['line_id']!=train['line_id'] or v['carrier']!=1):
            raise RuntimeError('STALE_OR_CHANGED_VEHICLE')
        return v

    def command(self, name, train, reason, **extra):
        vid = train['vehicle_id']
        cid = 'tt-'+uuid4().hex
        self.decisions = self.decisions[-49:]+[dict(tool=name,display_name=train['display_name'],
                                                  reason=reason,game_time_s=self.last)]
        if not self.live:
            return
        with dispatch_log.capture(name,cid) as log:
            try:
                hb = self.service.stops.client.heartbeat()
                if hb['session_id']!=self.plan['session_id'] or hb.get('allow_write_operations') is not True:
                    raise RuntimeError('WRITE_DISABLED_OR_SESSION_CHANGED')
                if name in (HOLD, 'set_train_speed_limit') and not CONTROL_REGISTRY.claim(vid, self.plan_name):
                    owner = CONTROL_REGISTRY.owner(vid)
                    raise RuntimeError(f'VEHICLE_OWNED_BY_OTHER_PLAN:{owner}')
                if name=='set_train_speed_limit':
                    result = self.service.trains.set_speed_limit(command_id=cid,display_name=train['display_name'],
                        confirmation='APPLY_SPEED_LIMIT:'+cid,lookahead_edges=1,expires_in_seconds=5,
                        reason=reason,**extra)
                    self.limits[vid] = (cid,train)
                    self._checkpoint_dirty = True
                elif name=='cancel_train_speed_limit':
                    original = self.limits[vid][0]
                    result = self.service.trains.cancel_speed_limit(command_id=original,confirmation='CANCEL_SPEED_LIMIT:'+original)
                    del self.limits[vid]
                    if vid not in self.owned:
                        CONTROL_REGISTRY.release(vid, self.plan_name)
                    self._checkpoint_dirty = True
                else:
                    if name == RELEASE and CONTROL_REGISTRY.owner(vid) not in (None, self.plan_name):
                        raise RuntimeError(f'VEHICLE_OWNED_BY_OTHER_PLAN:{CONTROL_REGISTRY.owner(vid)}')
                    state = self.control_state(train)
                    if name==HOLD and (state['raw_state']!=2 or state['stop_index']!=extra.pop('index')
                            or (vid not in self.owned and state.get('raw_autoDeparture') is not True)):
                        if vid not in self.owned:
                            CONTROL_REGISTRY.release(vid, self.plan_name)
                        raise RuntimeError('STOP_CHANGED_OR_ALREADY_HELD')
                    result = self.service.stops.call(name,dict(command_id=cid,reason=reason,vehicle_id=vid,
                        display_name=train['display_name'],dry_run=False,confirmation=name.upper()+':'+cid,**extra))
                    if name==HOLD and result['status']!='REJECTED':
                        self.owned[vid] = train
                        self._checkpoint_dirty = True
                    elif name==HOLD and vid not in self.owned:
                        CONTROL_REGISTRY.release(vid, self.plan_name)
                    if result['status']!='POSTCONDITION_VERIFIED':
                        raise RuntimeError('UNVERIFIED_'+name)
                    if name==RELEASE:
                        self.owned.pop(vid,None)
                        if vid not in self.limits:
                            CONTROL_REGISTRY.release(vid, self.plan_name)
                        self._checkpoint_dirty = True
                dispatch_log.complete(log,{'result':{'structuredContent':result}})
            except Exception as exc:
                dispatch_log.complete(log,error=str(exc))
                raise

    def cleanup(self):
        with self.lock:
            for name,items in [(RELEASE,list(self.owned.values())),
                               ('cancel_train_speed_limit',[v for _,v in self.limits.values()])]:
                for train in items:
                    try:
                        self.command(name,train,'运行图停止，撤销本实例控制')
                    except Exception as exc:
                        self.error = f'{self.error or ""} cleanup: {exc}'
            self.freight_holds.clear()
            CONTROL_REGISTRY.clear_plan(self.plan_name)
            self.running = False
            self._checkpoint_dirty = True
        self.save(force=True)

    def save(self, force=False):
        with self.lock:
            write_cal = self._profile_version != self._saved_profile_version
            write_ckpt = force or self._checkpoint_dirty or write_cal
            if not write_ckpt and not write_cal:
                self.last_save = time.monotonic()
                return
            ckpt_payload = self.status() if write_ckpt else None
            cal_payload = copy.deepcopy(self.profile.data) if write_cal else None
            cal_ver = self._profile_version
            self._checkpoint_dirty = False
            self.last_save = time.monotonic()
        # Perform atomic disk writes outside self.lock; never rewrite static active.json here.
        if ckpt_payload is not None:
            self.store.write(ckpt_payload, 'checkpoint')
        if cal_payload is not None:
            self.store.write(cal_payload, 'calibration')
            with self.lock:
                self._saved_profile_version = cal_ver

    def sample(self,k,seconds):
        if 0<seconds<=86400:
            self.profile.observe(dict(key=k,seconds=seconds,game_time_s=self.last))
            self._profile_version += 1

    def renew_watchdogs(self, by_id, wall):
        """Renew active 60s holds on monotonic clock even when sample_sequence has not advanced."""
        for s in self.stations.values():
            for vid, v in list(s.visits.items()):
                if vid not in self.owned or v.get('skip') or 'released' in v or 'event' not in v:
                    continue
                if wall - v.get('renew', -1e9) >= 20:
                    train = by_id.get(vid)
                    if train is None or train['state'] != 2:
                        continue
                    try:
                        self.command(HOLD, train, '看门狗续期保持扣停', index=v['event']['stop_index'], max_hold_seconds=60)
                        v['renew'] = wall
                    except RuntimeError as exc:
                        if 'STOP_CHANGED_OR_ALREADY_HELD' in str(exc) or 'VEHICLE_OWNED_BY_OTHER_PLAN' in str(exc):
                            v['skip'] = True
                            self.control_conflicts[vid] = str(exc)
                        else:
                            raise
        for vid, rec in list(self.freight_holds.items()):
            if vid in self.owned and wall - rec['renew'] >= 20:
                train = by_id.get(vid, rec['train'])
                try:
                    self.command(HOLD, train, '货让客看门狗续期', index=rec['stop_index'], max_hold_seconds=60)
                    rec['renew'] = wall
                except Exception:
                    self.freight_holds.pop(vid, None)

    def _fetch_frame(self):
        fn = getattr(self.service.trains, 'snapshot_for_dispatch', None)
        if callable(fn) and type(self.service.trains).__name__ != 'Mock':
            return fn()
        return self.service.trains.snapshot()

    def tick(self):
        frame = self._fetch_frame()
        now_m = time.monotonic()
        seq_changed = self.last_seq != frame['sample_sequence']
        if seq_changed:
            self.last_seq, self.seq_wall = frame['sample_sequence'], now_m
        if now_m - self.seq_wall > 3:
            raise RuntimeError('STALE_TRAIN_FRAME')
        age = frame['telemetry']['route_window_age_seconds']
        if (age is None or not 0<=age<=3 or not 0<=time.time()-frame['observed_at']<=3
                or any(frame[k]!=self.plan[k] for k in ('session_id','topology_id'))):
            raise RuntimeError('STALE_OR_CHANGED_WORLD')
        need_save = False
        with self.lock:
            if seq_changed:
                if self.live and any(len(t['dispatch']['occupied_station_ids'])>1 for t in frame['trains']
                                     if t['vehicle_id'] in self.members):
                    raise RuntimeError('AMBIGUOUS_STATION')
                self.advance(frame['trains'], frame['sample_time_us']/1e6, now_m)
                self._checkpoint_dirty = True
            else:
                by_id = {t['vehicle_id']: t for t in frame['trains']}
                self.renew_watchdogs(by_id, now_m)
            need_save = (now_m - self.last_save >= 30)
        if need_save:
            self.save()

    def advance(self,trains,now,wall):
        if self.last is not None and now<self.last:
            raise RuntimeError('CLOCK_REWOUND')
        self.last = now
        by_id = {t['vehicle_id']:t for t in trains}
        if any(v not in by_id or by_id[v]['line_id']!=line for v,line in self.members.items()):
            raise RuntimeError('FLEET_CHANGED')
        for n,s in self.stations.items():
            s.occupants = {v:t['display_name'] for v,t in by_id.items() if n in t['dispatch']['occupied_station_ids']}
            s.claims = {k:d for k,d in s.claims.items() if d>=now-self.plan['period_s']}
            for vid in list(s.visits):
                if vid not in s.occupants and (by_id[vid]['dispatch'].get('center_section_id') is not None or by_id[vid]['dispatch']['occupied_station_ids']):
                    self.leave(s,vid,now)
        for n,s in self.stations.items():
            for vid in s.occupants:
                if vid in self.members:
                    self.visit(s,by_id[vid],now,wall)
        if self.yield_freight:
            self.coordinate_freight_yield(by_id, now, wall)

    def coordinate_freight_yield(self, by_id, now, wall):
        # Identify stations where a higher-priority scheduled passenger train is approaching or passing.
        approaching = {}
        for vid, (e, departed_at) in self.departures.items():
            if e.get('vehicle_class') == 'freight':
                continue
            expected_entry = departed_at + e['run_s'] - e['exit'] - e['next_entry']
            if -15 <= expected_entry - now <= self.freight_yield_window_s:
                t = by_id.get(vid)
                approaching.setdefault(e['next_node'], t['display_name'] if t else str(vid))
        for n, s in self.stations.items():
            for vid in s.occupants:
                if vid in self.members and by_id[vid]['state'] == 1:
                    approaching.setdefault(n, by_id[vid]['display_name'])

        active_freight = set()
        for vid, t in by_id.items():
            if vid in self.members:
                continue
            load = t.get('load') or {}
            if not (load.get('freight_capacity', 0) > 0 and load.get('passenger_capacity', 0) == 0):
                continue
            occ_nodes = [n for n in t['dispatch'].get('occupied_station_ids', []) if n in self.stations]
            target_pax = next((approaching[n] for n in occ_nodes if n in approaching), None)
            if target_pax and t['state'] == 2 and abs(t['speed'].get('current_kmh') or 0) <= 0.5:
                active_freight.add(vid)
                rec = self.freight_holds.get(vid)
                try:
                    if rec is None:
                        state = self.control_state(t) if self.live else {'raw_state': 2, 'raw_autoDeparture': True, 'stop_index': 0}
                        if state.get('raw_state') != 2 or state.get('raw_autoDeparture') is not True:
                            continue
                        rec = {'stop_index': state['stop_index'], 'renew': -1e9, 'train': t}
                        self.freight_holds[vid] = rec
                    if wall - rec['renew'] >= 20:
                        self.command(HOLD, t, f'货让客：待避高优先级客运列车 {target_pax}', index=rec['stop_index'], max_hold_seconds=60)
                        rec['renew'] = wall
                        rec['train'] = t
                except Exception:
                    self.freight_holds.pop(vid, None)
        for vid in list(self.freight_holds):
            if vid not in active_freight:
                rec = self.freight_holds.pop(vid)
                if vid in self.owned or not self.live:
                    try:
                        self.command(RELEASE, by_id.get(vid, rec['train']), '货让客结束：高优先级客运列车已通过')
                    except Exception:
                        pass

    def leave(self,s,vid,now):
        v = s.visits.pop(vid)
        if vid in self.owned:
            self.command(RELEASE,self.owned[vid],'列车离站，清理扣停')
        if vid in self.limits:
            self.command('cancel_train_speed_limit',self.limits[vid][1],'取消限速命令')
        if v.get('slot'):
            e = v['event']
            if e['mode']=='PASS':
                # Only the joint traversal can be measured without a platform timestamp.
                self.sample(metric(e,'through'),now-v['entered'])
            s.cleared[v['slot']] = now
            if 'departed' in v:
                self.sample(metric(e,'exit'),now-v['departed'])
            self.departures[vid] = (e,now)
            if 'cycle' in v:
                link = self.links[e['slot_id']]
                self.expected[vid] = (link['target'],v['cycle']+link['target_period_offset'])

    def visit(self,s,train,now,wall):
        vid = train['vehicle_id']
        n = s.plan['node_id']
        if vid not in s.visits:
            prev,when = self.departures.pop(vid,(None,None))
            if prev and prev['next_node']==n:
                self.sample(prev['run_key'],now-when)
            s.visits[vid] = dict(entered=now,previous=prev and prev['node_id'])
        v = s.visits[vid]
        speed = train['speed'].get('current_kmh')
        if speed is None:
            raise RuntimeError('SPEED_UNAVAILABLE')
        if train['state']!=2:
            if 'arrival' in v and 'departed' not in v:
                v['departed'] = now
                if 'released' in v and self.live:
                    lag = now-v['released']
                    if 0<=lag<=10:
                        k = metric(v['event'],'release')
                        self.leads[k] = .7*self.leads.get(k,2)+.3*lag
                        self.sample(k,lag)
            if 'arrival' not in v and not v.get('slot'):
                matches = [e for e in s.plan['events'] if e['line_id']==train['line_id'] and
                    e['mode']=='PASS' and e['previous']==v['previous']]
                if matches:
                    T = self.plan['period_s']
                    e = min(matches,key=lambda x:abs((now-self.plan['epoch_game_time_s']-x['planned_arr']+T/2)%T-T/2))
                    expected = self.expected.pop(vid,None)
                    cycle = round((now-self.plan['epoch_game_time_s']-e['planned_arr'])/T)
                    if expected:
                        e = next((x for x in matches if x['slot_id']==expected[0]),e)
                        if e['slot_id']==expected[0]:
                            cycle = expected[1]
                    v.update(slot=e['slot_id'],event=e,cycle=cycle)
                ports = {e['in_port'] for e in s.plan['events'] if e['line_id']==train['line_id']
                         and e['previous']==v['previous']}
                blocked = next((label for other,label in s.occupants.items() if other!=vid and
                    s.visits.get(other,{}).get('event',{}).get('in_port') in ports and len(ports)==1),None)
                if (self.smooth and blocked and not v.get('limited') and train['speed']['current_kmh']>30
                        and len(train['dispatch']['occupied_station_ids'])==1):
                    self.command('set_train_speed_limit',train,dict(kind='WAIT_ENTRY_SIGNAL',waiting_for_train=blocked),
                                 speed_kmh=round(train['speed']['current_kmh']*.85,1))
                    v['limited'] = True
            return
        if v.get('skip') or 'released' in v or abs(train['speed']['current_kmh'])>.5:
            return
        if 'arrival' not in v:
            state = self.control_state(train)
            if state['raw_state']!=2 or state.get('raw_autoDeparture') is not True:
                v['skip'] = True
                return
            claim = s.claim(train,now,state['stop_index'],self.expected.pop(vid,None))
            if not claim:
                v['skip'] = True
                return
            v.update(claim,slot=claim['event']['slot_id'])
            self.sample(metric(v['event'],'entry'),now-v['entered'])
        e = v['event']
        lead_key = metric(e,'release')
        lead = self.profile.data['overrides'].get(lead_key,self.leads.get(lead_key,2))
        due = max(v['arrival']+e['min_dwell'],v['due']-min(10,lead))
        next_slot = self.links.get(e['slot_id'], {}).get('target')
        next_event = self.slots.get(next_slot)
        neighbor = self.stations.get(e['next_node']) if (next_event and next_event['mode'] == 'STOP') else None
        neighbor_available = neighbor.report()['available'] if neighbor else None
        blocked = neighbor_available == 0
        waiting = e['yield_to'] and s.cleared.get(e['yield_to'],-1)<v['arrival']
        is_hub = e['event_kind'] == 'TURNAROUND' or e['slot_id'].endswith('.0')
        if self.control_scope == 'hub_only' and not is_hub:
            schedule_hold = False
        elif vid in self.owned or ('renew' in v and not self.live):
            schedule_hold = now < due
        else:
            schedule_hold = (due - now) > self.deadband_s
        if schedule_hold or blocked or waiting:
            if wall-v.get('renew',-1e9)>=20:
                reason = '待避 '+e['yield_to'] if waiting else ('邻站接车股道不足' if blocked else '按图等待发车')
                try:
                    self.command(HOLD,train,reason,index=e['stop_index'],max_hold_seconds=60)
                    v['renew'] = wall
                    self.control_conflicts.pop(vid, None)
                except RuntimeError as exc:
                    if 'STOP_CHANGED_OR_ALREADY_HELD' in str(exc) or 'VEHICLE_OWNED_BY_OTHER_PLAN' in str(exc):
                        v['skip'] = True
                        self.control_conflicts[vid] = str(exc)
                    else:
                        raise
        else:
            if vid in self.owned or ('renew' in v and not self.live):
                self.command(RELEASE,train,'已到发车点且待避条件解除')
                v['released'] = now
