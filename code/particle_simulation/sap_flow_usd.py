#!/usr/bin/env python3
"""
sap_flow_usd.py

Turn a tree-skeleton PLY point cloud + a sap-flow CSV into an animated
Pixar USD (usdc) file where particles flow from the roots of the tree
up to its leaf tips. The animation speed of each particle is driven by
the measured sap flow in the CSV, so the result can be played back over
time in Blender.

Pipeline (one function per stage, see README.md for a walkthrough):

    load_ply          -> skeleton point cloud             (N, 3)
    build_graph       -> networkx graph of the skeleton   (points + edges)
    find_roots_tips   -> which endpoints are roots, which are leaves
    compute_paths     -> root-to-leaf route for every particle
    build_tracks      -> 3D position sequence for each particle
    load_flow_csv     -> measured flow table              (roots, time)
    simulate          -> particle positions per frame     list[(P, 3)]
                        (recycled streams, not one shot)
    export_usd        -> animated /mypoints in a usdc

Usage:
    python sap_flow_usd.py --skeleton skeleton.ply --flow flow.csv \
                           --out sap_flow.usdc [--num-roots 4] [--num-particles 200]

The flow CSV has one numeric column per root (same order as the
discovered roots, i.e. sorted by y, lowest first) - or a single column
with the overall sap flow rate, which is then applied to every branch.
An optional leading "time" column is ignored.  Flow values are used as
per-frame velocities along each track: a value of 0 freezes the
particles, larger values make them travel faster along the skeleton.
Particle positions are defined purely by the flow CSV plus the task
layout - there are no extra speed/spacing knobs.
"""

from __future__ import annotations

import argparse
import itertools
import json
import logging
import struct
from pathlib import Path
from plyfile import PlyData

import networkx as nx
import numpy as np

log = logging.getLogger("sap_flow_usd")


# ---------------------------------------------------------------------------
# Stage 1: read the PLY skeleton
# ---------------------------------------------------------------------------

# (format char, size in bytes) for the property types we care about
_PLY_TYPES = {
    "char": ("b", 1), "int8": ("b", 1),
    "uchar": ("B", 1), "uint8": ("B", 1),
    "short": ("h", 2), "int16": ("h", 2),
    "ushort": ("H", 2), "uint16": ("H", 2),
    "int": ("i", 4), "int32": ("i", 4),
    "uint": ("I", 4), "uint32": ("I", 4),
    "float": ("f", 4), "float32": ("f", 4),
    "double": ("d", 8), "float64": ("d", 8),
}


def load_ply(path: Path) -> np.ndarray:
    """Read vertex x/y/z from an ASCII or binary PLY file.

    Returns a (N, 3) float32 array. List properties (e.g. face indices)
    are skipped, so this works for both point clouds and meshes.
    """
    path = Path(path)
    raw = path.read_bytes()
    end = raw.find(b"end_header")
    if end < 0:
        raise ValueError(f"{path} is not a valid PLY file (no end_header)")
    nl = raw.find(b"\n", end)
    header = raw[:nl].decode("ascii", "replace")
    body = raw[nl + 1:]

    fmt, n_verts, props = None, 0, []
    in_vertex = False
    for line in header.splitlines():
        parts = line.split()
        if not parts:
            continue
        if parts[0] == "format":
            fmt = parts[1]
        elif parts[0] == "element":
            in_vertex = parts[1] == "vertex"
            if in_vertex:
                n_verts = int(parts[2])
        elif parts[0] == "property" and in_vertex:
            if len(parts) == 3:
                props.append((None, parts[1], parts[2]))          # plain
            elif len(parts) == 4 and parts[1] == "list":
                props.append((parts[2], parts[3], parts[4]))      # list
            else:
                raise ValueError(f"unsupported property line: {line}")

    if fmt is None or not n_verts:
        raise ValueError(f"{path}: no vertex element found in header")
    names = [p[2] for p in props]
    for i in range(len(names) - 2):
        if names[i:i + 3] == ["x", "y", "z"]:
            break
    else:
        raise ValueError(f"{path}: vertex element has no x/y/z properties")

    out = np.zeros((n_verts, 3), dtype=np.float32)
    if fmt == "ascii":
        toks = body.split()
        v, idx = 0, 0
        while v < n_verts and idx < len(toks):
            for count_type, val_type, name in props:
                if count_type is None:
                    val = float(toks[idx])
                    idx += 1
                    if name in ("x", "y", "z"):
                        out[v, "xyz".index(name)] = val
                else:
                    count = int(float(toks[idx]))
                    idx += 1 + count  # skip the list payload
            v += 1
        if v < n_verts:
            raise ValueError(f"{path}: only parsed {v} of {n_verts} ascii vertices")
        return out

    # ---- binary ----------------------------------------------------------
    endian = "<" if fmt == "binary_little_endian" else ">"
    if fmt not in ("binary_little_endian", "binary_big_endian"):
        raise ValueError(f"{path}: unsupported PLY format {fmt!r}")

    # stride = fixed bytes per vertex; list payloads handled per vertex
    stride = 0
    for count_type, val_type, name in props:
        if count_type is None:
            stride += _PLY_TYPES[val_type][1]
        else:
            stride += _PLY_TYPES[count_type][1]  # payload counted per vertex

    if len(body) < n_verts * stride:
        raise ValueError(f"{path}: binary body shorter than expected")

    for v in range(n_verts):
        base = v * stride
        off = 0
        for count_type, val_type, name in props:
            if count_type is None:
                ch, size = _PLY_TYPES[val_type]
                val = struct.unpack_from(endian + ch, body, base + off)[0]
                if name == "x":
                    out[v, 0] = val
                elif name == "y":
                    out[v, 1] = val
                elif name == "z":
                    out[v, 2] = val
                off += size
            else:
                cch, csize = _PLY_TYPES[count_type]
                _, vsize = _PLY_TYPES[val_type]
                count = struct.unpack_from(endian + cch, body, base + off)[0]
                off += csize + count * vsize
    return out


def write_ply(path: Path, points: np.ndarray) -> None:
    """Write points as an ASCII PLY (used by the test/convert helper)."""
    with open(path, "w") as f:
        f.write("ply\nformat ascii 1.0\n")
        f.write(f"element vertex {len(points)}\n")
        f.write("property float x\nproperty float y\nproperty float z\n")
        f.write("end_header\n")
        for x, y, z in points:
            f.write(f"{x} {y} {z}\n")


def place_trunk_base_at_origin(skeleton_points: np.ndarray) -> np.ndarray:
    """Move the whole skeleton so the base of the trunk sits at (0, 0, 0)."""
    # Carolina's trace was drawn off to one side of the scene origin, with its
    # lowest point about 3 m below Blender's ground plane, so the floor cut the
    # tree in half and it sat away from the center of the grid. Her trace
    # starts at the base of the trunk (no underground roots), so the lowest
    # point IS the trunk base: moving it to the origin stands the tree on the
    # ground, centered. We use that one point rather than the bounding-box
    # center because a lopsided canopy would otherwise push the trunk off
    # center.
    trunk_base_index = np.argmin(skeleton_points[:, 2])
    trunk_base_position = skeleton_points[trunk_base_index]
    # Subtracting creates a new array, so the caller's points stay untouched.
    return skeleton_points - trunk_base_position


# ---------------------------------------------------------------------------
# Stage 2: build the networkx graph from the point cloud
# ---------------------------------------------------------------------------

def _knn(points: np.ndarray, k: int, chunk: int = 512) -> np.ndarray:
    """Indices of the k nearest neighbours of every point (brute force,
    computed in row chunks so memory stays bounded)."""
    n = len(points)
    nn = np.empty((n, k), dtype=np.int64)
    for s in range(0, n, chunk):
        e = min(s + chunk, n)
        d = np.linalg.norm(points[s:e, None, :] - points[None, :, :], axis=2)
        d[np.arange(e - s), np.arange(s, e)] = np.inf  # exclude self
        nn[s:e] = np.argpartition(d, k - 1, axis=1)[:, :k]
    return nn


def build_graph(hand_drawn) -> nx.Graph:
    """Build network from plyData passed into the function, hand_drawn is a plyfile

    The original notebook fed hand-labelled polyline branches into the
    graph; a PLY point cloud has no ordering, so we connect each point
    to its k nearest neighbours.  k starts at `k` and is increased (up
    to `k_max`) until the graph is one connected component, so sparse
    skeleton exports still bridge across branch junctions.
    """
    

    g = nx.Graph()
    n=1
    mp = {}
    for edgei in range(hand_drawn["edge"].count):
        vertices = hand_drawn["edge"][edgei]
        for vi in vertices:
            point= hand_drawn["vertex"][vi]
            key = str(dict(x=point[0],y=point[1],z=point[2]))
            if mp.get(key,-1) !=-1:
                continue
            mp[key] =n
            n+=1



    #Path("all_data.json").write_text(json.dumps([json.loads(k.replace("'",'"')) for k in mp.keys()]))



    for edgei in range(hand_drawn["edge"].count):
        vertices = hand_drawn["edge"][edgei]
        start = hand_drawn["vertex"][vertices[0]]
        end = hand_drawn["vertex"][vertices[1]]
        sdict = dict(x=start[0],y=start[1],z=start[2])
        edict = dict(x=end[0],y=end[1],z=end[2])
        s_id = vertices[0]
        e_id = vertices[1]

       
        g.add_nodes_from([(int(s_id),sdict),(int(e_id),edict)])
        g.add_edge(s_id,e_id)

    return g


def find_tip_candidates(points: np.ndarray, angle: float = 60.0) -> np.ndarray:
    """Indices of 'dead-end' points: the two nearest neighbours sit in
    almost the same direction (small angle), which marks the end of a
    branch.  Interior points have neighbours on opposite sides (~180 deg).
    """
    nn2 = _knn(points, 2)
    a = points[nn2[:, 0]] - points
    b = points[nn2[:, 1]] - points
    cosang = (a * b).sum(1) / (
        np.linalg.norm(a, axis=1) * np.linalg.norm(b, axis=1) + 1e-12
    )
    ang = np.degrees(np.arccos(np.clip(cosang, -1.0, 1.0)))
    return np.where(ang < angle)[0]


# ---------------------------------------------------------------------------
# Stage 3: find the roots and leaf tips
# ---------------------------------------------------------------------------

def find_roots_tips(g: nx.Graph):
    """Split the dead-end tips into roots and leaf tips.

    Tips are sorted by their y (height) coordinate
    """
    # TODO figure out how to have this system behave correctly if we have multiple components


    components = nx.connected_components(g)




    components_and_timesteps =[]
    yvals = []
    for component in components:
        print("iterating over component,",component)
        # we need to look for all the points that only have one connection to another, these will be the tips of the tree (roots, and leaves)
        for n in component:
            if g.degree(n) ==1:
                attrs = nx.get_node_attributes(g,"y")
                # note that sometimes this above part needs to be added so the paths start at the right place
                #attrs = nx.get_node_attributes(g,"z")
                yvals.append([n,attrs[n]]) # add the node identifier n and the y coordinate to a yvals list
    
    #this will return only the y value when we sort the list
    def sorted(x):
        return x[1]
    
    # sort based on the y value element for each
    yvals.sort(key=sorted)
    
    
    # get the nodes below -1 y, they are the roots of the tree
    # NOTE when working with different 3d models this logic may need to change
    # generate shortest paths from them
    # add all of them to a list
    roots = [e[0] for e in yvals[:1]]
    
    # print("roots",roots)
    # the rest of the ids are the tips of the leaves
    tips = [e[0] for e in yvals[1:]]
    return roots, tips


# ---------------------------------------------------------------------------
# Stage 4: compute root-to-leaf paths
# ---------------------------------------------------------------------------

def compute_paths(g: nx.Graph, roots, tips) -> list[dict]:
    """Shortest path from every root to every leaf.

    Each entry is {"source", "target", "paths"} where "paths" is the
    list of (start_id, end_id) node pairs along the route - the same
    structure the notebook used.
    """
    paths = []
    skipped = 0
    for r, t in itertools.product(roots, tips):
        try:
            simple = nx.shortest_path(g, r, t)
        except nx.NetworkXNoPath:
            skipped += 1
            continue
        paths.append(
            {"source": r, "target": t, "paths": list(itertools.pairwise(simple))}
        )
    if skipped:
        log.warning("skipped %d unreachable root/tip pairs", skipped)
    log.info("computed %d root-to-leaf paths", len(paths))
    return paths


# ---------------------------------------------------------------------------
# Stage 5: build particle tracks
# ---------------------------------------------------------------------------

def build_tracks(g: nx.Graph, paths: list[dict]) -> list[np.ndarray]:
    """For each path, the ordered x/y/z positions a particle will follow."""
    xyz = np.array(
        [[g.nodes[i]["x"], g.nodes[i]["y"], g.nodes[i]["z"]] for i in g],
        dtype=np.float32,
    )
    # node id -> row index
    order = {n: i for i, n in enumerate(g)}
    tracks = []
    for p in paths:
        ids = [start for start, _ in p["paths"]]  # end of one pair starts the next
        tracks.append(np.asarray([xyz[order[i]] for i in ids]))
    return tracks


# ---------------------------------------------------------------------------
# Stage 6: read the sap flow CSV
# ---------------------------------------------------------------------------

def load_flow_csv(path: Path, num_roots: int) -> np.ndarray:
    """Read the flow table.

    Expected layout: one numeric column per root (same order as the
    discovered roots), rows = time frames - or a single numeric column
    with the overall sap flow rate, which is broadcast to every root.
    An optional first column named "time" is dropped.  Returns a
    (num_roots, T) float array.

    Uses pandas if available, plain csv module otherwise.
    """
    path = Path(path)
    try:
        import pandas as pd
        df = pd.read_csv(path)
        cols = list(df.columns)
        if cols and str(cols[0]).strip().lower() == "time":
            df = df.drop(columns=[cols[0]])
        flow = df.to_numpy(dtype=float).T  # (cols, rows) -> (roots, time)
    except ImportError:
        import csv
        with open(path, newline="") as f:
            rows = list(csv.reader(f))
        header, data = rows[0], rows[1:]
        if header and header[0].strip().lower() == "time":
            data = [r[1:] for r in data]
        flow = np.array(data, dtype=float).T
    n_cols = flow.shape[0]
    if n_cols == 1 and num_roots > 1:
        log.info("single flow column detected - applying it to all %d "
                 "roots", num_roots)
        flow = np.repeat(flow, num_roots, axis=0)
    elif n_cols != num_roots:
        raise ValueError(
            f"flow CSV has {n_cols} data columns but the skeleton has "
            f"{num_roots} roots (a single column is also accepted as a "
            "flow rate for all branches). Check --num-roots or the CSV "
            "layout."
        )
    log.info("loaded flow table: %d roots x %d frames", *flow.shape)
    return flow


# ---------------------------------------------------------------------------
# Stage 7: simulate the particle motion
# ---------------------------------------------------------------------------

def simulate(tracks: list[np.ndarray], root_of_track, flow: np.ndarray,
             speed: float = 1.0, spacing: float = 5.0) -> list[np.ndarray]:
    """Advance continuous streams of particles along the tracks.

    Each track carries a stream of particles, staggered along its path
    `spacing` skeleton points apart.  Every frame each particle
    advances by `speed * flow[root, frame]` skeleton steps; when a
    particle reaches the tip it is recycled back to the root, so new
    particles keep entering the tree for the whole run instead of the
    cloud only thinning out.  Positions are linearly interpolated
    between skeleton points so the motion is smooth.

    Returns a list with one (P, 3) float32 array per frame.
    """
    t_max = flow.shape[1]
    # drop degenerate tracks (need at least 2 points to travel along)
    keep = np.array([len(t) >= 2 for t in tracks])
    tracks = [t for t, k in zip(tracks, keep) if k]
    root_of_track = root_of_track[keep]
    n = len(tracks)

    actual = np.array([len(t) for t in tracks])
    starts = np.concatenate([[0], np.cumsum(actual)[:-1]])
    flat = np.concatenate(tracks).astype(np.float32)

    # one stream per track: staggered starting offsets along the path
    tidx_list, prog_list = [], []
    for i in range(n):
        m = max(1, int(np.ceil((actual[i] - 1) / spacing)))
        tidx_list.append(np.full(m, i, dtype=np.int64))
        prog_list.append(np.arange(m, dtype=np.float64) * spacing)
    tidx = np.concatenate(tidx_list)
    progress = np.concatenate(prog_list)

    plen = actual[tidx]                     # track length per particle
    pstart = starts[tidx]                   # offset into flat per particle
    rate_idx = root_of_track[tidx]          # which flow column drives it
    period = plen - 1                       # wrap range: root -> just before tip

    log.info("simulating %d particles across %d tracks "
             "(spacing %.1f points)", len(progress), n, spacing)
    if len(progress) > 200_000:
        log.warning("%d particles is a lot - consider a larger --spacing",
                    len(progress))

    time_steps = []
    for t in range(t_max):
        idx = np.minimum(progress.astype(np.int64), plen - 1)
        frac = progress - idx
        a = flat[pstart + idx]
        b = flat[pstart + np.minimum(idx + 1, plen - 1)]
        time_steps.append((a + (b - a) * frac[:, None]).astype(np.float32))
        # advance for the next frame; recycle particles that reached a tip
        progress = (progress + speed * flow[rate_idx, t]) % period
    log.info("simulated %d frames", t_max)
    return time_steps


# ---------------------------------------------------------------------------
# Stage 8: export the animated USD
# ---------------------------------------------------------------------------

def export_usd(time_steps: list[np.ndarray], out: Path, fps: float = 24.0,
               particle_width: float = 0.1) -> Path:
    """Write /mypoints (UsdGeom.Points) with one position value per frame."""
    from pxr import Usd, UsdGeom, Vt

    out = Path(out)
    stage = Usd.Stage.CreateNew(str(out))

    # Without these two settings USD assumes centimeters and Y-up, so Blender
    # shrank the tree to 1/100 size and tipped it 90 degrees on import.
    # Carolina's skeleton was traced in Blender: meters, with Z pointing up.
    UsdGeom.SetStageMetersPerUnit(stage, UsdGeom.LinearUnits.meters)
    UsdGeom.SetStageUpAxis(stage, UsdGeom.Tokens.z)

    pts = UsdGeom.Points.Define(stage, "/mypoints")

    # USD stores point size as "widths" (a diameter, in scene units, which are
    # meters now). Without it Blender falls back to a tiny default radius,
    # which is why the dots looked microscopic and needed a Set Point Radius
    # node. Every particle shares one size and the particle count never changes
    # between frames, so a single untimed value covers the whole animation. If
    # particles ever start entering and leaving mid-animation, this has to be
    # written per frame instead, to match each frame's count.
    particle_count = len(time_steps[0])
    pts.CreateWidthsAttr(Vt.FloatArray([particle_width] * particle_count))
    pts.SetWidthsInterpolation(UsdGeom.Tokens.vertex)

    points = pts.GetPointsAttr()

    t_end = len(time_steps) - 1
    stage.SetStartTimeCode(0)
    stage.SetEndTimeCode(t_end)
    stage.SetTimeCodesPerSecond(int(round(fps)))

    for i, arr in enumerate(time_steps):
        points.Set(time=i, value=Vt.Vec3fArray.FromNumpy(arr))

    stage.Save()
    log.info("wrote USD file: %s (%d frames @ %d fps)", out, t_end + 1, fps)
    return out


# ---------------------------------------------------------------------------
# Optional side outputs (kept from the notebook for web visualisation)
# ---------------------------------------------------------------------------

def export_json(time_steps: list[np.ndarray], out: Path) -> Path:
    """Web-prototyping format: list of frames of {x,y,z} objects."""
    payload = [
        [{"x": float(p[0]), "y": float(p[1]), "z": float(p[2])} for p in frame]
        for frame in time_steps
    ]
    out = Path(out)
    out.write_text(json.dumps(payload))
    log.info("wrote json: %s", out)
    return out


def export_obj_curves(g: nx.Graph, paths: list[dict], out_dir: Path) -> Path:
    """Write one .obj per root-to-leaf path (polyline visualisation)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    x_attr = nx.get_node_attributes(g, "x")
    y_attr = nx.get_node_attributes(g, "y")
    z_attr = nx.get_node_attributes(g, "z")

    for i, p in enumerate(paths):
        vmap, n = {}, 0
        for a, b in p["paths"]:
            for node_id in (a, b):
                if node_id in vmap:
                    continue
                vmap[node_id] = (n, x_attr[node_id], y_attr[node_id], z_attr[node_id])
                n += 1
        verts = "\n".join(
            f"v {x} {y} {z}" for _, x, y, z in vmap.values()
        )
        lines = "\n".join(
            f"l {vmap[a][0] + 1} {vmap[b][0] + 1}" for a, b in p["paths"]
        )
        (out_dir / f"curve_{i:04d}.obj").write_text(verts + "\n" + lines + "\n")
    log.info("wrote %d curve .obj files to %s", len(paths), out_dir)
    return out_dir


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def run(args) -> None:
    # 1 - skeleton points
    hand_drawn_ply = PlyData.read(args.skeleton)
    log.info("loaded %d skeleton points and %d skeleton edges from %s", hand_drawn_ply["vertex"].count,hand_drawn_ply["edge"].count, args.skeleton)


    # 2 - graph
    g = build_graph(hand_drawn_ply)
    log.info("built graph: %d nodes, %d edges", g.number_of_nodes(),
             g.number_of_edges())

    # 3 - roots / tips
    roots, tips = find_roots_tips(g )

    # 4 - paths
    paths = compute_paths(g, roots, tips)

    # 5 - tracks  (remember which root each track starts from)
    tracks = build_tracks(g, paths)
    track_dists, _ = compute_track_dists(tracks)
    root_index = {r: i for i, r in enumerate(roots)}
    root_of_track = np.array([root_index[p["source"]] for p in paths])

    # 6 - flow data
    flow = load_flow_csv(args.flow, len(roots))

    # 7 - simulation
    time_steps = simulate(tracks, track_dists, root_of_track, flow,
                          num_particles=args.num_particles)

    # 8 - usd output
    export_usd(time_steps, args.out, fps=args.fps,
               particle_width=args.particle_width)

    if args.out_json:
        export_json(time_steps, args.out_json)
    if args.obj_dir:
        export_obj_curves(g, paths, args.obj_dir)


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Map sap-flow CSV data onto a tree skeleton PLY and "
                    "emit an animated USD particle file for Blender."
    )
    ap.add_argument("--skeleton", required=True, type=Path,
                    help="PLY file with the tree skeleton point cloud")
    ap.add_argument("--flow", required=True, type=Path,
                    help="CSV with one numeric flow column per root, or a "
                         "single flow-rate column applied to all branches; "
                         "rows = frames")
    ap.add_argument("--out", default="sap_flow.usdc", type=Path,
                    help="output USD file (default: sap_flow.usdc)")
    # Default is 1 because Carolina's hand trace starts at the trunk base, so
    # it has a single true root. With the old default of 4, three branch tips
    # about 2 m up the tree were wrongly treated as roots. Use a single-column
    # flow CSV (e.g. test_flow_single.csv) with this default.
    ap.add_argument("--num-roots", type=int, default=1,
                    help="number of endpoints at the base to treat as roots "
                         "(default: 1, the trunk base)")
    ap.add_argument("--root-end", dest="root_end", choices=["low", "high"],
                    default="low",
                    help="which y end of the tree the roots are at: 'low' "
                         "= smallest y (default), 'high' = largest y. "
                         "Flip this if the particles run backwards over "
                         "the tree.")
    ap.add_argument("--k", type=int, default=4,
                    help="starting nearest-neighbour count used to connect "
                         "the skeleton (default: 4)")
    ap.add_argument("--k-max", dest="k_max", type=int, default=12,
                    help="k is increased up to this until the graph is "
                         "connected (default: 12)")
    ap.add_argument("--tip-angle", dest="tip_angle", type=float, default=60.0,
                    help="max angle (deg) between the two nearest "
                         "neighbours for a point to count as a branch tip "
                         "(default: 60)")
    ap.add_argument("--speed", type=float, default=1.0,
                    help="global speed multiplier on top of the flow values")
    # Default is 5 because with one root each tip has a single route, and the
    # average route on Carolina's trace is only ~17 points long: at the old
    # spacing of 20 most routes carried just one particle and the tree looked
    # empty.
    ap.add_argument("--spacing", type=float, default=5.0,
                    help="skeleton points between particles in each branch "
                         "stream (smaller = denser flow, default: 5)")
    ap.add_argument("--particle-width", dest="particle_width", type=float,
                    default=0.1,
                    help="diameter of each particle in meters (default: 0.1)")
    ap.add_argument("--fps", type=float, default=24,
                    help="frame rate written into the USD time period "
                         "(default: 24)")
    ap.add_argument("--out-json", type=Path, default=None,
                    help="also write the simulation as a json for web prototyping")
    ap.add_argument("--obj-dir", type=Path, default=None,
                    help="also write one .obj curve per root-to-leaf path here")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
    )
    run(args)


if __name__ == "__main__":
    main()
