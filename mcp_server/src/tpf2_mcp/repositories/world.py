"""Loader-backed MCP tools for relatively static world and rail-network data."""
from __future__ import annotations

import time
import copy
from dataclasses import dataclass
import hashlib
import json
import threading
from typing import Any, Callable

from tpf2_mcp.transport.loader_telemetry import read_bus_channel_versions, read_json_channel
from tpf2_mcp.services.line_routes import TRAIN_ROUTES_TOOL, export_train_routes


STATE_CHANNEL = "state.json"
NETWORK_CHANNEL = "rail-network.json"
SIGNALS_CHANNEL = "operational-telemetry-signals.json"
HEARTBEAT_CHANNEL = "heartbeat.json"
ENTITY_COLLECTIONS = {
    "town": "towns",
    "industry": "industries",
    "station": "stations",
    "line": "lines",
}
NETWORK_SECTIONS = ("nodes", "edges", "stations", "lines", "depots")


@dataclass(frozen=True)
class StaticTopologyBundle:
    """Immutable process-shared static topology bundle (treat payloads as read-only)."""
    session_id: str
    capture_id: str
    topology_id: str
    channel_versions: tuple[Any, Any] | None
    network: dict[str, Any]
    signals: dict[str, Any]
    topology: dict[str, Any]
    occupancy_index: Any
    station_nodes: dict[int, dict[str, Any]]
    edge_by_id: dict[int, dict[str, Any]]


_SHARED_TOPOLOGY_LOCK = threading.RLock()
_SHARED_TOPOLOGY_BUNDLE: StaticTopologyBundle | None = None


def invalidate_shared_topology_cache() -> None:
    global _SHARED_TOPOLOGY_BUNDLE
    with _SHARED_TOPOLOGY_LOCK:
        _SHARED_TOPOLOGY_BUNDLE = None


class LoaderWorldError(RuntimeError):
    """Loader world data is missing, stale, or structurally incompatible."""


class LoaderWorldRepository:
    def __init__(self, *, reader: Callable[[str], dict] | None = None,
                 clock: Callable[[], float] = time.time,
                 version_reader: Callable[[tuple[str, ...]], dict[str, Any]] | None = None):
        self._use_shared_cache = reader is None and version_reader is None
        if reader is None:
            from tpf2_mcp.transport.lua_commands import LoaderLuaCommandClient
            reader = LoaderLuaCommandClient.for_simulation().reader
            if version_reader is None:
                version_reader = read_bus_channel_versions
        self._reader = reader
        self._version_reader = version_reader
        self._clock = clock
        self._topology_lock = _SHARED_TOPOLOGY_LOCK if self._use_shared_cache else threading.RLock()
        self._topology_bundle: StaticTopologyBundle | None = None

    def _get_cached_bundle(self) -> StaticTopologyBundle | None:
        return _SHARED_TOPOLOGY_BUNDLE if self._use_shared_cache else self._topology_bundle

    def _set_cached_bundle(self, bundle: StaticTopologyBundle | None) -> None:
        global _SHARED_TOPOLOGY_BUNDLE
        if self._use_shared_cache:
            _SHARED_TOPOLOGY_BUNDLE = bundle
        else:
            self._topology_bundle = bundle

    def invalidate_topology_cache(self) -> None:
        with self._topology_lock:
            self._set_cached_bundle(None)

    def _channel_version_pair(self) -> tuple[Any, Any] | None:
        if self._version_reader is None:
            return None
        try:
            versions = self._version_reader((NETWORK_CHANNEL, SIGNALS_CHANNEL))
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            raise LoaderWorldError(f"LOADER_CHANNEL_UNAVAILABLE: {exc}") from exc
        net_v = versions.get(NETWORK_CHANNEL)
        sig_v = versions.get(SIGNALS_CHANNEL)
        if net_v is None or sig_v is None:
            raise LoaderWorldError("LOADER_CHANNEL_UNAVAILABLE: rail-network or signals not published")
        net_tok = net_v.token if hasattr(net_v, 'token') else net_v
        sig_tok = sig_v.token if hasattr(sig_v, 'token') else sig_v
        return (net_tok, sig_tok)

    def get_topology_bundle(self) -> StaticTopologyBundle:
        """Return process-shared immutable static topology bundle with zero-copy cache hit."""
        from tpf2_mcp.algorithms.generate_topology.gen_topology import generate_topology
        from tpf2_mcp.algorithms.generate_topology.station_topology_node import DEFAULT_SIGNAL_SEARCH_M
        from tpf2_mcp.algorithms.train_dispatch import OccupancyIndex

        heartbeat, _ = self._heartbeat()
        session_id = heartbeat['session_id']
        version_pair = self._channel_version_pair()

        # Fast path: version token + session match -> zero JSON parse, zero hash, zero deepcopy.
        if version_pair is not None:
            with self._topology_lock:
                cached = self._get_cached_bundle()
                if (cached is not None and cached.session_id == session_id
                        and cached.channel_versions == version_pair):
                    return cached

        # Slow path: single-flight rebuild under lock with double-check.
        with self._topology_lock:
            version_pair = self._channel_version_pair()
            cached = self._get_cached_bundle()
            if (version_pair is not None and cached is not None
                    and cached.session_id == session_id
                    and cached.channel_versions == version_pair):
                return cached

            for _ in range(3):
                before_ver = self._channel_version_pair()
                network = self._read_current(NETWORK_CHANNEL, heartbeat)
                signals = self._read_current(SIGNALS_CHANNEL, heartbeat)
                after_ver = self._channel_version_pair()
                capture_id = network.get('capture_id')
                if (capture_id and capture_id == signals.get('capture_id')
                        and (before_ver is None or before_ver == after_ver)):
                    version_pair = after_ver
                    break
            else:
                raise LoaderWorldError('ASSET_CAPTURE_MISMATCH: rail network and signal inventories must share capture_id')
            if network.get('status') != 'OK' or network.get('errors') or signals.get('errors'):
                raise LoaderWorldError('ASSET_COLLECTION_INCOMPLETE: rail or signal collection has errors')

            structural = {
                'topology_algorithm_version': 2,
                'network': {key: network.get(key) for key in ('schema_version', 'nodes', 'edges', 'stations')},
                'signals': signals.get('signal_edge_objects'),
                'session_id': signals.get('session_id'),
                'signal_search_m': DEFAULT_SIGNAL_SEARCH_M,
            }
            fingerprint = hashlib.sha256(json.dumps(structural, sort_keys=True, allow_nan=False,
                                                    separators=(',', ':')).encode('utf-8')).hexdigest()

            if cached is not None and cached.topology_id == fingerprint and cached.session_id == session_id:
                topology_dict = dict(cached.topology)
                occupancy_index = cached.occupancy_index
                station_nodes = cached.station_nodes
                edge_by_id = cached.edge_by_id
            else:
                try:
                    graph = generate_topology(network, signals)
                except (ValueError, KeyError, TypeError) as exc:
                    raise LoaderWorldError(f'TOPOLOGY_GENERATION_FAILED: {exc}') from exc
                topology_dict = graph.to_dict()
                topology_dict.update({
                    'topology_id': fingerprint,
                    'generated_at': self._clock(),
                    'counts': {'nodes': len(graph.nodes), 'edges': len(graph.edges),
                               'stations': sum(n.station_wrapper is not None for n in graph.nodes.values())},
                    'parameters': {'signal_search_m': DEFAULT_SIGNAL_SEARCH_M,
                                   'approach_limit_m': 800.0, 'switch_gap_m': 250.0},
                })
                occupancy_index = OccupancyIndex(topology_dict)
                station_nodes = {n['id']: n for n in topology_dict['nodes'] if n.get('station_wrapper') is not None}
                edge_by_id = {e['id']: e for e in topology_dict['edges']}

            topology_dict.update({
                'source': 'tpf2_loader_shared_memory', 'capture_id': capture_id,
                'session_id': signals.get('session_id'),
                'source_generated_at': network.get('generated_at'),
                'signal_generated_at': signals.get('generated_at'),
            })
            self.assert_session(session_id)
            bundle = StaticTopologyBundle(
                session_id=session_id,
                capture_id=capture_id,
                topology_id=fingerprint,
                channel_versions=version_pair,
                network=network,
                signals=signals,
                topology=topology_dict,
                occupancy_index=occupancy_index,
                station_nodes=station_nodes,
                edge_by_id=edge_by_id,
            )
            self._set_cached_bundle(bundle)
            return bundle

    def get_full_network_topology(self, *, copy_result: bool = True) -> dict[str, Any]:
        """获取全路网拓扑图：车站、道岔、信号机为节点，保留轨道端点与闭环锚点。"""
        bundle = self.get_topology_bundle()
        return copy.deepcopy(bundle.topology) if copy_result else bundle.topology

    def _read(self, channel: str) -> dict[str, Any]:
        try:
            return self._reader(channel)
        except (OSError, KeyError, ValueError, RuntimeError) as exc:
            raise LoaderWorldError(f"LOADER_CHANNEL_UNAVAILABLE: {channel}: {exc}") from exc

    def _heartbeat(self) -> tuple[dict[str, Any], float]:
        heartbeat = self._read(HEARTBEAT_CHANNEL)
        updated = heartbeat.get("last_update")
        if not isinstance(updated, (int, float)):
            raise LoaderWorldError("LOADER_HEARTBEAT_INVALID: last_update is missing")
        age = self._clock() - updated
        if age < 0 or age > 10 or heartbeat.get("bridge_ready") is not True:
            raise LoaderWorldError(f"LOADER_HEARTBEAT_STALE: age_seconds={age:.3f}")
        if not isinstance(heartbeat.get('session_id'), str) or not heartbeat['session_id']:
            raise LoaderWorldError('LOADER_SESSION_UNAVAILABLE')
        return dict(heartbeat), age

    def assert_session(self, session_id: str) -> None:
        heartbeat, _ = self._heartbeat()
        if heartbeat['session_id'] != session_id:
            raise LoaderWorldError('LOADER_SESSION_CHANGED: retry after world collection completes')

    def _read_current(self, channel: str, heartbeat=None) -> dict[str, Any]:
        if heartbeat is None:
            heartbeat, _ = self._heartbeat()
        value = self._read(channel)
        session = (value.get('metadata') or {}).get('session_id') if channel == STATE_CHANNEL else value.get('session_id')
        if session != heartbeat['session_id']:
            raise LoaderWorldError(f'LOADER_SESSION_MISMATCH: {channel} does not belong to the current save')
        if channel == STATE_CHANNEL:
            timestamp = value.get('timestamp')
            on_demand = (value.get('metadata') or {}).get('refresh_policy') == 'ON_DEMAND_ASSETS'
            if (not isinstance(timestamp, (int, float)) or self._clock()-timestamp < 0
                or (not on_demand and self._clock()-timestamp > 120)):
                raise LoaderWorldError('WORLD_SNAPSHOT_STALE: automatic world publication has not recovered')
        self.assert_session(heartbeat['session_id'])
        return value

    @staticmethod
    def _page(items: list, *, offset: int, limit: int) -> dict[str, Any]:
        total = len(items)
        page = items[offset:offset + limit]
        next_offset = offset + len(page)
        return {
            "items": page,
            "total": total,
            "offset": offset,
            "limit": limit,
            "next_offset": next_offset if next_offset < total else None,
        }

    def status(self) -> dict[str, Any]:
        heartbeat, heartbeat_age = self._heartbeat()
        state = self._read_current(STATE_CHANNEL, heartbeat)
        network = self._read_current(NETWORK_CHANNEL, heartbeat)
        state_timestamp = state.get("timestamp")
        state_age = self._clock() - state_timestamp if isinstance(state_timestamp, (int, float)) else None
        return {
            "schema_version": 1,
            "connected": True,
            "source": "tpf2_loader_shared_memory",
            "heartbeat_age_seconds": round(heartbeat_age, 3),
            "snapshot_sequence": state.get("sequence"),
            "snapshot_age_seconds": round(state_age, 3) if state_age is not None else None,
            "refresh_policy": (state.get('metadata') or {}).get('refresh_policy', 'LEGACY_PERIODIC'),
            "session_id": (state.get("metadata") or {}).get("session_id"),
            "world_counts": {
                key: len(state.get(key, [])) if isinstance(state.get(key), list) else None
                for key in ("towns", "industries", "stations", "lines")
            },
            "rail_network_status": network.get("status"),
            "rail_network_source_status": network.get("source_status"),
            "rail_network_counts": network.get("counts"),
            "collector_status": (state.get("metadata") or {}).get("collector_status"),
            "loader_snapshot_seq": heartbeat.get("snapshot_seq"),
        }

    def refresh_assets(self):
        from tpf2_mcp.transport.lua_commands import LoaderLuaCommandClient
        heartbeat, _ = self._heartbeat()
        # Reuse Loader's existing GET_GAME_STATE opcode, with no control writes.
        client = LoaderLuaCommandClient(reader=self._reader, timeout=60)
        client.call('get_game_state', {'force_refresh': True, 'refresh_assets': True},
                    expected_session=heartbeat['session_id'])
        self.invalidate_topology_cache()
        return {**self.status(), 'network_refresh_status': 'QUEUED'}

    def entities(self, kind: str, *, offset: int, limit: int,
                 name_contains: str | None = None) -> dict[str, Any]:
        state = self._read_current(STATE_CHANNEL)
        collection = ENTITY_COLLECTIONS[kind]
        collector_status = ((state.get('metadata') or {}).get('collector_status') or {}).get(collection)
        if isinstance(collector_status, dict) and collector_status.get('ok') is False:
            raise LoaderWorldError(f'WORLD_COLLECTION_INCOMPLETE: {collection}')
        rows = state.get(collection)
        if not isinstance(rows, list):
            raise LoaderWorldError(f"LOADER_PAYLOAD_INVALID: {collection} is not an array")
        if name_contains:
            needle = name_contains.casefold()
            rows = [row for row in rows if needle in str(row.get("name", "")).casefold()]
        result = self._page(rows, offset=offset, limit=limit)
        result.update({
            "schema_version": 1,
            "entity_kind": kind,
            "source": "tpf2_loader_shared_memory",
            "snapshot_sequence": state.get("sequence"),
            "snapshot_timestamp": state.get("timestamp"),
            "session_id": state['metadata']['session_id'],
        })
        return result

    def entity(self, kind: str, entity_id: int) -> dict[str, Any]:
        result = self.entities(kind, offset=0, limit=100000)
        for row in result["items"]:
            if row.get("entity_id") == entity_id:
                return {
                    "schema_version": 1,
                    "entity_kind": kind,
                    "source": result["source"],
                    "snapshot_sequence": result["snapshot_sequence"],
                    "snapshot_timestamp": result["snapshot_timestamp"],
                    "session_id": result['session_id'],
                    "entity": row,
                }
        raise LoaderWorldError(f"ENTITY_NOT_FOUND: {kind} {entity_id}")

    def rail_network(self, *, section: str, offset: int, limit: int) -> dict[str, Any]:
        network = self._read_current(NETWORK_CHANNEL)
        base = {
            "schema_version": 1,
            "source": "tpf2_loader_shared_memory",
            "network_schema_version": network.get("schema_version"),
            "session_id": network['session_id'],
            "capture_id": network.get('capture_id'),
            "status": network.get("status"),
            "source_status": network.get("source_status"),
            "counts": network.get("counts"),
            "errors": network.get("errors", []),
            "section": section,
        }
        if section == "summary":
            return base
        rows = network.get(section)
        if not isinstance(rows, list):
            raise LoaderWorldError(f"LOADER_PAYLOAD_INVALID: rail-network {section} is not an array")
        base.update(self._page(rows, offset=offset, limit=limit))
        return base
