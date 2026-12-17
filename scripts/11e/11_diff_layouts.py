"""
11e pipeline -- step 11: geometry diff between a staged re-extraction and the
live data/terrain/11e/*.json files.

Usage: E11_DATA=<staging data dir> python 11_diff_layouts.py
Matches files by name (staged takeAndHold-takeAndHold-A.json is compared
against the live battlefieldDominance-A.json, which predates the naming
convention). Prints one line per file: SAME, or what differs.

Tolerance: TOL inches on every coordinate. Re-extracting the same PDF art
gives sub-0.01" noise, a real terrain move is >= ~0.5".
"""
import json
import os
import re

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
LIVE = os.path.join(REPO, "data", "terrain", "11e")
STAGED = os.environ["E11_DATA"]
TOL = 0.15


def nums(d):
    return [float(x) for x in re.findall(r"-?\d+\.?\d*", d)]


def centroid(d):
    n = nums(d)
    xs, ys = n[0::2], n[1::2]
    return (sum(xs) / len(xs), sum(ys) / len(ys))


def match(a_list, b_list, key):
    """Greedy nearest-neighbour match; returns list of (a, b, dist) and unmatched."""
    pairs, used = [], set()
    for a in a_list:
        ka = key(a)
        best, bd = None, 1e9
        for j, b in enumerate(b_list):
            if j in used:
                continue
            kb = key(b)
            dd = ((ka[0] - kb[0]) ** 2 + (ka[1] - kb[1]) ** 2) ** 0.5
            if dd < bd:
                best, bd = j, dd
        if best is not None:
            used.add(best)
            pairs.append((a, b_list[best], bd))
    extra = [b for j, b in enumerate(b_list) if j not in used]
    return pairs, extra


def diff(live, new):
    out = []
    if abs(live["boardWidth"] - new["boardWidth"]) > TOL or abs(live["boardHeight"] - new["boardHeight"]) > TOL:
        out.append(f"board {live['boardWidth']}x{live['boardHeight']} -> {new['boardWidth']}x{new['boardHeight']}")
    if len(live["objectives"]) != len(new["objectives"]):
        out.append(f"objective count {len(live['objectives'])} -> {len(new['objectives'])}")
    pairs, _ = match(live["objectives"], new["objectives"], lambda o: (o["x"], o["y"]))
    for a, b, dd in pairs:
        if dd > TOL or a["type"] != b["type"]:
            out.append(f"objective {a['type']} ({a['x']:.1f},{a['y']:.1f}) -> {b['type']} ({b['x']:.1f},{b['y']:.1f})")
    for z1, z2 in zip(live["zones"], new["zones"]):
        p1, p2 = z1["points"], z2["points"]
        if len(p1) != len(p2) or any(abs(a - b) > TOL for q1, q2 in zip(p1, p2) for a, b in zip(q1, q2)):
            out.append(f"zone player {z1['player']} shape changed ({len(p1)} -> {len(p2)} pts)")
    for kind in ("areas", "pieces"):
        L, N = live[kind], new[kind]
        if len(L) != len(N):
            out.append(f"{kind} count {len(L)} -> {len(N)}")
        pairs, extra = match(L, N, lambda o: centroid(o["d"]))
        for a, b, dd in pairs:
            tag = a.get("label") or a.get("terrainType")
            if dd > TOL:
                c = centroid(a["d"])
                out.append(f"{kind[:-1]} {tag} at ({c[0]:.1f},{c[1]:.1f}) moved {dd:.2f}\"")
            elif kind == "pieces" and a["terrainType"] != b["terrainType"]:
                out.append(f"piece at {centroid(a['d'])} {a['terrainType']} -> {b['terrainType']}")
            else:
                na, nb = nums(a["d"]), nums(b["d"])
                if len(na) != len(nb) or max(abs(x - y) for x, y in zip(na, nb)) > TOL:
                    out.append(f"{kind[:-1]} {tag} at ({centroid(a['d'])[0]:.1f},{centroid(a['d'])[1]:.1f}) reshaped/rotated")
        for b in extra:
            out.append(f"new {kind[:-1]} at {centroid(b['d'])}")
    return out


if __name__ == "__main__":
    for fname in sorted(os.listdir(STAGED)):
        if not fname.endswith(".json"):
            continue
        live_name = "battlefieldDominance-A.json" if fname == "takeAndHold-takeAndHold-A.json" else fname
        live_path = os.path.join(LIVE, live_name)
        if not os.path.exists(live_path):
            print(f"{fname}: NO LIVE FILE")
            continue
        with open(live_path) as f:
            live = json.load(f)
        with open(os.path.join(STAGED, fname)) as f:
            new = json.load(f)
        res = diff(live, new)
        print(f"{fname}: {'SAME' if not res else 'CHANGED'}")
        for r in res:
            print("    " + r)
