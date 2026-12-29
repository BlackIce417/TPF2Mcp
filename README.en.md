# TPF2 MCP

[简体中文](README.md) | English

A local MCP (Model Context Protocol) server and browser-based railway dispatch workbench for [Transport Fever 2](https://www.transportfever2.com/).

The project consists of four components: an in-game Lua Mod, native shared-memory telemetry and control DLLs (`tpf2_loader.dll` / `tpf2_control.dll`), a Python MCP Server (Streamable HTTP / stdio), and a Vue 3 + FastAPI local dispatch UI (with built-in Chinese / English language switching). It exposes directed rail topology, 5 Hz native train telemetry, native passenger ticketing & dynamic overflow diversion, layered periodic timetable planning, real-time station dispatching, and rail fleet consist management to AI clients. See [CHANGELOG.md](CHANGELOG.md) for full release history.

---

## Visual Overview

### Full-Network Rail Topology

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-network-overview.jpg" alt="Full-Network Rail Topology" width="100%" />
</p>

Rendered directly from the engine's raw 3D track coordinates with high-contrast line coloring, interactive station/line/block-post highlighting, and crisp multi-level zooming.

### 3D Bridge Crossings & Station Throats

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-bridge-and-blockpost.png" alt="3D Bridge Crossings and Station Throats" width="100%" />
</p>

Detects grade-separated bridge crossings from 3D track elevations and preserves occlusion order; zooming in reveals platform tracks, switch throats, and auto-detected block posts (custom names persist across track edits via 80 m spatial matching).

### Physical Shared-Corridor Timetable

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-corridor-timetable.jpg" alt="Physical Shared-Corridor Timetable" width="100%" />
</p>

Identifies shared corridors strictly from actual directed physical track edges (preserving independent parallel tracks and all directed edges). Plots real cumulative track mileage on the Y-axis against a unified simulation clock on the X-axis (30 / 60 / 120 min windows, solid/dashed opposing directions, continuous cross-period clipping).

### Single-Line Closed-Loop Diagram & Schedule Template

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-line-timetable-1.jpg" alt="Single-Line Closed-Loop Diagram" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-line-timetable-2.jpg" alt="Stop Schedule Template" width="100%" />
</p>

Reconstructs full closed round-trip cycles (`A → … → B → … → A`), preserving turnarounds, express passes, and per-trip path/dwell differences, with one-click replanning directly from the UI.

### Passenger Ticketing & Dynamic Overflow Diversion

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-ticketing-spine.jpg" alt="Passenger Ticketing Bidirectional Corridor View" width="100%" />
</p>

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/ui-ticketing-table.jpg" alt="Passenger Ticketing Sorted Waiting Table View" width="100%" />
</p>

Powered by a native B+ per-train, directed-segment seat ledger, this workspace tracks live waiting counts, onboard load factors, next-train remaining seats, and ETAs across every passenger rail line. Individual lines render as a bidirectional dual-track station spine (supporting asymmetric one-way skip stops and ring loops) with one-click switching to waiting-sorted tables, congested-only filtering, and cross-line corridor comparisons. Enabling **Auto Diversion** redirects overflow riders from full trains onto parallel passenger rail lines that have verified spare seats—while preventing overselling and never pushing rail riders onto cars or walking.

### In-Game Hub Scene

<p align="center">
  <img src="https://raw.githubusercontent.com/BlackIce417/TPF2Mcp/image-hosting/docs/images/game-dispatch-scene.jpg" alt="In-Game Hub Scene" width="100%" />
</p>

---

## Architecture & Capabilities

- **5 Hz Native Telemetry over Double-Buffered Shared Memory**: High-frequency train positions, speeds, limits, passenger/freight loads, and forward route windows are sampled in C++ (`tpf2_control.dll`) inside the engine update callback and published via `tpf2_loader.dll` lock-free double-buffered shared memory. Tested on a 126-train, 2,200+ car save: ~13.5 ms/frame native collection, ~1 ms/step Lua overhead, and compact signal state snapshots (~60 KB every 5 steps).
- **Versioned Zero-Parse Static Topology Cache**: Python checks shared-memory channel versions (`publish_count` / `generation`) and session IDs before reading; cache hits cost `< 1 ms` with zero JSON parsing, while save switches or track edits invalidate immediately.
- **Native Passenger Ticketing & Dynamic Diversion (B+ Segment Ledger)**: Captures synchronized train capacity, onboard load, door state, and `O(1)` terminal waiting aggregates at the `Engine::Step` end-of-step barrier, tracking per-train directed-segment net seats and full `Pending → Waiting → Leaving → Released` reservation lifecycles. When enabled, isolated secondary pathfinding in `PathFactory` diverts overflow passengers onto parallel rail lines with verified spare capacity while preserving original paths on fallback and strictly preventing mode shifts to car or walking.
- **Layered Periodic Timetabling & Live Station Dispatching**:
  - Enforces passenger priority over freight and speed-class layering (`350 > 310 > 250 > 200 > 160 > 140 > 120 km/h > Freight`), with `locked_plan_names` for multi-layer composition.
  - Station dispatchers execute timed holds, watchdog renewals, releases, speed smoothing, and automatic freight yielding while protecting manual player holds.
- **Fleet & Consist Management**: Query vehicle catalogs, rail depots, and current consists; buy, clone, add/remove units, edit consists, replace, assign to lines, send to depot, and sell trains.
- **Read-Only Default & Audit Logging**: Published packages disable write operations by default. Every mutating tool defaults to `dry_run=true`; actual execution requires `dry_run=false`, explicit `confirmation` + `reason`, and a mod write whitelist. Executed commands are recorded to `logs/dispatch/` (UTF-8 JSONL, credentials redacted).

---

## MCP Tools (59 Total)

Exposed via **Streamable HTTP** (`http://127.0.0.1:8766/mcp`, shared across multiple local clients) or **stdio**.

<details>
<summary>Expand all 59 MCP tools</summary>

### Rail Topology, World Catalog & Routes (13)

| Tool | Description |
| --- | --- |
| `get_bridge_status` | Check Loader/Controller shared-memory channels and live session status |
| `get_world_catalog_status` | Inspect snapshot timestamps, collector status, and entity counts |
| `get_full_network_topology` | Stations (with throats), switches, signals, and weighted directed topology edges |
| `get_rail_network` | Paginated rail network query (`summary` / `nodes` / `edges` / `stations` / `lines` / `depots`) |
| `get_train_routes` | Line stop sequences, primary/alternative platforms, load policies, and route-window topology mapping |
| `get_towns` / `get_town` | Town list and single town details |
| `get_industries` / `get_industry` | Industry list and single industry details |
| `get_stations` / `get_station` | Station group list and details |
| `get_lines` / `get_line` | Line list and details |

### Passenger & Freight Demand (3)

| Tool | Description |
| --- | --- |
| `get_cargo_types` | Cargo type IDs, keys, and display names |
| `get_line_demand` | Waiting/onboard passenger & freight volume, wait times, and OD stop pairs |
| `get_station_waiting_state` | Per-line waiting passengers and cargo at a station |

### Passenger Ticketing & Dynamic Diversion (3)

| Tool | Description |
| --- | --- |
| `get_passenger_ticketing_status` | Live passenger ticketing telemetry, per-stop queues, next-train seats, ETAs, and reservation stats |
| `get_passenger_ticketing_corridors` | Parallel corridor seat availability and diversion candidates across passenger rail lines |
| `configure_passenger_ticketing` | Toggle ticketing mode (`off` / `shadow` / `active`), detour thresholds, or line/OD allowlists |

### Periodic Timetabling & Station Dispatching (9)

| Tool | Description |
| --- | --- |
| `build_periodic_timetable` | Build conflict-free periodic timetables on physical track resources with `locked_plan_names` layering |
| `get_timetable_plan` | Read active periodic timetable plan for the current session |
| `get_station_dispatch_plan` | Inspect arrivals, departures, holds, and platforms at a specific station node |
| `get_timetable_calibration` | Compare measured section run times against scheduled timings |
| `calibrate_timetable_timings` | Hot-apply measured calibration timings to the active timetable |
| `start_station_dispatchers` | Start live station dispatchers (holds, releases, speed smoothing, freight yielding) |
| `stop_station_dispatchers` | Stop active dispatchers and safely release owned holds |
| `get_dispatcher_status` | Query running status, active holds, and diagnostics across plans |
| `get_dispatch_rules` | Read bundled dispatch rules from `skills/tpf2-dispatch/` |

### Train Telemetry, Stop Policies & Live Control (18)

| Tool | Description |
| --- | --- |
| `get_train_control_snapshot` | Real-time position, speed, limits, passenger/freight load, and route summary |
| `set_train_speed_limit` | Apply temporary speed limit on forward path window (`0–500 km/h`, `0` = stop) |
| `cancel_train_speed_limit` | Cancel a speed limit rule by `command_id` |
| `get_active_train_controls` | List unexpired active control rules in the current process |
| `hold_train_at_station` / `release_train_from_hold` | Timed station hold (`10–600 s`) or early release |
| `stop_train` / `resume_train` | Official stop flag (`5–120 s` auto-release) and resume |
| `reverse_train` / `get_train_direction` | Official train reversal and direction query |
| `set_line_stop_policy` | Configure load mode and min/max waiting time for a line stop |
| `add_line_stop_platform` / `remove_line_stop_platform` | Add or remove allowed platforms for a line stop |
| `move_train_distance` / `move_train_route` | Experimental forced movement along current or specified native route |
| `release_train_movement` / `get_train_movement` / `get_train_movement_context` | Release forced movement and inspect execution state/context |

### Rolling Stock & Fleet Management (13)

| Tool | Description |
| --- | --- |
| `get_rail_vehicle_catalog` | Available locomotives, EMUs, and wagons (length, top speed, capacity, cost) |
| `get_rail_depots` | Rail depot list and coordinates |
| `get_train_consist` | Current consist composition, total length, top speed, and capacity |
| `get_vehicle_management_operation` | Execution status and postcondition verification for fleet commands |
| `buy_train` / `clone_train` | Purchase a new consist at a depot or clone an existing train |
| `assign_train_to_line` | Assign a train to a line and starting stop |
| `add_train_unit` / `remove_train_unit` | Add or remove individual cars/units from a consist |
| `edit_train_consist` / `replace_train` | Reconfigure consist or replace an entire train |
| `send_train_to_depot` / `sell_train` | Send train to depot or sell a train in depot |

</details>

---

## Installation & Quick Start

All commands below run from the **Mod installation root** (e.g., `...\Transport Fever 2\mods\tpf2_mcp_1\`). Currently supports **Windows x64** only; native DLLs must match the game version.

### 1. Install the Mod & Python Dependencies

1. **Get the Mod** (either option):
   - **Steam Workshop**: Subscribe to `tpf2mcp` directly on the Transport Fever 2 Steam Workshop;
   - **GitHub Release**: Download `tpf2mcp_1-release.zip` and extract it into your game's `mods/` folder.
2. Enable `tpf2mcp` in-game and load a save.
3. Install Python 3.11+ dependencies:

   ```powershell
   pip install -r mcp_server/requirements.txt
   ```

### 2. Start the MCP Server

```powershell
powershell -ExecutionPolicy Bypass -File .\start-mcp.ps1
# or directly: python mcp_server/start_http_server.py
```

- **Streamable HTTP endpoint**: `http://127.0.0.1:8766/mcp` (health check: `http://127.0.0.1:8766/health`)
- Use `--port` or `TPF2_MCP_HTTP_PORT` to customize port, `TPF2_MCP_HTTP_TOKEN` for Bearer auth, or `mcp_server/start_server.py` for stdio MCP.

### 3. Start the Local Railway Dispatch Workbench (UI)

```powershell
python ui/backend/start_api.py --host 127.0.0.1 --port 8765
# (or: python mcp_server/start_api.py)
```

Open **`http://127.0.0.1:8765/`** in your browser. Pre-built Vue 3 static assets are bundled inside the Mod — no Node.js installation required. Use the top-right **`中 / EN`** toggle to switch UI language at any time.

> For frontend development: `npm --prefix ui/frontend install && npm --prefix ui/frontend run dev` (`http://127.0.0.1:5173/`).

---

## Repository Layout

```text
TPF2Mcp/
├── tpf2_mod/              # In-game Lua Mod (collectors, command executor, Loader bootstrap)
├── native/tpf2_native/    # C++ Visual Studio solution (tpf2_loader & tpf2_controller)
├── mcp_server/            # Python MCP server, topology/timetable/corridor algorithms, dispatchers
├── ui/
│   ├── backend/           # FastAPI local Web API & static frontend hosting
│   └── frontend/          # Vue 3 + Vite railway dispatch workbench (zh/en i18n)
├── skills/tpf2-dispatch/  # Bundled AI dispatch rules and operational guidelines
├── tools/                 # Packaging, installation, map export, and diagnostic scripts
├── tests/                 # Automated Python regression test suite (700+ tests)
└── docs/                  # Architecture, deployment, and native telemetry docs
```

---

## Building from Source

1. Build `native/tpf2_native/tpf2_native.slnx` (Release / x64) with Visual Studio C++.
2. Run the packaging script from the repository root:

   ```powershell
   powershell -ExecutionPolicy Bypass -File .\tools\build\build-workshop-package.ps1
   ```

This builds the Vue 3 production bundle and outputs a clean `tpf2mcp_1/` Mod directory plus `tpf2mcp_1-release.zip` (read-only by default, excluding venvs, `node_modules`, logs, and local configs).

---

## Known Limitations

- On very large saves (100+ trains, 10k+ track edges), the first cold topology build when opening the Timetable view takes ~20–25 seconds; subsequent reads are cached (~50 ms).
- Switching saves or modifying tracks automatically invalidates stale timetables via session and topology-hash checks; click **Replan** in the UI or call `build_periodic_timetable` via MCP to regenerate.
- Actively developed; internal APIs and docs may evolve between releases.
