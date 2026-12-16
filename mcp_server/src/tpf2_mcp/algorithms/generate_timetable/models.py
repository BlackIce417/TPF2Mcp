"""Serializable offline timetable records; times are simulation seconds."""
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class StopCall:
    sequence_index: int
    station_id: int
    station_name: str
    arrival_s: float
    departure_s: float
    distance_km: float | None
    station_index: int
    terminal_id: int
    alternative_terminals: list[dict[str, int]]
    exported_stop_policy: dict[str, Any]


@dataclass(frozen=True)
class Rotation:
    rotation_id: str
    line_id: int
    line_name: str
    color: str
    duration_s: float
    calls: list[StopCall]


@dataclass(frozen=True)
class Duty:
    duty_id: str
    rotation_id: str
    start_s: float


@dataclass(frozen=True)
class Trip:
    trip_id: str
    duty_id: str
    direction: str
    first_call: int
    last_call: int


@dataclass(frozen=True)
class VehicleAssignment:
    duty_id: str
    vehicle_id: int
    display_name: str
    next_duty_id: str
    next_cycle_delta: int
