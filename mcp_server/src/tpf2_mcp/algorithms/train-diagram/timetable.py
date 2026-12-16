import json
import heapq
import math
from dataclasses import dataclass, field
from pathlib import Path


# 武孝城际（汉口—孝感东）的排图参数，仅用于本地计算。
WUXIAO_MAX_SPEED_KMH = 200.0
WUXIAO_MAX_SPEED_MPS = WUXIAO_MAX_SPEED_KMH / 3.6


def load_topology() -> dict:
    """读取当前脚本所在目录下的临时拓扑文件。"""
    topology_path = Path(__file__).resolve().parent / "topology.temp.json"
    with topology_path.open("r", encoding="utf-8") as file:
        return json.load(file)


# 当前存档的武孝城际站序。使用车站 ID，避免同名车站匹配错误。
WUXIAO_STATION_IDS = (31005, 322378, 217987, 375411, 180906, 423262, 373891, 427894)


@dataclass
class StationNode:
    station_id: int
    display_name: str
    source_node_id: int


@dataclass
class StationEdge:
    from_station_id: int
    to_station_id: int
    length_m: float  # 权值：起点站出口边界到终点站入口边界的轨道长度
    source_edge_ids: list[int] = field(default_factory=list)


@dataclass
class StationTopology:
    nodes: dict[int, StationNode] = field(default_factory=dict)
    edges: list[StationEdge] = field(default_factory=list)
    max_speed_kmh: float = WUXIAO_MAX_SPEED_KMH
    source_topology_id: str | None = None
    warnings: list[str] = field(default_factory=list)


def _shortest_boundary_path(outgoing: dict, start: int, end: int,
                            station_nodes: set[int]) -> tuple[float, list[int]]:
    """Dijkstra：只走外层边，禁止借其他车站的合并节点抄近路。"""
    distances = {start: 0.0}
    previous = {}
    queue = [(0.0, start)]
    while queue:
        distance, node_id = heapq.heappop(queue)
        if distance != distances[node_id]:
            continue
        if node_id == end:
            path = []
            while node_id != start:
                node_id, edge_id = previous[node_id]
                path.append(edge_id)
            return distance, list(reversed(path))
        for edge in outgoing.get(node_id, []):
            target = edge["to_node_id"]
            if target in station_nodes and target not in (start, end):
                continue
            candidate = distance + edge["length_m"]
            if candidate < distances.get(target, math.inf):
                distances[target] = candidate
                previous[target] = (node_id, edge["id"])
                heapq.heappush(queue, (candidate, target))
    raise ValueError(f"站界之间没有不经过其他车站的路径：{start} -> {end}")


def extract_station_topology(
    topology: dict,
    station_ids: tuple[int, ...] | list[int] = WUXIAO_STATION_IDS,
    max_speed_kmh: float = WUXIAO_MAX_SPEED_KMH,
) -> StationTopology:
    """按站序，从完整拓扑提取站界间距离加权的双向车站图。

    只累加 topology['edges']，不计两端 wrapper.internal_edges。
    相邻站的两个方向独立查找最短物理路径；缺少路径时明确报错。
    双向边表示抽象物理连通，不代表已验证游戏上下行实际进路。
    默认站序仅适用于当前存档，其他存档应显式传入车站 ID。
    """
    if len(station_ids) < 2 or len(set(station_ids)) != len(station_ids):
        raise ValueError("站序必须包含至少两个不同车站，不能重复")
    if (isinstance(max_speed_kmh, bool) or not isinstance(max_speed_kmh, (int, float))
            or not math.isfinite(max_speed_kmh) or max_speed_kmh <= 0):
        raise ValueError("最大限速必须是有限正数，单位 km/h")
    nodes = {node["id"]: node for node in topology["nodes"]}
    if len(nodes) != len(topology["nodes"]):
        raise ValueError("原拓扑含重复节点 ID")
    result = StationTopology(max_speed_kmh=float(max_speed_kmh),
                             source_topology_id=topology.get("topology_id"))
    result.warnings.append("路径按最短物理距离选择，未核验列车实际上下行进路")
    selected_node_ids = set()
    for station_id in station_ids:
        matches = [node for node in nodes.values()
                   if station_id in node.get("station_ids", [])
                   and node.get("station_wrapper") is not None]
        if len(matches) != 1:
            raise ValueError(f"车站 {station_id} 无唯一已合并车站节点，找到 {len(matches)} 个")
        node = matches[0]
        if node["id"] in selected_node_ids:
            raise ValueError("两个选定车站属于同一个 wrapper，无法作为独立站界计算")
        selected_node_ids.add(node["id"])
        result.nodes[station_id] = StationNode(station_id, node["display_name"], node["id"])
        for warning in node["station_wrapper"].get("warnings", []):
            result.warnings.append(f"{node['display_name']}: {warning}")
    outgoing = {}
    edge_ids = set()
    for edge in topology["edges"]:
        length = edge["length_m"]
        if (isinstance(length, bool) or not isinstance(length, (int, float))
                or not math.isfinite(length) or length < 0):
            raise ValueError(f"轨道边 {edge['id']} 长度无效")
        if edge["id"] in edge_ids:
            raise ValueError(f"原拓扑含重复边 ID：{edge['id']}")
        edge_ids.add(edge["id"])
        if edge["from_node_id"] not in nodes or edge["to_node_id"] not in nodes:
            raise ValueError(f"轨道边 {edge['id']} 引用了缺失节点")
        outgoing.setdefault(edge["from_node_id"], []).append(edge)
    # 也阻止穿过未合并的第三方站台节点，避免中间站内距离被零成本跳过。
    station_nodes = {node["id"] for node in nodes.values()
                     if node.get("station_wrapper") is not None
                     or node.get("station_ids") or node.get("type") == "station"}
    for left, right in zip(station_ids, station_ids[1:]):
        for source, target in ((left, right), (right, left)):
            distance, path = _shortest_boundary_path(
                outgoing, result.nodes[source].source_node_id,
                result.nodes[target].source_node_id, station_nodes)
            result.edges.append(StationEdge(source, target, distance, path))
    return result


if __name__ == "__main__":
    topology = load_topology()
    station_topology = extract_station_topology(topology)
    print(f"车站图：{len(station_topology.nodes)} 个节点，{len(station_topology.edges)} 条有向边")
    print(f"排图最大限速：{station_topology.max_speed_kmh:g} km/h")
    for edge in station_topology.edges:
        source = station_topology.nodes[edge.from_station_id].display_name
        target = station_topology.nodes[edge.to_station_id].display_name
        print(f"{source} -> {target}: {edge.length_m:.2f} 米")
    for warning in station_topology.warnings:
        print(f"提示：{warning}")
