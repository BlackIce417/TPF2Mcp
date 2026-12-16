"""Scope atomic plan/profile snapshots to one world, topology, and optional plan layer."""
import hashlib
import json
import re
import threading
import time
from statistics import median
from typing import TypedDict
from tpf2_mcp.common.paths import runtime_path
from tpf2_mcp.transport.bridge import _atomic_json_write

_STORE_LOCK = threading.RLock()
_PLAN_NAME_RE = re.compile(r'^[A-Za-z0-9._-]{1,48}$')


def normalize_plan_name(plan_name=None):
    if not plan_name or plan_name == 'default':
        return 'default'
    if not isinstance(plan_name, str) or not _PLAN_NAME_RE.fullmatch(plan_name) or plan_name in ('.', '..'):
        raise ValueError('INVALID_PLAN_NAME')
    return plan_name


class CalibrationRecord(TypedDict):
    key: str
    seconds: float
    game_time_s: float


class CalibrationProfile:
    def __init__(self, data=None):
        self.data = data or dict(samples={}, overrides={})

    def observe(self, record: CalibrationRecord):
        values = self.data['samples'].setdefault(record['key'], [])
        values.append(record)
        del values[:-101]

    def summary(self):
        result = {}
        for k, records in self.data['samples'].items():
            values = [r['seconds'] for r in records]
            mid = median(values)
            result[k] = dict(count=len(values), median_s=mid, mad_s=median(abs(v - mid) for v in values))
        return result

    def effective(self):
        return {**{k: round(v['median_s'], 3) for k, v in self.summary().items()},
                **self.data['overrides']}


class Store:
    def __init__(self, top, root=None, plan_name='default'):
        scope = hashlib.sha256(json.dumps([top['session_id'], top['topology_id']]).encode()).hexdigest()
        self.scope_root = runtime_path('var/timetables/' + scope, root=root)
        self.plan_name = normalize_plan_name(plan_name)
        self.base = self.scope_root if self.plan_name == 'default' else self.scope_root / 'plans' / self.plan_name

    def list_plans(self):
        names = []
        with _STORE_LOCK:
            if (self.scope_root / 'active.json').exists():
                names.append('default')
            plans_dir = self.scope_root / 'plans'
            if plans_dir.exists():
                for child in sorted(plans_dir.iterdir()):
                    if child.is_dir() and (child / 'active.json').exists():
                        names.append(child.name)
        return names

    def read(self, name='active'):
        path = self.base / (name + '.json')
        with _STORE_LOCK:
            data = json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            if name == 'active' and data:
                cal_path = self.base / 'calibration.json'
                if cal_path.exists():
                    cal = json.loads(cal_path.read_text(encoding='utf-8'))
                    if isinstance(cal, dict) and 'samples' in cal and 'overrides' in cal:
                        data['profile'] = cal
            return data

    def write(self, value, name='active'):
        self.base.mkdir(parents=True, exist_ok=True)
        target = self.base / (name + '.json')
        with _STORE_LOCK:
            for attempt in range(6):
                try:
                    _atomic_json_write(target, value)
                    return
                except PermissionError:
                    if attempt == 5:
                        raise
                    time.sleep(0.025 * (attempt + 1))
