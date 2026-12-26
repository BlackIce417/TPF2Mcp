"""Passenger rail shadow ledger. Pure snapshots, no game commands or ECS reads."""
from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from math import inf, isfinite
from threading import RLock
from time import perf_counter_ns
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class Line:
    line_id: int
    revision: str
    carrier: str
    passenger: bool
    groups: tuple[int, ...]
    # A passenger may board/alight at a turn, but cannot ride through it.
    turns: tuple[int, ...] = ()
    circular: bool = False

    def valid(self, path):
        n = len(self.groups)
        if not path or len(path) >= n or any(type(i) is not int or not 0 <= i < n for i in path):
            return False
        return path in self.paths(self.groups[path[0]], self.groups[(path[-1] + 1) % n])

    def paths(self, origin, destination):
        if origin == destination:
            return
        n = len(self.groups)
        for start, group in enumerate(self.groups):
            if group != origin:
                continue
            path = []
            for step in range(1, n):
                i = (start + step) % n
                if not self.circular and i == 0:
                    break
                path.append((i - 1) % n)
                if self.groups[i] == destination:
                    yield tuple(path)
                    break
                if i in self.turns or self.groups[i] == origin:
                    break


@dataclass(frozen=True)
class ControlledLineIndex:
    save_id: str
    session_id: str
    lines: Mapping[int, Line]
    by_group: Mapping[int, tuple[int, ...]]

    @classmethod
    def build(cls, save_id, session_id, lines):
        if not save_id or not session_id:
            raise ValueError("missing save/session")
        accepted, by_group = {}, defaultdict(list)
        for line in lines:
            if (line.carrier != "RAIL" or line.passenger is not True or not line.revision
                    or len(line.groups) < 2 or any(type(g) is not int or g <= 0 for g in line.groups)):
                continue
            if line.line_id in accepted:
                raise ValueError("duplicate line")
            accepted[line.line_id] = replace(line, groups=tuple(line.groups), turns=tuple(line.turns))
            for group in set(line.groups):
                by_group[group].append(line.line_id)
        return cls(save_id, session_id, MappingProxyType(accepted),
                   MappingProxyType({g: tuple(ids) for g, ids in by_group.items()}))

    def routes(self, origin, destination):
        return [(lid, path) for lid in self.by_group.get(origin, ())
                for path in self.lines[lid].paths(origin, destination)]


@dataclass(frozen=True)
class Train:
    vehicle_id: int
    line_id: int
    capacity: int
    load: int
    stop: int | None
    state: str
    run_seq: int = 0
    remaining_m: float | None = None
    remaining_path_edges: int | None = None
    current_edge_id: int | None = None
    current_edge_direction: bool | None = None
    current_edge_param: float | None = None
    time_until_close_doors: float | None = None


@dataclass(frozen=True)
class RunInstance:
    save_id: str
    session_id: str
    line_id: int
    revision: str
    vehicle_id: int
    run_seq: int


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    run: RunInstance
    segments: tuple[int, ...]
    count: int
    expires_s: float
    state: str = "PENDING"


ACTIVE = {"PENDING", "WAITING"}
TRANSITIONS = {
    "PENDING": {"WAITING", "CANCELLED", "EXPIRED"},
    "WAITING": {"BOARDED", "CANCELLED", "EXPIRED"},
    "BOARDED": {"RELEASED"},
}
HEALTH = ("non_rail_interventions", "original_path_dropped", "mode_shifted_to_walk_or_car",
          "rerouted_without_valid_parallel", "segment_oversell_count", "duplicate_reservation_count",
          "stale_session_ledger_leaks", "extra_entity_or_car_scans", "invalid_capacity_or_load_count")


def number(x):
    return type(x) in (int, float) and isfinite(x) and x >= 0


def _edge_leader(candidates, trains):
    """Break a primary tie only if every contender shares the same directed edge."""
    first = trains[candidates[0]]
    if first.state not in ("APPROACHING", "EN_ROUTE"):
        return None
    best, leader = -1, None
    for run in candidates:
        t = trains[run]
        if (t.state != first.state or t.stop != first.stop
                or type(t.remaining_path_edges) is not int or t.remaining_path_edges <= 0
                or t.remaining_path_edges != first.remaining_path_edges
                or type(t.current_edge_id) is not int or t.current_edge_id <= 0
                or t.current_edge_id != first.current_edge_id
                or type(t.current_edge_direction) is not bool
                or t.current_edge_direction != first.current_edge_direction
                or not number(t.current_edge_param) or t.current_edge_param > 1):
            return None
        # The published parameter is relative to the edge, not the path.
        progress = t.current_edge_param if t.current_edge_direction else 1 - t.current_edge_param
        if progress > best:
            best, leader = progress, run
        elif progress == best:
            leader = None
    return leader


class ShadowLedger:
    """Single writer. Refresh time is simulation seconds. Stops are visit indices.

    A run covers one forecast circuit starting at its first boardable visit.
    WAITING is acknowledged only when included in the matching queue snapshot,
    BOARDED only with the matching new onboard totals. No inferred alightings.
    """

    def __init__(self, safety=0):
        if type(safety) is not int or safety < 0:
            raise ValueError("invalid safety")
        self.safety = safety
        self.lock = RLock()
        self.index = None
        self.now = 0
        self.records = {}
        self.free = {}
        self.next_run = {}
        self.metrics = dict.fromkeys(HEALTH, 0)
        self.quality = Counter()

    def refresh(self, index, trains, waiting, now, events=None):
        """Replace one coherent snapshot. waiting[(line_id, stop)] includes WAITING."""
        start = perf_counter_ns()
        with self.lock:
            session = (index.save_id, index.session_id)
            same = self.index and session == (self.index.save_id, self.index.session_id)
            if not number(now) or (same and now < self.now):
                raise ValueError("stale simulation time")
            queues = dict(waiting)
            for (lid, stop), count in queues.items():
                if (lid not in index.lines or type(stop) is not int
                        or not 0 <= stop < len(index.lines[lid].groups)
                        or type(count) is not int or count < 0):
                    raise ValueError("invalid waiting snapshot")
            records = {}
            for key, r in (self.records.items() if same else ()):
                line = index.lines.get(r.run.line_id)
                if not line or self.index.lines.get(r.run.line_id) != line:
                    continue
                state = (events or {}).get(key, r.state)
                if state != r.state and state not in TRANSITIONS.get(r.state, ()):
                    raise ValueError("invalid reservation transition")
                if state in ACTIVE and now >= r.expires_s:
                    state = "EXPIRED"
                records[key] = replace(r, state=state)

            # Reject mismatched queue acknowledgements before changing any state.
            acknowledged = Counter()
            for r in records.values():
                if r.state == "WAITING":
                    acknowledged[r.run.line_id, r.segments[0]] += r.count
            if any(count > queues.get(key, 0) for key, count in acknowledged.items()):
                raise ValueError("WAITING_NOT_IN_SNAPSHOT")
            self.index, self.now, self.waiting = index, now, queues
            self.records, self.quality = records, Counter()
            self.metrics = dict.fromkeys(HEALTH, 0)
            self.trains, self.first, self.next_run = {}, {}, {}
            ranks, ties, uncertain = {}, {}, set()
            unknown_doors = set()
            trains = tuple(trains)
            seen = Counter(t.vehicle_id for t in trains)
            # Never compare metres to edge counts or treat a missing value as
            # evidence that another train is closer. Use one unit per cohort.
            units = {}
            for t in trains:
                if t.state in ("APPROACHING", "EN_ROUTE", "BOARDING"):
                    key = (t.line_id, t.stop)
                    metres, edges = units.get(key, (True, True))
                    units[key] = (metres and number(t.remaining_m),
                                  edges and type(t.remaining_path_edges) is int and t.remaining_path_edges > 0)
            for t in trains:
                line = index.lines.get(t.line_id)
                if not line:
                    continue
                if (type(t.capacity) is not int or type(t.load) is not int
                        or not 0 <= t.load <= t.capacity or t.capacity == 0):
                    self.metrics["invalid_capacity_or_load_count"] += 1
                    uncertain.add(t.line_id)
                    continue
                n = len(line.groups)
                if type(t.stop) is not int or not 0 <= t.stop < n:
                    self.quality["STOP_INDEX_UNAVAILABLE"] += 1
                    uncertain.add(t.line_id)
                    continue
                if seen[t.vehicle_id] != 1 or type(t.run_seq) is not int or t.run_seq < 0:
                    self.quality["INVALID_RUN"] += 1
                    uncertain.add(t.line_id)
                    continue
                if t.state == "DOORS_UNVERIFIED":
                    # We know the visit, not whether this train still accepts boarding.
                    # Do not promote its follower at this stop.
                    unknown_doors.add((t.line_id, t.stop))
                    self.quality["EXCLUDED_DOORS_UNVERIFIED"] += 1
                elif t.state not in ("BOARDING", "APPROACHING", "EN_ROUTE", "CLOSED", "DEPARTED"):
                    self.quality["EXCLUDED_" + str(t.state)] += 1
                    if t.state not in ("DEPOT", "STOPPED", "OUT_OF_SERVICE"):
                        uncertain.add(t.line_id)
                    continue
                run = RunInstance(*session, t.line_id, line.revision, t.vehicle_id, t.run_seq)
                self.trains[run] = t
                left = t.state in ("CLOSED", "DEPARTED", "DOORS_UNVERIFIED")
                metres, edges = units.get((t.line_id, t.stop), (False, False))
                progress = 0
                if t.state in ("APPROACHING", "EN_ROUTE", "BOARDING"):
                    if metres:
                        progress = t.remaining_m
                    elif edges and t.state != "BOARDING":
                        progress = t.remaining_path_edges
                # At equal target, prefer the train already approaching over
                # a moving train with no approach indication. Never rank IDs.
                priority = {"CLOSED": -1, "DEPARTED": -1, "BOARDING": 0,
                            "APPROACHING": 1, "EN_ROUTE": 2}.get(t.state, 0)
                self.first[run] = (t.stop + int(left)) % n
                # CLOSED/DEPARTED refer to the last served stop, never the target.
                for delta in range(int(left), n):
                    key = (t.line_id, (t.stop + delta) % n)
                    rank = (delta, priority, progress)
                    if key not in ranks or rank < ranks[key]:
                        ranks[key], self.next_run[key] = rank, run
                        ties.pop(key, None)
                    elif rank == ranks[key]:
                        ties.setdefault(key, [self.next_run[key]]).append(run)
            # Comparing only a pair can promote a leader despite a third,
            # incomparable candidate. Resolve the whole best-ranked cohort.
            self.ambiguous = {}
            for key, candidates in ties.items():
                leader = _edge_leader(candidates, self.trains)
                if leader is None:
                    self.ambiguous[key] = candidates
                else:
                    self.next_run[key] = leader
                    self.quality["DIRECTED_EDGE_TIE_RESOLVED"] += 1
            # A missing train position must not promote a more distant train.
            for key in tuple(self.next_run):
                if key[0] in uncertain:
                    del self.next_run[key]
            for key in self.ambiguous.keys() | unknown_doors:
                self.next_run.pop(key, None)
            if self.ambiguous:
                self.quality["AMBIGUOUS_NEXT_RUN"] = len(self.ambiguous)
            # If a queue cannot be assigned to a unique train, later stops
            # on that line cannot safely use the seats either.
            blocked = {lid for (lid, i), count in queues.items() if count and (lid, i) not in self.next_run}
            if blocked:
                self.quality["UNASSIGNED_QUEUE"] = len(blocked)
                self.next_run = {k: v for k, v in self.next_run.items() if k[0] not in blocked}
            self._rebuild()
            self.refresh_ms = (perf_counter_ns() - start) / 1e6

    def _rebuild(self):
        # Consume each known queue once. Unknown destinations occupy the suffix
        # of the forecast circuit, never a seat made available by a guessed exit.
        balances = {}
        for run, t in self.trains.items():
            n = len(self.index.lines[run.line_id].groups)
            balances[run] = [t.capacity - t.load - self.safety] * n
        queues = Counter(self.waiting)
        for r in self.records.values():
            if r.state not in ACTIVE or r.run not in balances:
                continue
            if r.state == "WAITING":
                queues[r.run.line_id, r.segments[0]] -= r.count
            for i in r.segments:
                balances[r.run][i] -= r.count
        for run, values in balances.items():
            burden = 0
            for j in range(len(values)):
                i = (self.first[run] + j) % len(values)
                key = (run.line_id, i)
                if self.next_run.get(key) == run:
                    burden += max(0, queues[key])
                values[i] = max(0, values[i] - burden)
        self.free = balances

    def quota(self, run, path):
        with self.lock:
            if (not path or run not in self.free or type(path[0]) is not int
                    or self.next_run.get((run.line_id, path[0])) != run):
                return 0
            if not self.index.lines[run.line_id].valid(tuple(path)):
                return 0
            values = self.free[run]
            return min(values[i] for i in path)

    def reserve(self, rid, run, path, count, ttl_s=120):
        with self.lock:
            path = tuple(path)
            old = self.records.get(rid)
            if old:
                return (old.run, old.segments, old.count) == (run, path, count) and old.state in ACTIVE
            if (not rid or run not in self.free or type(count) is not int or count <= 0
                    or not number(ttl_s) or not ttl_s or not path):
                return False
            if self.quota(run, path) < count:
                return False
            self.records[rid] = Reservation(rid, run, path, count, self.now + ttl_s)
            for i in path:
                self.free[run][i] -= count
            return True


    def evaluate(self, demands, *, k=1.10, delta_max=inf, eps=0.001):
        """One dry-run batch of *new* arrivals. Never replay the existing queue as new."""
        if not number(k) or k < 1 or not number(eps) or eps <= 0 or not (delta_max >= 0):
            raise ValueError("invalid cost policy")
        with self.lock:
            remaining = {run: values.copy() for run, values in self.free.items()}
            rows, times = [], []
            metrics = self.metrics.copy()
            for sample in demands:
                start = perf_counter_ns()
                src, origin, dest = sample["line_id"], sample["origin"], sample["destination"]
                count = sample["count"]
                if type(count) is not int or count < 0:
                    raise ValueError("invalid demand")
                costs, other = sample.get("costs", {}), sample.get("other_cost")
                base = costs.get(str(src), costs.get(src))
                options = []
                routes = self.index.routes(origin, dest)
                occurrences = Counter(lid for lid, _ in routes)
                for lid, path in routes:
                    run = self.next_run.get((lid, path[0]))
                    cost = costs.get(str(lid), costs.get(lid))
                    reason = "ORIGINAL" if lid == src else "ELIGIBLE"
                    if not run:
                        reason = "NEXT_RUN_UNVERIFIED"
                    elif occurrences[lid] > 1:
                        reason = "AMBIGUOUS_STOP_VISIT"
                    elif lid != src:
                        if not (number(cost) and number(base)):
                            reason = "COST_UNVERIFIED"
                        elif cost > min(k * base, base + delta_max):
                            reason = "DETOUR"
                        elif not number(other):
                            reason = "MODE_COMPETITION_UNVERIFIED"
                        elif cost > other - eps:
                            reason = "MODE_COMPETITION"
                    options.append(dict(line_id=lid, segments=path, reason=reason, cost=cost,
                                        vehicle_id=run.vehicle_id if run else None,
                                        run_seq=run.run_seq if run else None,
                                        segment_free=[remaining[run][i] for i in path] if run else None,
                                        quota=min(remaining[run][i] for i in path) if run else None,
                                        allocated=0))
                originals = [x for x in options if x["line_id"] == src]
                left, diverted = count, 0
                if len(originals) == 1 and originals[0]["quota"] is not None:
                    eligible = sorted((x for x in options if x["reason"] == "ELIGIBLE"),
                                      key=lambda x: x["cost"])
                    for x in originals + eligible:
                        path = x["segments"]
                        run = self.next_run[x["line_id"], path[0]]
                        take = min(left, min(remaining[run][i] for i in path))
                        for i in path:
                            remaining[run][i] -= take
                        x["allocated"] = take
                        left -= take
                        if x["line_id"] != src:
                            diverted += take
                            metrics["non_rail_interventions"] += take * (x["line_id"] not in self.index.lines)
                            metrics["rerouted_without_valid_parallel"] += take * (path not in
                                self.index.lines[x["line_id"]].paths(origin, dest))
                metrics["original_path_dropped"] += max(0, count - left - sum(x["allocated"] for x in options))
                rows.append(dict(line_id=src, origin=origin, destination=dest, count=count,
                                 diverted=diverted, original_wait=left, original_retained=count-diverted,
                                 mode_status="COST_SUPPLIED" if number(other) else "MODE_COMPETITION_UNVERIFIED",
                                 options=options))
                times.append((perf_counter_ns() - start) / 1000)
            metrics["segment_oversell_count"] = sum(v < 0 for a in remaining.values() for v in a)
            metrics["stale_session_ledger_leaks"] = sum(
                (r.run.save_id, r.run.session_id) != (self.index.save_id, self.index.session_id)
                for r in self.records.values())
            metrics["duplicate_reservation_count"] = len(self.records) - len(
                {r.reservation_id for r in self.records.values()})
            return dict(mode="SHADOW", metrics=metrics, quality=dict(self.quality), results=rows,
                        refresh_ms=self.refresh_ms, query_count=len(times),
                        mean_query_us=sum(times) / len(times) if times else None,
                        max_query_us=max(times, default=None))
