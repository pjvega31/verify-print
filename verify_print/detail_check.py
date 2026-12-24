"""Fine-detail check on sliced g-code: does each small feature print as a solid, or as a thread?

A feature thinner than two wall loops still slices without a warning: the slicer lays ONE
outer-wall loop round it, drops a gap-fill thread in the middle, and reports nothing. On the
plate preview it looks like the model. Printed, it is a loose loop of filament.

Origin: a two-colour part with lettering modelled 1.1 mm deep (0.6 mm into the wall, 0.5 mm
proud). Every letter on every layer came out as one 0.42 mm loop plus a 0.33 mm gap-fill
thread, part of it laid as overhang, and the printed letters came off as loose threads. Every
settings rule had passed that file.

What this reads is the g-code itself, layer by layer and filament by filament:

  * every continuous extrusion is a run, tagged with the slicer's own FEATURE and LINE_WIDTH;
  * runs of one filament that touch on one layer form an island (one letter, one cup);
  * an island is THREAD-ONLY when it holds no inner wall and no infill of any kind: nothing
    but outer wall, overhang wall and gap fill;
  * a thread-only island with more than 60 mm of wall is not a detail but a thin WALL (the
    1.2 mm shell of a hollow container): reported apart, as information, never as threads.

It needs only the standard library and numpy. It cannot see stringing, ooze or a bad spool:
those are not in the g-code. It answers one question exactly: did the slicer manage to build
this detail out of more than a single loop.
"""
from __future__ import annotations

import math
import re
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

import numpy as np

WALL = {"Outer wall", "Overhang wall", "Floating vertical shell"}
THIN = {"Gap infill"}
IGNORED = {"Prime tower", "Custom", "Skirt", "Brim", "Support", "Support interface",
           "Support transition", "Ironing", "Wipe tower", ""}
CELL = 0.45                 # mm; runs of one filament closer than about this are one island
DETAIL_MAX_WALL = 60.0      # mm of wall in one island; above it a one-loop island is a thin WALL (the
                            # shell of a hollow can, 66 mm round at its smallest), not a small detail
ARC_STEP = 0.15             # mm; chord length when a G2/G3 arc is walked

_AXIS = {a: re.compile(a + r"(-?\d*\.?\d+)") for a in "XYEIJ"}
_TOOL = re.compile(r"^T(\d+)\s*$")
_LOAD = re.compile(r"^M620 S(\d+)A")


@dataclass
class Run:
    tool: int
    z: float
    feature: str
    width: float
    pts: List[Tuple[float, float]]

    @property
    def length(self) -> float:
        p = np.asarray(self.pts)
        return float(np.linalg.norm(np.diff(p, axis=0), axis=1).sum())


@dataclass
class DetailReport:
    """Thread-only islands of one filament on one plate."""
    filament: int                       # 1-based, as Studio shows it
    islands: int                        # all islands of this filament
    thread_islands: int
    thread_layers: int
    z_range: Tuple[float, float]        # where the thread-only islands are
    thread_mm: float                    # extrusion inside thread-only islands
    total_mm: float                     # all extrusion of this filament (walls + fill)
    overhang_mm: float                  # of thread_mm, laid as overhang wall
    approx_thickness_mm: float          # median thickness of the thread-only islands
    thin_wall_islands: int = 0          # one-loop islands too long to be a detail: thin shells
    thin_wall_layers: int = 0
    thin_wall_thickness_mm: float = 0.0
    layers: List[float] = field(default_factory=list)

    @property
    def share(self) -> float:
        return self.thread_mm / self.total_mm if self.total_mm else 0.0


def _val(axis: str, code: str) -> Optional[float]:
    m = _AXIS[axis].search(code)
    return float(m.group(1)) if m else None


def parse_runs(gcode: str) -> Iterator[Run]:
    """Every continuous extrusion in a Bambu Studio / OrcaSlicer g-code, arcs walked."""
    tool, z, feat, width = 0, 0.0, "", 0.42
    x = y = 0.0
    absolute_e, last_e = False, 0.0
    cur: Optional[Run] = None
    for line in gcode.split("\n"):
        if not line:
            continue
        c0 = line[0]
        if c0 == ";":
            if line.startswith("; Z_HEIGHT:"):
                z = float(line.split(":", 1)[1])
            elif line.startswith("; FEATURE:"):
                feat = line.split(":", 1)[1].strip()
                if cur:
                    yield cur
                    cur = None
            elif line.startswith("; LINE_WIDTH:"):
                width = float(line.split(":", 1)[1])
                if cur:
                    yield cur
                    cur = None
            continue
        if c0 == "T":
            m = _TOOL.match(line)
            if m and int(m.group(1)) < 16:      # T255 / T1000 are Bambu's unload / special calls
                tool = int(m.group(1))
            continue
        if c0 == "M":
            m = _LOAD.match(line)
            if m and int(m.group(1)) < 16:      # the first filament is loaded before any T<n>
                tool = int(m.group(1))
            elif line.startswith("M82"):
                absolute_e = True
            elif line.startswith("M83"):
                absolute_e = False
            continue
        if c0 != "G":
            continue
        head = line[:3]
        if head == "G92":
            e = _val("E", line.split(";", 1)[0])
            if e is not None:
                last_e = e
            continue
        if head not in ("G1 ", "G0 ", "G2 ", "G3 "):
            continue
        code = line.split(";", 1)[0]
        nx, ny, ne = _val("X", code), _val("Y", code), _val("E", code)
        px, py = x, y
        if nx is not None:
            x = nx
        if ny is not None:
            y = ny
        if ne is None:
            de = 0.0
        elif absolute_e:
            de, last_e = ne - last_e, ne
        else:
            de = ne
        moved = nx is not None or ny is not None
        if moved and de > 0:
            if cur is None:
                cur = Run(tool, z, feat, width, [(px, py)])
            if head[1] in "23":
                cx, cy = px + (_val("I", code) or 0.0), py + (_val("J", code) or 0.0)
                a0, a1 = math.atan2(py - cy, px - cx), math.atan2(y - cy, x - cx)
                if head[1] == "2" and a1 >= a0:
                    a1 -= 2 * math.pi
                if head[1] == "3" and a1 <= a0:
                    a1 += 2 * math.pi
                rad = math.hypot(px - cx, py - cy)
                n = max(int(abs(a1 - a0) * rad / ARC_STEP), 2)
                for a in np.linspace(a0, a1, n)[1:-1]:
                    cur.pts.append((cx + rad * math.cos(a), cy + rad * math.sin(a)))
            cur.pts.append((x, y))
        elif moved and cur:
            yield cur
            cur = None
    if cur:
        yield cur


def _cells(run: Run) -> set:
    """Grid cells a run passes through, sampled finer than the cell."""
    p = np.asarray(run.pts)
    seg = np.diff(p, axis=0)
    n = np.maximum(np.ceil(np.linalg.norm(seg, axis=1) / (CELL / 2)).astype(int), 1)
    pts = [p[:1]] + [p[i] + seg[i] * (np.arange(1, k + 1) / k)[:, None] for i, k in enumerate(n)]
    ij = np.unique(np.floor(np.concatenate(pts) / CELL).astype(np.int64), axis=0)
    return {(int(a), int(b)) for a, b in ij}


def _islands(runs: List[Run]) -> List[List[Run]]:
    """Group the runs of one filament on one layer into islands: runs whose paths come within a cell."""
    parent = list(range(len(runs)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    owner: Dict[Tuple[int, int], int] = {}
    for i, r in enumerate(runs):
        for (a, b) in _cells(r):
            for da in (-1, 0, 1):
                for db in (-1, 0, 1):
                    j = owner.get((a + da, b + db))
                    if j is not None:
                        ri, rj = find(i), find(j)
                        if ri != rj:
                            parent[ri] = rj
            owner[(a, b)] = i
    groups: Dict[int, List[Run]] = defaultdict(list)
    for i, r in enumerate(runs):
        groups[find(i)].append(r)
    return list(groups.values())


def _by_layer(gcode: str) -> Iterator[Tuple[int, float, List[Run]]]:
    """(filament, z, runs) for each filament on each layer, released as soon as the g-code
    moves to another height. Holding one layer at a time keeps memory flat: holding every
    run of the file took about 70 times the size of the g-code.

    Runs of one filament at one height are grouped only while the g-code stays at that
    height. If a print comes back to it later (objects printed one after another), those
    runs form their own group; they belong to another object and could not touch anyway.
    """
    block: Dict[int, List[Run]] = {}
    z_now: Optional[float] = None
    for r in parse_runs(gcode):
        if r.feature in IGNORED or len(r.pts) < 2:
            continue
        if z_now is not None and r.z != z_now:
            for tool, runs in block.items():
                yield tool, z_now, runs
            block = {}
        z_now = r.z
        block.setdefault(r.tool, []).append(r)
    if z_now is not None:
        for tool, runs in block.items():
            yield tool, z_now, runs


def check_details(gcode: str) -> List[DetailReport]:
    """One DetailReport per filament that has at least one thread-only island."""
    acc: Dict[int, Dict[str, object]] = {}
    for tool, z, runs in _by_layer(gcode):
        a = acc.setdefault(tool, dict(islands=0, thread=0, zs=set(), thread_mm=0.0, total_mm=0.0,
                                      overhang_mm=0.0, thick=[], walls=0, wall_zs=set(), wall_thick=[]))
        for island in _islands(runs):
            a["islands"] += 1
            by: Dict[str, float] = defaultdict(float)
            area = 0.0
            for r in island:
                by[r.feature] += r.length
                area += r.length * r.width
            total = sum(by.values())
            a["total_mm"] += total
            if any(f not in WALL and f not in THIN for f in by):
                continue                                    # inner wall or some infill: a solid
            outer = sum(v for f, v in by.items() if f in WALL)
            if outer <= 0:
                continue
            if outer > DETAIL_MAX_WALL:                     # a loop this long is a shell, not a letter
                a["walls"] += 1
                a["wall_zs"].add(z)
                a["wall_thick"].append(2.0 * area / outer)
                continue
            a["thread"] += 1
            a["zs"].add(z)
            a["thread_mm"] += total
            a["overhang_mm"] += by.get("Overhang wall", 0.0)
            a["thick"].append(2.0 * area / outer)           # a strip of that area, half the loop long
    out = []
    for tool, a in sorted(acc.items()):
        if not a["thread"] and not a["walls"]:
            continue
        zs = sorted(a["zs"]) or [0.0]
        out.append(DetailReport(
            filament=tool + 1, islands=a["islands"], thread_islands=a["thread"], thread_layers=len(zs),
            z_range=(zs[0], zs[-1]), thread_mm=round(a["thread_mm"], 1), total_mm=round(a["total_mm"], 1),
            overhang_mm=round(a["overhang_mm"], 1),
            approx_thickness_mm=round(float(np.median(a["thick"])), 2) if a["thick"] else 0.0, layers=zs,
            thin_wall_islands=a["walls"], thin_wall_layers=len(a["wall_zs"]),
            thin_wall_thickness_mm=round(float(np.median(a["wall_thick"])), 2) if a["wall_thick"] else 0.0))
    return out
