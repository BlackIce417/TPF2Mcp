"""Read-only diagnostic adapters. Do not use the full per-part frame decoder here."""
from __future__ import annotations

import ctypes
import hashlib
import json
import time
from collections import Counter, defaultdict
from dataclasses import replace

from tpf2_mcp.algorithms.passenger_ticketing import ControlledLineIndex, Line, ShadowLedger, Train
from tpf2_mcp.transport import loader_telemetry as bus


POSITIONS = "operational-telemetry-vehicle_positions.json"
RAIL_WAITING = "operational-telemetry-rail_waiting.json"


def _totals(data):
    header = bus.TrainTelemetryFrameHeader.from_buffer_copy(data)
    size = ctypes.sizeof(bus.TrainWrapper)
    if (header.magic != bus.FRAME_MAGIC or header.protocol_version != bus.PROTOCOL_VERSION
            or header.header_size != ctypes.sizeof(header) or header.total_size > len(data)
            or header.trains_offset < header.header_size or header.train_count > 2048
            or header.trains_offset + header.train_count * size > header.parts_offset
            or header.parts_offset > header.total_size):
        raise ValueError("INCOMPATIBLE_TRAIN_FRAME")
    trains = bus._array(data, header.trains_offset, header.train_count, bus.TrainWrapper)
    for t in trains:
        if (t.struct_version != 1 or t.struct_size != size or t.sample_sequence != header.sample_sequence
                or t.sample_time_us != header.sample_time_us or not t.flags & bus.TrainFlags.CARGO_COMPLETE
                or not t.flags & bus.TrainFlags.LOAD_TOTALS_ONLY):
            raise ValueError("INCOMPLETE_TRAIN_TOTALS")
    return header, trains


def _visit_state(loc):
    if loc.get("user_stopped") is True or loc.get("no_path") is True:
        return "STOPPED"
    if loc["raw_state"] == 1:
        return "APPROACHING" if loc.get("approaching_station") else "EN_ROUTE"
    if loc["raw_state"] != 2:
        return "UNKNOWN"
    timer = loc.get("time_until_close_doors")
    if loc.get("doors_open") is False:
        return "CLOSED"
    if (loc.get("doors_open") is True and type(timer) in (int, float)
            and 0 <= timer < float("inf")):
        return "BOARDING"
    return "DOORS_UNVERIFIED"


def from_channels(world, positions, data, session):
    header, rows = _totals(data)
    clock = positions.get("simulation_clock", {})
    if (not session or session != world.get("metadata", {}).get("session_id")
            or positions.get("session_id") != session or positions.get("collector_revision") != "native-v1"
            or type(clock.get("game_time")) is not int
            or clock.get("game_time") != header.sample_time_us // 1000 or header.sample_time_us % 1000
            or positions.get("counts", {}).get("truncated")):
        raise ValueError("INCOHERENT_SNAPSHOT")
    binding = positions.get("frame_binding_version", 1)
    if type(binding) is not int or binding not in (1, 2):
        raise ValueError("UNSUPPORTED_FRAME_BINDING")
    if binding == 2 or "sample_sequence" in positions:
        seq = positions.get("sample_sequence")
        if type(seq) is not int or seq <= 0 or seq != header.sample_sequence:
            raise ValueError("SEQUENCE_MISMATCH")
    locations = {x["entity_id"]: x for x in positions["vehicles"]}
    if len(locations) != len(positions["vehicles"]):
        raise ValueError("DUPLICATE_POSITION")
    trains = []
    for t in rows:
        if not t.flags & bus.TrainFlags.PASSENGER:
            continue
        loc = locations.get(t.entity_id)
        if not loc or (loc.get("line_id"), loc.get("raw_state")) != (t.line_entity_id, t.state):
            raise ValueError("POSITION_MISMATCH")
        edges = None
        if 0 <= t.path_edge_index < t.path_edge_count:
            edges = t.path_edge_count - t.path_edge_index
        if "remaining_path_edges" in loc:
            remaining = loc["remaining_path_edges"]
            if remaining is not None and (type(remaining) is not int or remaining != edges):
                raise ValueError("PATH_INDEX_MISMATCH")
            edges = remaining
        state = _visit_state(loc)
        param = loc.get("current_edge_param")
        if binding != 2 or type(param) not in (int, float) or not 0 <= param <= 1:
            param = None
        trains.append(Train(t.entity_id, t.line_entity_id, t.passenger_capacity,
                            t.passenger_count, loc.get("stop_index"), state,
                            remaining_m=loc.get("remaining_m"), remaining_path_edges=edges,
                            current_edge_id=loc.get("current_edge_id") if binding == 2 else None,
                            current_edge_direction=loc.get("current_edge_direction") if binding == 2 else None,
                            current_edge_param=param,
                            time_until_close_doors=loc.get("time_until_close_doors")
                            if state == "BOARDING" else None))
    return trains, header.sample_sequence, header.sample_time_us / 1e6


def heartbeat_health(session):
    try:
        hb = bus.read_json_channel("heartbeat.json")
    except (ValueError, KeyError, OSError, RuntimeError):
        return {"status": "UNAVAILABLE"}
    if not isinstance(hb, dict):
        return {"status": "UNAVAILABLE"}
    match = hb.get("session_id") == session
    ready = hb.get("bridge_ready") is True
    return {"status": ("OK" if ready else "NOT_READY") if match else "SESSION_MISMATCH",
            "session_match": match, "bridge_ready": ready, "lifecycle": hb.get("lifecycle")}


def _queue_rows(payload, positions, token):
    """The 72-byte v1 header has no session. Bind the exact binary publication too."""
    if not isinstance(payload, dict):
        raise ValueError("QUEUE_MALFORMED")
    if positions.get("frame_binding_version") != 2:
        raise ValueError("QUEUE_WEAK_BINDING")
    expected = {"frame_binding_version": 2, "sample_sequence": positions["sample_sequence"],
                "game_time": positions["simulation_clock"]["game_time"], "cargo_id": 0}
    if (not isinstance(positions.get("session_id"), str)
            or payload.get("session_id") != positions["session_id"]
            or any(type(payload.get(k)) is not int or payload[k] != v for k, v in expected.items())):
        raise ValueError("QUEUE_FRAME_MISMATCH")
    stamp = payload.get("train_token")
    if (not isinstance(stamp, list) or len(stamp) != 3
            or any(type(n) is not int or n <= 0 for n in stamp) or tuple(stamp) != token):
        raise ValueError("QUEUE_BINARY_MISMATCH")
    # Phase 1.8 fixtures used unversioned "waiting". Never guess between
    # two payloads or accept an unknown schema as that legacy layout.
    if "schema_version" in payload or "queues" in payload:
        if (type(payload.get("schema_version")) is not int or payload["schema_version"] != 1
                or "waiting" in payload or "queues" not in payload):
            raise ValueError("QUEUE_SCHEMA_MISMATCH")
        rows = payload["queues"]
    else:
        rows = payload.get("waiting")
    if (payload.get("status") != "COMPLETE" or payload.get("truncated") is not False
            or not isinstance(rows, list) or not rows):
        raise ValueError("QUEUE_INCOMPLETE")
    for row in rows:
        if (not isinstance(row, list) or len(row) != 3
                or any(type(n) is not int or not 0 <= n <= 0x7fffffff for n in row)
                or not row[0]):
            raise ValueError("QUEUE_INVALID_ROW")
    return queue_map(rows)


PERFORMANCE = "native-telemetry-performance.json"


def _performance(raw, positions, token):
    """Never credit missing counters or a previous substep as clean observations."""
    if raw is None:
        return {"rail_waiting_status": "PERFORMANCE_UNAVAILABLE"}
    if not isinstance(raw, dict):
        return {"rail_waiting_status": "PERFORMANCE_INVALID"}
    stamp = raw.get("train_token")
    if (raw.get("session_id") != positions.get("session_id")
            or type(raw.get("sample_sequence")) is not int
            or raw["sample_sequence"] != positions.get("sample_sequence")
            or ("game_time" in raw and (type(raw["game_time"]) is not int
                                        or raw["game_time"] != positions["simulation_clock"]["game_time"]))
            or ("train_token" in raw and (not isinstance(stamp, list) or len(stamp) != 3
                                           or any(type(v) is not int or v <= 0 for v in stamp)
                                           or tuple(stamp) != token))):
        return {"rail_waiting_status": "PERFORMANCE_FRAME_MISMATCH"}
    out = {}
    for field in ("collector_barrier", "thread_observer_status", "rail_waiting_status"):
        if isinstance(raw.get(field), str) and raw[field]:
            out[field] = raw[field]
    out.setdefault("rail_waiting_status", "NOT_INSTRUMENTED")
    for field in ("cross_thread_writes", "engine_step_thread_switches", "rail_waiting_lines",
                  "rail_waiting_stops", "terminal_write_observations", "sim_thread_id"):
        if type(raw.get(field)) is int and raw[field] >= 0:
            out[field] = raw[field]
    ms = raw.get("rail_waiting_ms")
    if type(ms) in (float, int) and 0 <= ms < float("inf"):
        out["rail_waiting_ms"] = ms
    if out.get("cross_thread_writes") or out.get("engine_step_thread_switches"):
        out["rail_waiting_status"] = "THREAD_FUSE_TRIPPED"
    elif out["rail_waiting_status"] == "OK" and (
            raw.get("status") != "OK" or out.get("collector_barrier") != "engine_step_post"
            or out.get("cross_thread_writes") != 0 or out.get("engine_step_thread_switches", 0) != 0
            or out.get("thread_observer_status") != "ACTIVE"
            or "rail_waiting_ms" not in out
            or ("engine_step_thread_switches" in raw and "engine_step_thread_switches" not in out)):
        out["rail_waiting_status"] = "PERFORMANCE_INCOMPLETE"
    return out


def _performance_summary(observations):
    counts = Counter(p.get("rail_waiting_status", "PERFORMANCE_UNAVAILABLE") for p in observations)
    status = next(iter(counts)) if len(counts) == 1 else "MIXED" if counts else "NO_FRAMES"
    result = {"rail_waiting_status": status,
              "rail_waiting_status_counts": dict(counts), "performance_frames": counts["OK"]}
    for key in ("rail_waiting_ms", "cross_thread_writes", "engine_step_thread_switches"):
        values = [p[key] for p in observations if key in p]
        # A partial set cannot certify a zero, but never hide a positive fuse count.
        result[key] = max(values) if values and (len(values) == len(observations)
                                                 or key != "rail_waiting_ms" and max(values) > 0) else None
    return result


def read_live(*, health=None, queues=None, world_cache=None):
    """Bracket only related channels. The heartbeat may come from a legacy GUI VM."""
    required = ("state.json", POSITIONS, bus.CHANNEL_KEY)
    keys = required + (RAIL_WAITING, PERFORMANCE)
    if queues is not None:
        queues.clear()
    for attempt in range(4):
        versions = bus.read_bus_channel_versions(keys)
        if not all(k in versions for k in required):
            raise ValueError("CHANNEL_UNAVAILABLE")
        # Cache only the decoded directory within one monitoring run. The GUI
        # may republish the catalog without changing the simulation session.
        version = versions[keys[0]]
        world = world_cache.get(version) if world_cache is not None else None
        if world is None:
            world = bus.read_json_channel(keys[0])
            if world_cache is not None and bus.read_bus_channel_versions((keys[0],)).get(keys[0]) == version:
                world_cache.clear()
                world_cache[version] = world
        session = world.get("metadata", {}).get("session_id")
        positions = bus.read_json_channel(POSITIONS)
        data = bus._read_bus_payload(bus.CHANNEL_KEY)
        waiting, status = None, "QUEUE_UNAVAILABLE"
        if RAIL_WAITING in versions:
            try:
                payload = bus.read_json_channel(RAIL_WAITING)
            except (ValueError, KeyError, OSError, RuntimeError):
                status = "QUEUE_READ_FAILED"
            else:
                status = "PRESENT"
        raw_perf = None
        if PERFORMANCE in versions:
            try:
                raw_perf = bus.read_json_channel(PERFORMANCE)
            except (ValueError, KeyError, OSError, RuntimeError):
                pass
        if versions != bus.read_bus_channel_versions(keys):
            continue
        try:
            trains, seq, now = from_channels(world, positions, data, session)
            token = getattr(versions[bus.CHANNEL_KEY], "token", None)
            if "train_token" in positions:
                stamp = positions["train_token"]
                if (not isinstance(stamp, list) or len(stamp) != 3
                        or any(type(n) is not int or n <= 0 for n in stamp)
                        or tuple(stamp) != token):
                    raise ValueError("POSITION_BINARY_MISMATCH")
        except ValueError:
            # Native publishes the two buffers successively, not as a transaction.
            if attempt == 3:
                raise
            time.sleep(0.005)
            continue
        if status == "PRESENT":
            try:
                waiting = _queue_rows(payload, positions, token)
                status = "BOUND"
            except ValueError as exc:
                status = str(exc)
                if attempt < 3 and status in ("QUEUE_FRAME_MISMATCH", "QUEUE_BINARY_MISMATCH"):
                    time.sleep(0.005)
                    continue
        perf = _performance(raw_perf, positions, token)
        if "train_token" in positions and perf["rail_waiting_status"] == "OK":
            if ("train_token" not in raw_perf or "game_time" not in raw_perf
                    or not perf.get("rail_waiting_lines") or not perf.get("rail_waiting_stops")):
                perf["rail_waiting_status"] = "PERFORMANCE_INCOMPLETE"
            elif waiting is not None and (
                    len(waiting) != perf["rail_waiting_stops"]
                    or len({line for line, _ in waiting}) != perf["rail_waiting_lines"]):
                perf["rail_waiting_status"] = "QUEUE_COUNT_MISMATCH"
        if PERFORMANCE in versions or "train_token" in positions:
            if perf["rail_waiting_status"] in ("PERFORMANCE_FRAME_MISMATCH", "PERFORMANCE_UNAVAILABLE") and attempt < 3:
                time.sleep(0.005)
                continue
            if waiting is not None and perf["rail_waiting_status"] != "OK":
                waiting, status = None, perf["rail_waiting_status"]
        if queues is not None and waiting is not None:
            queues.update(session_id=session, sample_sequence=seq, game_seconds=now, waiting=waiting)
        if health is not None:
            health.clear()
            health.update(**perf, speedup=positions["simulation_clock"].get("speedup"),
                          heartbeat=heartbeat_health(session), queue_channel=status,
                          frame_binding_version=positions.get("frame_binding_version", 1),
                          binding="SEQUENCE_AND_TIME" if positions.get("frame_binding_version") == 2 else "LEGACY_TIME",
                          generated_at=positions.get("generated_at"), retries=attempt)
        return world, trains, seq, now
    raise ValueError("CHANNELS_CHANGED_DURING_READ")


class RunTracker:
    """Observed circuit numbers, scoped to one continuous diagnostic stream."""

    def __init__(self):
        self.session = None
        self.last_sequence = None
        self.history = {}
        self.discontinuities = 0

    def track(self, index, rows, sequence):
        session = (index.save_id, index.session_id)
        if self.session != session:
            self.session, self.history, self.last_sequence = session, {}, None
            self.discontinuities = 0
        if self.last_sequence is not None and sequence <= self.last_sequence:
            raise ValueError("NON_MONOTONIC_SAMPLE")
        history, result = {}, []
        for t in rows:
            line = index.lines.get(t.line_id)
            if not line or type(t.stop) is not int or not 0 <= t.stop < len(line.groups):
                result.append(t)
                continue
            key = (t.vehicle_id, t.line_id, line.revision)
            prev = self.history.get(key)
            run = 0
            if prev:
                run = prev.run_seq
                if t.stop != prev.stop:
                    if (prev.stop + 1) % len(line.groups) != t.stop:
                        self.discontinuities += 1
                        run += 1  # start a fresh observation, do not infer missed circuits
                    elif t.stop == 0:
                        run += 1
            tracked = replace(t, run_seq=run)
            history[key] = tracked
            result.append(tracked)
        self.history, self.last_sequence = history, sequence
        return result


def catalog(world, trains, save, session):
    """TrainWrapper membership is the rail discriminator in native-v1 (tv carrier=1)."""
    controlled = {t.line_id for t in trains if t.capacity > 0}
    stations = {s["entity_id"]: s["name"] for s in world["stations"] if s.get("entity_type") == "station_group"}
    lines = []
    for row in world["lines"]:
        lid = row["entity_id"]
        if lid not in controlled:
            continue
        stops = row.get("raw_stops", ())
        if any(stop.get("sequence_index") != i for i, stop in enumerate(stops)):
            continue
        groups = tuple(stop.get("station_id") for stop in stops)
        if len(groups) < 2 or not all(g in stations for g in groups):
            continue
        # A-B-A is a directional boundary. Two-stop shuttles have both directions.
        turns = tuple(i for i in range(len(groups)) if groups[i-1] == groups[(i+1) % len(groups)])
        revision = hashlib.sha256(json.dumps(stops, sort_keys=True).encode()).hexdigest()
        lines.append(Line(lid, revision, row.get("carrier", "RAIL"), True, groups, turns, True))
    return ControlledLineIndex.build(save, session, lines), stations


def archive(world, audit):
    """Replay a get_train_control_snapshot + OD audit. Never backfill dynamic fields from state."""
    trains, demand = [], []
    for raw in audit["lines"].values():
        lid = raw["line_id"]
        for t in raw["per_train"]:
            trains.append(Train(t["vid"], lid, t["cap"], t["pax"], None, "UNKNOWN"))
        for pair, counts in raw.get("by_od", {}).items():
            origin, dest = map(int, pair.split("->"))
            if origin != dest and counts["waiting"] > 0:
                demand.append(dict(line_id=lid, origin=origin, destination=dest,
                                   observed_waiting=counts["waiting"], count=0))
    digest = hashlib.sha256(json.dumps(audit, sort_keys=True).encode()).hexdigest()
    index, names = catalog(world, trains, "archive", digest)
    if set(index.lines) != {row["line_id"] for row in audit["lines"].values()}:
        raise ValueError("ARCHIVE_LINE_UNVERIFIED")
    for lid, line in index.lines.items():
        raw = audit["lines"][str(lid)]
        if ([names[g] for g in line.groups] != raw["stops_seq"]
                or any(audit["group_names"].get(str(g)) != names[g] for g in line.groups)):
            raise ValueError("ARCHIVE_CATALOG_MISMATCH")
    return index, names, trains, demand


def report(index, names, trains, demand, now, waiting=None, safety=0):
    ledger = ShadowLedger(safety)
    ledger.refresh(index, trains, waiting or {}, now)
    demand = list(demand)
    samples = demand
    if waiting is None:
        # No authoritative stop queues. Report seat ceilings only. No simulated sale.
        samples = [dict(x, count=0) for x in samples]
    result = ledger.evaluate(samples)
    visits = []
    for lid, line in index.lines.items():
        for i, group in enumerate(line.groups):
            key = (lid, i)
            run = ledger.next_run.get(key)
            visits.append(dict(line_id=lid, stop_index=i, station=names.get(group),
                               destination=names.get(line.groups[(i + 1) % len(line.groups)]),
                               vehicle_id=run.vehicle_id if run else None, run_seq=run.run_seq if run else None,
                               candidates=[r.vehicle_id for r in ledger.ambiguous.get(key, ())],
                               waiting=waiting.get(key, 0) if waiting is not None else None,
                               net_free=ledger.free[run][i] if run and waiting is not None else None))
    result["stop_visits"] = visits
    ceilings = defaultdict(list)
    for train in trains:
        if train.line_id in index.lines and 0 <= train.load <= train.capacity and train.capacity > 0:
            ceilings[train.line_id].append(train.capacity - train.load)
    result.update(session=index.session_id, line_count=len(index.lines), train_count=len(trains),
                  queue_status="UNVERIFIED" if waiting is None else "SUPPLIED",
                  fleet_free_observations=dict(ceilings))
    if waiting is None:
        result["quality"]["QUEUE_UNVERIFIED"] = len(index.lines)
    result["coverage"] = {
        "available_next_runs": len(ledger.next_run),
        "samples_with_queues": len(samples) if waiting is not None else 0,
        "mode_verified_samples": sum(x["mode_status"] == "COST_SUPPLIED" for x in result["results"]),
        "observed_waiting": sum(x.get("observed_waiting", 0) for x in demand),
        "actual_game_writes": False,
    }
    for row, sample in zip(result["results"], demand):
        row.update(origin_name=names.get(row["origin"]), destination_name=names.get(row["destination"]),
                   observed_waiting=sample.get("observed_waiting"), requested_count=sample["count"])
        for option in row["options"]:
            # Independent diagnostic bound, never used as Q or as a cost proxy.
            observations = ceilings.get(option["line_id"], ())
            option["observed_max_free_before_queues"] = max(observations, default=None)
        row["parallel_lines"] = sorted({x["line_id"] for x in row["options"]
                                         if x["line_id"] != row["line_id"]})
        if waiting is None:
            row["decision"] = "INSUFFICIENT_EVIDENCE" if row["parallel_lines"] else "NO_PARALLEL_IN_INDEX"
            row["original_retained"] = sample["count"]
            row["original_wait"] = None
            for option in row["options"]:
                option["seat_ceiling"] = option["quota"]
                option["segment_ceiling"] = option.pop("segment_free")
                option["segment_free"] = None
                option["quota"] = None
    return result


def normalized(payload):
    """Self-contained offline input with explicit direction, coherent train and queue data."""
    lines = [Line(**row) for row in payload["lines"]]
    index = ControlledLineIndex.build(payload["save_id"], payload["session_id"], lines)
    trains = [Train(**row) for row in payload["trains"]]
    queues = queue_map(payload.get("waiting"))
    return report(index, {int(k): v for k, v in payload.get("stations", {}).items()},
                  trains, payload["demand"], payload["game_seconds"], queues, payload.get("safety", 0))


def queue_map(rows):
    if rows is None:
        return None
    result = {}
    for lid, stop, count in rows:
        if (lid, stop) in result:
            raise ValueError("DUPLICATE_QUEUE")
        result[lid, stop] = count
    return result


def _parallel_od(index, waiting):
    """Queue totals do not reveal destinations. Only show independent scenario bounds."""
    seen = set()
    for (lid, stop), count in waiting.items():
        line = index.lines[lid]
        origin = line.groups[stop]
        if count <= 0 or len(index.by_group[origin]) < 2:
            continue
        for dest in sorted(set(line.groups)):
            key = (lid, origin, dest)
            if key in seen or not any(p[0] == stop for p in line.paths(origin, dest)):
                continue
            seen.add(key)
            routes = index.routes(origin, dest)
            if not any(other != lid for other, _ in routes):
                continue
            yield dict(line_id=lid, origin=origin, destination=dest, count=0)


def _scope_matches(index, trains, bound):
    scope = {(lid, i) for lid, line in index.lines.items() for i in range(len(line.groups))}
    return scope == bound.keys() and all(t.capacity <= 0 or t.line_id <= 0 or t.line_id in index.lines
                                         for t in trains)


def live_report(world, trains, sequence, now, inputs, *, tracker=None, health=None, queues=None):
    """Only accept external queue observations explicitly tagged for this exact frame."""
    session = world["metadata"]["session_id"]
    index, names = catalog(world, trains, world.get("save_id") or session, session)
    if "waiting" in inputs and (inputs.get("session_id"), inputs.get("sample_sequence"),
                                inputs.get("game_seconds")) != (session, sequence, now):
        raise ValueError("QUEUE_FRAME_MISMATCH")
    if tracker is not None:
        trains = tracker.track(index, trains, sequence)
    health = dict(health or {})
    source = "NONE"
    waiting = None
    if queues:
        if (queues["session_id"], queues["sample_sequence"], queues["game_seconds"]) != (session, sequence, now):
            raise ValueError("QUEUE_FRAME_MISMATCH")
        bound = queues["waiting"]
        if not _scope_matches(index, trains, bound):
            health["queue_channel"] = "QUEUE_SCOPE_MISMATCH"
        else:
            waiting, source = bound, "NATIVE_BOUND"
            health["queue_channel"] = "VERIFIED"
    if "waiting" in inputs:
        if queues:
            raise ValueError("MULTIPLE_QUEUE_SOURCES")
        waiting = queue_map(inputs["waiting"])
        if waiting is not None:
            source = "EXTERNAL_REPLAY"
    demand = inputs.get("demand")
    if demand is None:
        # Enumerate directed adjacent legs, even when no external OD file is supplied.
        demand = [dict(line_id=lid, origin=g, destination=line.groups[(i+1) % len(line.groups)], count=0)
                  for lid, line in index.lines.items() for i, g in enumerate(line.groups)]
        if source == "NATIVE_BOUND":
            existing = {(d["line_id"], d["origin"], d["destination"]) for d in demand}
            demand.extend(d for d in _parallel_od(index, waiting)
                          if (d["line_id"], d["origin"], d["destination"]) not in existing)
    result = report(index, names, trains, demand, now, waiting)
    result["queue_source"] = source
    result.update(source="LIVE_READ_ONLY", sample_sequence=sequence, game_seconds=now,
                  run_scope="OBSERVED_CIRCUIT" if tracker else "SINGLE_FRAME",
                  health=health or {}, states=dict(Counter(t.state for t in trains)),
                  run_discontinuities=tracker.discontinuities if tracker else 0,
                  runs=[{"vehicle_id": t.vehicle_id, "line_id": t.line_id, "stop": t.stop,
                         "state": t.state, "run_seq": t.run_seq, "remaining_path_edges": t.remaining_path_edges,
                         "time_until_close_doors": t.time_until_close_doors,
                         "current_edge_id": t.current_edge_id, "current_edge_direction": t.current_edge_direction,
                         "current_edge_param": t.current_edge_param}
                        for t in trains])
    total = sum(len(line.groups) for line in index.lines.values())
    known = result["coverage"]["available_next_runs"]
    result["coverage"].update(stop_visits=total, next_run_fraction=known / total if total else None,
                              remaining_edges=sum(t.remaining_path_edges is not None for t in trains))
    return result


def sample_live(count=1, inputs=None, *, timeout_s=8):
    """Collect distinct publications. A paused game must not count as repeated successes."""
    if not 1 <= count <= 100:
        raise ValueError("frame count must be in 1..100")
    tracker, frames = RunTracker(), []
    inputs = inputs or {}
    if count > 1 and "waiting" in inputs:
        raise ValueError("MULTIFRAME_REQUIRES_TAGGED_QUEUES")
    batches = {}
    for batch in inputs.get("frames", ()):
        key = (batch["session_id"], batch["sample_sequence"], batch["game_seconds"])
        if key in batches:
            raise ValueError("DUPLICATE_FRAME")
        batches[key] = batch
    deadline = time.monotonic() + timeout_s
    while len(frames) < count:
        health, queues = {}, {}
        world, trains, sequence, now = read_live(health=health, queues=queues)
        session = world["metadata"]["session_id"]
        if frames and frames[-1]["session"] == session and sequence == frames[-1]["sample_sequence"]:
            if time.monotonic() >= deadline:
                raise TimeoutError("NO_NEW_TELEMETRY_FRAME")
            time.sleep(0.04)
            continue
        # Never reuse a queue across frames, including paused frames with the same time.
        batch = batches.get((session, sequence, now))
        request = inputs if batch is None else {**inputs, **batch}
        frame = live_report(world, trains, sequence, now, request, tracker=tracker, health=health, queues=queues)
        frames.append(frame)
        deadline = time.monotonic() + timeout_s
    if count == 1:
        return frames[0]
    visits = sum(f["coverage"]["stop_visits"] for f in frames)
    known = sum(f["coverage"]["available_next_runs"] for f in frames)
    summary = {
        **_performance_summary([f["health"] for f in frames]),
        "sessions": len({f["session"] for f in frames}),
        "strong_frames": sum(f["health"].get("binding") == "SEQUENCE_AND_TIME" for f in frames),
        "heartbeat_ok_frames": sum(f["health"].get("heartbeat", {}).get("status") == "OK" for f in frames),
        "native_queue_frames": sum(f["queue_source"] == "NATIVE_BOUND" for f in frames),
        "queue_frames": sum(f["queue_status"] == "SUPPLIED" for f in frames),
        "doors_unverified": sum(f["states"].get("DOORS_UNVERIFIED", 0) for f in frames),
        "train_observations": sum(f["train_count"] for f in frames),
        "next_run_fraction": known / visits if visits else None,
        "mean_refresh_ms": sum(f["refresh_ms"] for f in frames) / len(frames),
    }
    return {"mode": "SHADOW", "frame_count": len(frames), "summary": summary, "frames": frames}


def monitor_live(seconds):
    """Observe distinct publications, retaining only health counters during a stress run."""
    if type(seconds) is not int or not 1 <= seconds <= 3600:
        raise ValueError("duration must be 1..3600 seconds")
    start = time.monotonic()
    previous = None
    samples, versions, sessions = [], None, set()
    speeds, errors = Counter(), Counter()
    gaps = native = heartbeats = strong = doors = 0
    world_cache = {}
    first = last = None
    max_pause = 0.0
    while time.monotonic() - start < seconds:
        try:
            current = bus.read_bus_channel_versions(("state.json", bus.CHANNEL_KEY, PERFORMANCE))
            if current == versions:
                time.sleep(0.01)
                continue
            health, queues = {}, {}
            world, trains, seq, now = read_live(health=health, queues=queues, world_cache=world_cache)
            session = world["metadata"]["session_id"]
            if previous and session == previous[0] and seq == previous[1]:
                time.sleep(0.01)
                continue
            index, _ = catalog(world, trains, world.get("save_id") or session, session)
            if previous and session == previous[0]:
                if seq < previous[1] or now < previous[2]:
                    errors["NON_MONOTONIC_SAMPLE"] += 1
                gaps += max(0, seq - previous[1] - 1)
            previous = session, seq, now
            versions = current
            sessions.add(session)
            stamp = time.monotonic()
            max_pause = max(max_pause, stamp - (last if last is not None else start))
            last = stamp
            if first is None:
                first = last
            samples.append(health)
            speedup = health.get("speedup")
            speeds[str(speedup) if type(speedup) is int and speedup > 0 else "UNKNOWN"] += 1
            doors += sum(t.state == "DOORS_UNVERIFIED" for t in trains)
            strong += health["binding"] == "SEQUENCE_AND_TIME"
            heartbeats += health["heartbeat"].get("status") == "OK"
            native += bool(queues and _scope_matches(index, trains, queues["waiting"]))
        except (ValueError, KeyError, RuntimeError, OSError) as exc:
            errors[str(exc)[:100]] += 1
            time.sleep(0.02)
    n = len(samples)
    summary = _performance_summary(samples)
    observed = [p.get("terminal_write_observations") for p in samples]
    delta = None
    if n >= 2 and len(sessions) == 1 and None not in observed:
        if all(b >= a for a, b in zip(observed, observed[1:])):
            delta = observed[-1] - observed[0]
    elapsed = time.monotonic() - start
    max_pause = max(max_pause, elapsed - (last - start if last is not None else 0))
    passed = bool(n >= 2 and first - start < 2 and max_pause < 2
                  and len(sessions) == 1 and native == strong == heartbeats == n and not doors
                  and not errors and not gaps and summary["performance_frames"] == n
                  and summary["rail_waiting_ms"] < 0.2 and summary["cross_thread_writes"] == 0
                  and delta and len(speeds) == 1 and "UNKNOWN" not in speeds)
    return {"mode": "LIVE_READ_ONLY_MONITOR", "frame_count": n, "elapsed_s": elapsed, "max_pause_s": max_pause,
            "summary": {**summary, "sessions": len(sessions), "speedup_raw": dict(speeds),
                        "sequence_gaps": gaps, "read_errors": dict(errors), "writer_events": delta,
                        "heartbeat_ok_frames": heartbeats, "strong_frames": strong,
                        "native_queue_frames": native, "queue_frames": native, "doors_unverified": doors,
                        "acceptance": "PASS" if passed else "NOT_VERIFIED"}}

