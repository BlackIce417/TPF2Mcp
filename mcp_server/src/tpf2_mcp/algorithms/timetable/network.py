"""Extract station-to-station sections. Never treat a guessed route as permission."""
from collections import defaultdict
from heapq import heappop, heappush
from math import ceil, isfinite
from typing import TypedDict


class StationNode(TypedDict):
    node_id: int
    throats: dict
    boundaries: list
    independent_tracks: dict


class SectionEdge(TypedDict):
    source: int
    target: int
    edges: list
    run: int
    gap: int


def key(location, direction, mode, vehicle, metric):
    return f'{location}|{direction}|{mode}|{vehicle}|{metric}'


def positive(x):
    if type(x) not in (float, int) or not isfinite(x) or x <= 0:
        raise ValueError('INVALID_SPEED_OR_LENGTH')
    return x


class Network:
    def __init__(self, topology, options):
        self.nodes = {n['id']: n for n in topology['nodes']}
        self.edges = {e['id']: e for e in topology['edges']}
        self.out = defaultdict(list)
        self.stations = {}
        self.options = options
        self._used_directed = set()
        for n, node in self.nodes.items():
            w = node.get('station_wrapper')
            if w is not None:
                self.stations[n] = StationNode(node_id=n, boundaries=w.get('ports', []),
                    throats={str(p['edge_id']):p['boundary_node_id'] for p in w.get('ports', [])},
                    independent_tracks=options.get('independent_tracks', {}).get(str(n),
                        w.get('independent_tracks', {})))
        for e in self.edges.values():
            if not isfinite(e['length_m']) or e['length_m'] < 0:
                raise ValueError('INVALID_LENGTH')
            self.out[e['from_node_id']].append(e)

    def path(self, a, b, route, index):
        if a not in self.stations or b not in self.stations or a == b:
            raise ValueError(f'UNRESOLVED_STATIONS {a}->{b}')
        supplied = route['line'].get('section_paths', {}).get(str(index))
        if supplied:
            path = [self.edges[i] for i in supplied]
            if [e['from_node_id'] for e in path]+[b] != [a]+[e['to_node_id'] for e in path]:
                raise ValueError('DISCONTINUOUS_ROUTE')
            return path, 'CONFIGURED'
        for train in route.get('trains', []):
            obs = train['observed_route']
            if obs.get('status') != 'MAPPED_WINDOW' or obs.get('fresh') is False:
                continue
            path = []
            for step in obs['steps']:
                if step['kind'] != 'edge':
                    if step['kind'] != 'station':
                        path = []
                    continue
                edge = self.edges[step['edge_id']]
                if edge['from_node_id'] == a:
                    path = []
                if edge['from_node_id'] == (path[-1]['to_node_id'] if path else a):
                    path.append(edge)
                    if edge['to_node_id'] == b:
                        for x in path:
                            if 'track_resource_id' in x:
                                self._used_directed.add((x['from_node_id'], x['to_node_id'], x['track_resource_id']))
                        return path, 'OBSERVED'
                else:
                    path = []
        queue, seen = [(0.0, a, ())], set()
        while queue:
            cost, n, ids = heappop(queue)
            if n in seen:
                continue
            seen.add(n)
            if n == b:
                chosen = [self.edges[i] for i in ids]
                for x in chosen:
                    if 'track_resource_id' in x:
                        self._used_directed.add((x['from_node_id'], x['to_node_id'], x['track_resource_id']))
                return chosen, 'INFERRED'
            for e in self.out[n]:
                res = e.get('track_resource_id')
                penalty = 50.0 if res is not None and (e['to_node_id'], e['from_node_id'], res) in self._used_directed else 0.0
                heappush(queue, (cost + e['length_m'] + penalty, e['to_node_id'], ids + (e['id'],)))
        raise ValueError(f'NO_ROUTE {a}->{b}')

    def expand(self, route, speed):
        stops = route['line']['stops']
        if len(stops) < 2:
            raise ValueError('INSUFFICIENT_STOPS')
        calls = []
        for i, stop in enumerate(stops):
            a = stop['topology_station_node_id']
            b = stops[(i+1)%len(stops)]['topology_station_node_id']
            path, origin = self.path(a, b, route, stop['stop_index'])
            section, blocks, block = [], [], 0
            for e in path:
                n = e['to_node_id']
                limit = e.get('speed_limit_kmh') or e.get('max_speed_kmh') or self.options.get('track_kmh', 200)
                block += 3.6*e['length_m']/min(speed, positive(limit))
                section.append(e)
                if self.nodes[n].get('type') == 'signal' or n in self.stations:
                    blocks.append(block)
                    block = 0
                if n not in self.stations:
                    continue
                segment = SectionEdge(source=a, target=n, edges=[x['id'] for x in section],
                    resources=[x.get('track_resource_id',x['id']) for x in section],
                    length_m=sum(x['length_m'] for x in section), provenance=origin,
                    run=max(1,ceil(sum(blocks))), gap=ceil(max(blocks)+self.options.get('safety_s',5)))
                calls.append((a, stop, segment))
                a, stop, section, blocks = n, None, [], []
        return calls
