"""Map-agnostic block-post (线路所) auto-naming and thread-safe persistent user alias overlay.

Design principles:
1. Generated map/topology JSONs are disposable derived artifacts and NEVER store user edits.
2. User custom names live in an independent `junction-aliases.json` file keyed by `save_id`.
3. Every alias stores both `junction_id` and world centroid `(x, y)` so minor track edits
   that shift a switch seed ID still inherit the custom name within `spatial_match_radius_m`,
   while tracking `alias_source_id` so resetting or renaming cleanly removes/migrates the old key.
4. Same-ID large displacement and ambiguous near-tie spatial candidates are rejected safely.
5. Full `RLock` + unique atomic temp-file replacement guarantees thread safety under concurrency.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

DEFAULT_SPATIAL_MATCH_RADIUS_M = 80.0
AMBIGUOUS_TIE_MARGIN_M = 15.0


def _cardinal_direction_zh(dx: float, dy: float) -> str:
    if abs(dx) >= abs(dy):
        return "东" if dx >= 0 else "西"
    return "北" if dy >= 0 else "南"


class JunctionAliasStore:
    """Thread-safe atomic JSON store for user-defined block-post names, isolated per save_id."""

    _locks_guard = threading.Lock()
    _path_locks: dict[str, threading.RLock] = {}

    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()
        key = str(self.path).lower()
        with self._locks_guard:
            lock = self._path_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._path_locks[key] = lock
            self._lock = lock

    def _load_all_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {"schema_version": 1, "saves": {}}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"schema_version": 1, "saves": {}}
        if not isinstance(data, dict) or not isinstance(data.get("saves"), dict):
            return {"schema_version": 1, "saves": {}}
        return data

    def _save_all_unlocked(self, data: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        try:
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

    def get_for_save(self, save_id: str) -> dict[str, dict[str, Any]]:
        with self._lock:
            data = self._load_all_unlocked()
            entries = data["saves"].get(str(save_id or "default"))
            return {k: dict(v) for k, v in entries.items()} if isinstance(entries, dict) else {}

    def set_alias(
        self,
        save_id: str,
        junction_id: str,
        custom_name: str | None,
        center: dict[str, float] | None = None,
        *,
        source_alias_id: str | None = None,
    ) -> dict[str, Any] | None:
        key = str(save_id or "default")
        jid = str(junction_id).strip()
        if not jid:
            raise ValueError("junction_id is required")
        src_id = str(source_alias_id).strip() if source_alias_id else None
        cleaned = (custom_name or "").strip()
        if len(cleaned) > 64:
            raise ValueError("custom_name must be <= 64 characters")

        with self._lock:
            data = self._load_all_unlocked()
            save_map = data["saves"].setdefault(key, {})
            if not cleaned:
                save_map.pop(jid, None)
                if src_id and src_id != jid:
                    save_map.pop(src_id, None)
                self._save_all_unlocked(data)
                return None

            # Migrate old spatially-inherited record cleanly to the current junction_id.
            if src_id and src_id != jid:
                save_map.pop(src_id, None)

            entry: dict[str, Any] = {
                "junction_id": jid,
                "custom_name": cleaned,
                "updated_at": round(time.time(), 3),
            }
            if center and "x" in center and "y" in center:
                entry["center"] = {
                    "x": round(float(center["x"]), 2),
                    "y": round(float(center["y"]), 2),
                }
            save_map[jid] = entry
            self._save_all_unlocked(data)
            return dict(entry)


def resolve_block_posts(
    junctions_payload: dict[str, Any] | None,
    stations: list[dict[str, Any]] | None,
    aliases: dict[str, dict[str, Any]] | None = None,
    *,
    spatial_match_radius_m: float = DEFAULT_SPATIAL_MATCH_RADIUS_M,
) -> list[dict[str, Any]]:
    """Extract multi-branch block posts from `junctions.json` and apply auto + custom naming."""
    if not isinstance(junctions_payload, dict):
        return []

    regions_by_id: dict[str, dict[str, Any]] = {}
    for reg in junctions_payload.get("regions") or []:
        if isinstance(reg, dict) and reg.get("id"):
            regions_by_id[str(reg["id"])] = reg

    raw_sites = junctions_payload.get("sites")
    if isinstance(raw_sites, list) and raw_sites:
        candidates = raw_sites
    else:
        candidates = [
            {
                "id": reg.get("id"),
                "classification": reg.get("classification"),
                "region_ids": [reg.get("id")],
            }
            for reg in regions_by_id.values()
        ]

    station_points: list[tuple[str, float, float]] = []
    for st in stations or []:
        center = st.get("center")
        name = (st.get("name") or "").strip()
        if name and isinstance(center, dict) and "x" in center and "y" in center:
            station_points.append((name, float(center["x"]), float(center["y"])))

    items: list[dict[str, Any]] = []
    for site in candidates:
        if not isinstance(site, dict):
            continue
        cls = str(site.get("classification") or "")
        if cls != "JUNCTION_CANDIDATE":
            continue
        site_id = str(site.get("id") or "").strip()
        if not site_id:
            continue
        region_ids = [str(rid) for rid in (site.get("region_ids") or []) if str(rid) in regions_by_id]
        member_regions = [regions_by_id[rid] for rid in region_ids]
        if not member_regions:
            continue

        xs: list[float] = []
        ys: list[float] = []
        switch_ids: set[int] = set()
        game_edge_ids: set[int] = set()
        port_count = 0
        station_conns: list[str] = []
        seen_conns: set[str] = set()

        for reg in member_regions:
            for sw in reg.get("switch_node_ids") or []:
                if isinstance(sw, int):
                    switch_ids.add(sw)
            for eid in reg.get("edge_ids") or []:
                if isinstance(eid, int):
                    game_edge_ids.add(eid)
            for port in reg.get("ports") or []:
                port_count += 1
                oe = port.get("outside_edge_id")
                if isinstance(oe, int):
                    game_edge_ids.add(oe)
                pos = port.get("position")
                if isinstance(pos, dict) and "x" in pos and "y" in pos:
                    xs.append(float(pos["x"]))
                    ys.append(float(pos["y"]))
                dest = port.get("destination") or {}
                label = str(dest.get("label") or "").strip()
                dest_key = str(dest.get("key") or "")
                if label and dest_key.startswith("station:") and label not in seen_conns:
                    seen_conns.add(label)
                    station_conns.append(label)

        if not xs or not ys:
            continue
        cx = sum(xs) / len(xs)
        cy = sum(ys) / len(ys)

        nearest_name = None
        nearest_dist = float("inf")
        nearest_dx = 0.0
        nearest_dy = 0.0
        for sname, sx, sy in station_points:
            d = math.hypot(cx - sx, cy - sy)
            if d < nearest_dist:
                nearest_dist = d
                nearest_name = sname
                nearest_dx = cx - sx
                nearest_dy = cy - sy

        if nearest_name:
            direction = _cardinal_direction_zh(nearest_dx, nearest_dy)
            base_auto = f"{nearest_name}{direction}线路所"
        else:
            base_auto = "线路所"

        items.append({
            "id": site_id,
            "classification": cls,
            "region_ids": region_ids,
            "center": {"x": round(cx, 2), "y": round(cy, 2)},
            "nearest_station": nearest_name,
            "distance_to_nearest_m": round(nearest_dist, 1) if math.isfinite(nearest_dist) else None,
            "connections": station_conns,
            "port_count": port_count,
            "switch_count": len(switch_ids),
            "game_edge_ids": sorted(game_edge_ids),
            "_base_auto": base_auto,
        })

    # Disambiguate duplicate auto-names deterministically by distance to nearest station, then ID.
    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault(item["_base_auto"], []).append(item)

    for base_name, members in groups.items():
        members.sort(key=lambda m: (m["distance_to_nearest_m"] if m["distance_to_nearest_m"] is not None else 1e9, m["id"]))
        if len(members) == 1 and base_name != "线路所":
            members[0]["auto_name"] = base_name
        else:
            prefix = base_name[:-3] if base_name.endswith("线路所") else base_name
            for idx, m in enumerate(members, start=1):
                m["auto_name"] = f"{prefix}{idx}号线路所" if prefix else f"线路所 #{idx:02d}"

    # Apply persistent user aliases:
    # 1. Exact ID match (guarded against large displacement if alias has a recorded centroid).
    # 2. 1-to-1 spatial centroid match for orphaned aliases, rejecting ambiguous near-ties.
    alias_map = dict(aliases or {})
    matched_alias_ids: set[str] = set()
    unmatched_items: list[dict[str, Any]] = []

    for item in items:
        item.pop("_base_auto", None)
        exact = alias_map.get(item["id"])
        exact_valid = False
        if exact and exact.get("custom_name"):
            ec = exact.get("center")
            if (
                spatial_match_radius_m > 0
                and isinstance(ec, dict)
                and "x" in ec
                and "y" in ec
            ):
                disp = math.hypot(item["center"]["x"] - float(ec["x"]), item["center"]["y"] - float(ec["y"]))
                exact_valid = disp <= spatial_match_radius_m
            else:
                exact_valid = True

        if exact_valid and exact is not None:
            item["custom_name"] = str(exact["custom_name"])
            item["display_name"] = item["custom_name"]
            item["name_source"] = "CUSTOM"
            item["alias_source_id"] = item["id"]
            matched_alias_ids.add(item["id"])
        else:
            item["custom_name"] = None
            item["display_name"] = item["auto_name"]
            item["name_source"] = "AUTO"
            item["alias_source_id"] = None
            unmatched_items.append(item)

    orphaned = [
        (aid, entry)
        for aid, entry in alias_map.items()
        if aid not in matched_alias_ids
        and entry.get("custom_name")
        and isinstance(entry.get("center"), dict)
        and "x" in entry["center"]
        and "y" in entry["center"]
    ]
    if orphaned and unmatched_items and spatial_match_radius_m > 0:
        # Check per-alias candidate list to avoid ambiguous multi-candidate inheritance.
        candidate_pairs: list[tuple[float, str, dict[str, Any], dict[str, Any]]] = []
        for aid, entry in orphaned:
            ax, ay = float(entry["center"]["x"]), float(entry["center"]["y"])
            nearby = []
            for item in unmatched_items:
                dist = math.hypot(item["center"]["x"] - ax, item["center"]["y"] - ay)
                if dist <= spatial_match_radius_m:
                    nearby.append((dist, item))
            nearby.sort(key=lambda row: row[0])
            if not nearby:
                continue
            if len(nearby) >= 2 and (nearby[1][0] - nearby[0][0]) < AMBIGUOUS_TIE_MARGIN_M:
                # Ambiguous near-tie between two close junctions: do not guess.
                continue
            candidate_pairs.append((nearby[0][0], aid, entry, nearby[0][1]))

        candidate_pairs.sort(key=lambda row: row[0])
        used_aliases: set[str] = set()
        used_items: set[str] = set()
        for _, aid, entry, item in candidate_pairs:
            if aid in used_aliases or item["id"] in used_items:
                continue
            used_aliases.add(aid)
            used_items.add(item["id"])
            item["custom_name"] = str(entry["custom_name"])
            item["display_name"] = item["custom_name"]
            item["name_source"] = "CUSTOM_SPATIAL_MATCH"
            item["alias_source_id"] = aid

    items.sort(key=lambda m: (m["name_source"] == "AUTO", m["display_name"], m["id"]))
    return items
