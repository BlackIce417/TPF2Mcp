"""Plan publication and controlled multi-layer timetable lifecycle."""
import atexit
import threading
from tpf2_mcp.algorithms.timetable.planner import build
from tpf2_mcp.algorithms.timetable.network import key
from tpf2_mcp.repositories.timetable import CalibrationProfile, Store, normalize_plan_name
from tpf2_mcp.services.line_routes import export_train_routes
from tpf2_mcp.common import dispatch_log


class TimetableService:
    def __init__(self, world, trains, stops, root=None, exporter=export_train_routes):
        self.world, self.trains, self.stops = world, trains, stops
        self.root, self.exporter = root, exporter
        self.runtimes = {}
        self.lock = threading.RLock()
        self.history = {}
        atexit.register(self.close)

    @property
    def runtime(self):
        return self.runtimes.get('default')

    @runtime.setter
    def runtime(self, value):
        if value is None:
            self.runtimes.pop('default', None)
        else:
            self.runtimes['default'] = value

    def close(self, plan_name=None):
        if plan_name is not None:
            rt = self.runtimes.get(plan_name)
            if rt:
                rt.stop()
            return
        for rt in list(self.runtimes.values()):
            rt.stop()

    def call(self, name, args):
        from tpf2_mcp.mcp.timetable_mcp import SPECS, WRITES, check
        check(args, SPECS[name][1])
        plan_name = normalize_plan_name(args.get('plan_name'))
        with self.lock:
            dry = args.get('dry_run', True)
            cid = args.get('command_id')
            if name in WRITES and not dry:
                if args.get('confirmation') != name.upper() + ':' + cid:
                    raise ValueError('CONFIRMATION_REQUIRED')
                if cid in self.history:
                    old, result = self.history[cid]
                    if old != (name, args):
                        raise ValueError('COMMAND_ID_CONFLICT')
                    return dict(result, replayed=True)
            if name == 'get_dispatcher_status':
                if args.get('plan_name') is None and len(self.runtimes) > 1:
                    plans = {k: rt.status() for k, rt in sorted(self.runtimes.items())}
                    any_running = any(p.get('status') == 'RUNNING' for p in plans.values())
                    return dict(status='RUNNING' if any_running else 'STOPPED', plans=plans)
                rt = self.runtimes.get(plan_name)
                return rt.status() if rt else dict(status='STOPPED', plan_name=plan_name)
            if name == 'stop_station_dispatchers':
                rt = self.runtimes.get(plan_name)
                if rt and rt.live and dry:
                    return dict(status='PREVIEW', plan_name=plan_name, owned=rt.status()['owned_hold'])
                if not dry:
                    self.audit(name, args)
                self.close(plan_name)
                result = rt.status() if rt else dict(status='STOPPED', plan_name=plan_name)
            else:
                result = self.process(name, args, dry, plan_name)
            if name in WRITES and not dry:
                self.history[cid] = ((name, args), result)
            return result

    def audit(self, name, args):
        dispatch_log.submitted(
            command_id=args['command_id'],
            target={'operation': name, 'plan_name': normalize_plan_name(args.get('plan_name'))},
            parameters={k: v for k, v in args.items() if k not in ('confirmation', 'reason')},
            reason=args['reason'],
        )

    def process(self, name, args, dry, plan_name='default'):
        top = self.world.get_full_network_topology()
        store = Store(top, self.root, plan_name=plan_name)
        active = store.read()
        rt = self.runtimes.get(plan_name)
        running = bool(rt and rt.running)
        if running and rt.store.base != store.base:
            raise RuntimeError('SESSION_CHANGED')
        if running:
            active['profile'] = rt.profile_snapshot()
        profile = CalibrationProfile(active.get('profile'))
        if name == 'get_timetable_calibration':
            return dict(
                plan_name=plan_name,
                statistics=profile.summary(),
                effective=profile.effective(),
                overrides=profile.data['overrides'],
            )
        if name == 'build_periodic_timetable':
            if running:
                raise ValueError('STOP_DISPATCHERS_BEFORE_REBUILD')
            snap = self.trains.snapshot()
            if any(top[k] != snap[k] for k in ('session_id', 'topology_id')):
                raise ValueError('SNAPSHOT_MISMATCH')
            opts = dict(args)
            opts.setdefault('epoch_game_time_s', snap['sample_time_us'] / 1e6)
            routes = []
            samples = {}
            if opts.get('use_section_times'):
                world = self.world._read_current('state.json')
                if world['metadata']['session_id'] != top['session_id']:
                    raise ValueError('SNAPSHOT_MISMATCH')
                samples = {v['entity_id']: v.get('raw_sectionTimes') or [] for v in world.get('vehicles', [])}
            for lid in args['line_ids']:
                route = self.exporter(self.world, lid)
                route['line']['section_samples'] = [samples[v] for v in route['line']['vehicle_ids'] if v in samples]
                if str(lid) in opts.get('section_paths', {}):
                    route['line']['section_paths'] = opts['section_paths'][str(lid)]
                members = [x for x in snap['trains'] if x['line_id'] == lid]
                speeds = [x['speed']['technical_max_kmh'] for x in members if x['speed'].get('technical_max_kmh')]
                freight = members and all((x.get('load') or {}).get('freight_capacity', 0) > 0 for x in members)
                explicit_speed = args.get('speeds', {}).get(str(lid))
                route['line'].update(
                    max_speed_kmh=explicit_speed if explicit_speed is not None else min(speeds, default=160),
                    priority_speed_kmh=explicit_speed if explicit_speed is not None else max(speeds, default=160),
                    vehicle_class=args.get('classes', {}).get(str(lid), 'freight' if freight else 'passenger'),
                )
                routes.append(route)
            locked_names = list(opts.get('locked_plan_names') or [])
            if locked_names:
                target_epoch = float(opts['epoch_game_time_s'])
                target_period = int(opts.get('period_s', 3600))
                locked_events = []
                for lname in locked_names:
                    norm_name = normalize_plan_name(lname)
                    if norm_name == plan_name:
                        continue
                    l_store = Store(top, self.root, plan_name=norm_name)
                    l_active = l_store.read()
                    l_plan = l_active.get('plan')
                    if not l_plan:
                        raise ValueError(f'LOCKED_PLAN_NOT_FOUND:{norm_name}')
                    if any(l_plan.get(k) != top[k] for k in ('session_id', 'topology_id')):
                        raise ValueError(f'LOCKED_PLAN_SNAPSHOT_MISMATCH:{norm_name}')
                    l_period = int(l_plan.get('period_s') or target_period)
                    if l_period != target_period:
                        raise ValueError(f'LOCKED_PLAN_PERIOD_MISMATCH:{norm_name}:{l_period}!={target_period}')
                    shift = float(l_plan.get('epoch_game_time_s') or 0.0) - target_epoch
                    for ev in l_plan.get('events') or []:
                        shifted = dict(ev)
                        shifted['planned_arr'] = float(ev['planned_arr']) + shift
                        shifted['planned_dep'] = float(ev['planned_dep']) + shift
                        locked_events.append(shifted)
                opts['base_events'] = locked_events
                opts['locked_plans'] = locked_names
            plan = build(top, routes, opts, profile.effective())
            plan['plan_name'] = plan_name
            self.world.assert_session(top['session_id'])
            store.write(dict(options=opts, routes=routes, profile=profile.data, plan=plan))
            return plan
        if not active:
            raise ValueError('NO_ACTIVE_PLAN')
        plan = active['plan']
        if name == 'get_timetable_plan':
            return dict(plan, plan_name=plan_name, available_plans=store.list_plans())
        if name == 'get_station_dispatch_plan':
            if str(args['node_id']) not in plan['stations']:
                raise ValueError('STATION_NOT_IN_PLAN')
            return plan['stations'][str(args['node_id'])]
        if not dry:
            hb = self.stops.client.heartbeat()
            if hb.get('allow_write_operations') is not True or hb['session_id'] != plan['session_id']:
                raise RuntimeError('WRITE_DISABLED_OR_SESSION_CHANGED')
        if name == 'start_station_dispatchers':
            from .station_dispatch import Runtime
            if running:
                raise ValueError('ALREADY_RUNNING')
            # Prevent two concurrent named plans from controlling the same line_id.
            target_lines = {l['line_id'] for l in plan['lines']}
            for other_name, other_rt in self.runtimes.items():
                if other_name != plan_name and other_rt.running:
                    overlap = target_lines & {l['line_id'] for l in other_rt.plan['lines']}
                    if overlap:
                        raise ValueError(f'LINE_ALREADY_CONTROLLED_BY:{other_name}:{sorted(overlap)}')
            runtime = Runtime(self, store, active, top, args)
            if not dry:
                self.audit(name, args)
            runtime.start()
            self.runtimes[plan_name] = runtime
            return runtime.status()
        if args.get('apply_measured') and not profile.data['samples']:
            raise ValueError('NO_MEASUREMENTS')
        if not args.get('changes') and not args.get('apply_measured'):
            raise ValueError('EMPTY_CALIBRATION')
        valid = {e['run_key'] for e in plan['events']}
        valid.update(
            key(e['node_id'], e['direction'], e['mode'], e['vehicle_class'], m)
            for e in plan['events']
            for m in ('entry', 'exit', 'release')
        )
        for c in args.get('changes', []):
            k = key(c['location'], c['direction'], c['stop_or_pass'], c['vehicle_class'], c['metric'])
            if k not in valid or (c['metric'] == 'run' and not c['seconds']):
                raise ValueError('INVALID_CALIBRATION_KEY ' + k)
            profile.data['overrides'][k] = c['seconds']
        updated = build(top, active['routes'], active['options'], profile.effective())
        updated['plan_name'] = plan_name
        result = dict(
            plan_name=plan_name,
            status='PREVIEW' if dry else 'REFRESHED',
            validation=updated['validation'],
            effective=profile.effective(),
        )
        if not dry:
            self.world.assert_session(top['session_id'])
            self.audit(name, args)
            new = dict(active, plan=updated, profile=profile.data)
            if running:
                rt.refresh(new)
            else:
                store.write(new)
        return result
