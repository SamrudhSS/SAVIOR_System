import asyncio
import logging
import math
import os
from threading import Lock
from typing import Any

import polyline

logger = logging.getLogger("savior.routing")

GRAPHML_PATH = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data", "hubli-dharwad.graphml")
)

_graph_cache = None
_graph_cache_projected = None
_fallback_warned = False
_graph_load_lock = Lock()
_graph_projection_lock = Lock()

def _load_graph():
    """Load OSMnx graph from cache or download. Module-level singleton."""
    global _graph_cache
    if _graph_cache is not None:
        return _graph_cache
    with _graph_load_lock:
        if _graph_cache is not None:
            return _graph_cache
        return _load_graph_once()


def _load_graph_once():
    global _graph_cache
    if os.path.exists(GRAPHML_PATH):
        try:
            import osmnx as ox
            G = ox.load_graphml(GRAPHML_PATH)
            _graph_cache = G
            logger.info("Loaded OSMnx graph from cache (%d nodes, %d edges)", G.number_of_nodes(), G.number_of_edges())
            return G
        except Exception as e:
            logger.warning("Failed to load cached OSMnx graph (%s)", type(e).__name__)

    # Requests must never download a district graph. Provision the graph offline.
    logger.error("Routing graph is unavailable; using explicitly estimated routes")
    return None


def download_graph():
    """Explicit offline provisioning entry point, never called by routing."""
    global _graph_cache
    try:
        import osmnx as ox
        logger.info("Downloading OSMnx graph for Hubli-Dharwad, India...")
        G = ox.graph_from_place("Dharwad district, Karnataka, India", network_type="drive")
        G = ox.add_edge_speeds(G)
        G = ox.add_edge_travel_times(G)
        os.makedirs(os.path.dirname(GRAPHML_PATH), exist_ok=True)
        ox.save_graphml(G, GRAPHML_PATH)
        _graph_cache = G
        logger.info("OSMnx graph downloaded and cached (%d nodes, %d edges)", G.number_of_nodes(), G.number_of_edges())
        return G
    except Exception as e:
        logger.error("Failed to download OSMnx graph (%s)", type(e).__name__)
        return None


def _projected_lookup_graph(G):
    """Projected copy of G for meter-space nearest-node lookup.

    OSMnx searches projected graphs with scipy.cKDTree but requires
    sklearn's BallTree for unprojected (degree) graphs. Node IDs are
    identical in both graphs, so routing still runs on the original —
    only the nearest-node lookup uses the projected copy. Returns None
    if projection fails; callers fall back to degree-space lookup.
    """
    global _graph_cache_projected
    if _graph_cache_projected is not None:
        return _graph_cache_projected
    with _graph_projection_lock:
        if _graph_cache_projected is not None:
            return _graph_cache_projected
        return _projected_lookup_graph_once(G)


def _projected_lookup_graph_once(G):
    global _graph_cache_projected
    try:
        import osmnx as ox
        Gp = ox.project_graph(G)
        _graph_cache_projected = Gp
        logger.info("Projected OSMnx graph for nearest-node lookup (crs=%s)", Gp.graph.get("crs"))
        return Gp
    except Exception as e:
        logger.warning("Could not project OSMnx graph — nearest-node lookup stays in degrees (%s)", type(e).__name__)
        return None


async def compute_route(
    origin_lat: float, origin_lng: float,
    dest_lat: float, dest_lng: float,
) -> dict[str, Any] | None:
    """Compute road-aware route using OSMnx + NetworkX A* (no API key needed).
    Falls back to Haversine on any failure."""
    return await asyncio.to_thread(
        _compute_route_sync,
        origin_lat,
        origin_lng,
        dest_lat,
        dest_lng,
    )


def _compute_route_sync(
    origin_lat: float, origin_lng: float,
    dest_lat: float, dest_lng: float,
) -> dict[str, Any] | None:
    """Run graph loading, projection, and route search outside the event loop."""
    G = _load_graph()
    if G is None:
        logger.warning("OSMnx graph not available — using Haversine fallback")
        return _haversine_fallback(origin_lat, origin_lng, dest_lat, dest_lng)

    try:
        import osmnx as ox
        import networkx as nx

        Gp = _projected_lookup_graph(G)
        if Gp is not None:
            # Meter-space lookup (scipy cKDTree, no sklearn needed).
            # Node IDs match G, so the shortest path below still runs
            # on the original graph with its length/travel_time weights.
            import geopandas as gpd
            from shapely.geometry import Point

            pts = gpd.GeoSeries(
                [Point(origin_lng, origin_lat), Point(dest_lng, dest_lat)],
                crs="EPSG:4326",
            ).to_crs(Gp.graph.get("crs"))
            orig_node = int(ox.distance.nearest_nodes(Gp, [pts.iloc[0].x], [pts.iloc[0].y])[0])
            dest_node = int(ox.distance.nearest_nodes(Gp, [pts.iloc[1].x], [pts.iloc[1].y])[0])
        else:
            orig_node = ox.distance.nearest_nodes(G, origin_lng, origin_lat)
            dest_node = ox.distance.nearest_nodes(G, dest_lng, dest_lat)

        route = nx.shortest_path(G, orig_node, dest_node, weight="travel_time")

        edges = [min(G[u][v].values(), key=lambda edge: edge.get("travel_time", 1))
                 for u, v in zip(route[:-1], route[1:])]
        total_dist = sum(edge.get("length", 0) for edge in edges)
        total_time = sum(edge.get("travel_time", 1) for edge in edges)

        coords = []
        for (u, v), edge in zip(zip(route[:-1], route[1:]), edges):
            geometry = edge.get("geometry")
            points = list(geometry.coords) if geometry is not None else [(G.nodes[u]["x"], G.nodes[u]["y"]), (G.nodes[v]["x"], G.nodes[v]["y"])]
            # Edge geometry can be stored in either direction. Orient the chosen
            # edge to the same directed traversal used for ETA accounting.
            if abs(points[-1][0] - G.nodes[u]["x"]) + abs(points[-1][1] - G.nodes[u]["y"]) < abs(points[0][0] - G.nodes[u]["x"]) + abs(points[0][1] - G.nodes[u]["y"]):
                points.reverse()
            coords.extend((point[1], point[0]) for point in (points if not coords else points[1:]))
        if not coords:
            coords = [(G.nodes[n]["y"], G.nodes[n]["x"]) for n in route]
        encoded = _encode_polyline(coords)

        return {
            "distance_meters": round(total_dist),
            "duration_seconds": round(total_time),
            "encoded_polyline": encoded,
            "route_source": "road",
            "estimated": False,
        }
    except Exception as e:
        global _fallback_warned
        if not _fallback_warned:
            logger.warning("OSMnx routing failed (%s) — using Haversine fallback (further occurrences at debug level)", type(e).__name__)
            _fallback_warned = True
        else:
            logger.debug("OSMnx routing failed (%s) — using Haversine fallback", type(e).__name__)
        return _haversine_fallback(origin_lat, origin_lng, dest_lat, dest_lng)


def _haversine_fallback(
    lat1: float, lng1: float, lat2: float, lng2: float,
) -> dict[str, Any]:
    """Haversine great-circle distance with estimated drive time (40 km/h avg)."""
    R = 6371000  # Earth radius in meters
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lng2 - lng1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    distance = R * c
    estimated_speed = 11.11  # 40 km/h in m/s

    return {
        "distance_meters": round(distance),
        "duration_seconds": round(distance / estimated_speed),
        "encoded_polyline": "",
        "route_source": "haversine",
        "estimated": True,
    }


def _encode_polyline(coords: list[tuple[float, float]]) -> str:
    """Encode coordinate array to Google-encoded polyline format."""
    # polyline expects (latitude, longitude) tuples
    return polyline.encode(coords)


def decode_polyline_to_coords(encoded: str) -> list[tuple[float, float]]:
    """Decode an encoded polyline to list of (lat, lng) tuples."""
    return polyline.decode(encoded)  # type: ignore[arg-type]
