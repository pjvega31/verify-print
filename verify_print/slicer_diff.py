"""Differential slicer check: one slicer is the oracle for the other.

Idea (2026-11-27, from Anthropic's API migration to Rust): when two
implementations should agree, run both on the same input and turn every
disagreement into a permanent check, instead of a finding you discover once.
For verify_print that means: slice the same model with two "legs" (slicer +
profiles), compare what each one says the print costs, and when they disagree
explain WHERE the difference comes from.

A leg is (slicer, filament, process, machine). Typical uses:
  - cross-slicer:  Bambu Studio vs OrcaSlicer, same logical profile
                   (the oracle catches slicer/estimator disagreement)
  - cross-profile: same slicer, two profiles (e.g. canonical vs -accel500)
                   (the oracle catches a profile that drifted)

Every difference is reported as a *fingerprint*, never as a bare "they differ":
which metric, how much it differs, and which effective settings are behind it:
  1. totals      time, filament g / m, layers, max Z          (thresholded)
  2. features    per-feature time from the slicer's own result.json, plus the
                 effective acceleration and speed measured from the g-code
  3. settings    the post-inheritance settings that differ
                 (Metadata/project_settings.config of each sliced 3MF)
  4. attribution (optional, --attribute) counterfactual re-slices: leg A is
                 re-sliced with leg B's values for one settings group at a
                 time, so each group's share of the gap is MEASURED, not guessed.
                 A last run applies all groups together; what is left is the
                 residual that no setting explains (estimator disagreement).

Thresholds are module constants (see docs/slicer-diff.md for the data behind
them).
"""
from __future__ import annotations

import io
import json
import math
import re
import shutil
import subprocess
import tempfile
import zipfile
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Tuple

from verify_print._safezip import MemberTooLarge, read_member
from verify_print.slicer_simulate import (
    DEFAULT_BAMBU_BIN,
    DEFAULT_ORCA_BIN,
    _human_time,
    _parse_3mf_slice_info,
    _parse_slicer_output,
)

# ---------- thresholds (relative difference |B/A - 1|) ----------
TIME_WARN = 0.10
TIME_FAIL = 0.25
GRAMS_WARN = 0.03
GRAMS_FAIL = 0.08
LAYERS_FAIL = 0.02          # any layer difference is WARN; above 2 % is FAIL
FEATURE_MIN_SHARE = 0.05    # feature fingerprints only for features >= 5 % of leg-A time
FEATURE_SETTING_DELTA = 0.20  # effective accel/speed difference worth naming

SEVERITY_ORDER = {"PASS": 0, "INFO": 1, "WARN": 2, "FAIL": 3, "SKIP": 4}

# ---------- settings groups (for the settings diff and the counterfactuals) ----------
# Order matters: the first matching group wins.
_GROUPS: List[Tuple[str, re.Pattern]] = [
    ("accelerations", re.compile(r"(acceleration|accel_to_decel|jerk)")),
    ("cooling", re.compile(r"(fan|slow_down|layer_time|cooling|overhang_fan)")),
    ("volumetric flow", re.compile(r"(max_volumetric_speed|volumetric)")),
    ("speeds", re.compile(r"(_speed$|_speed_|^speed)")),
    ("layers", re.compile(r"^(layer_height|initial_layer_print_height|initial_layer_line_width)$")),
    ("walls and infill", re.compile(
        r"^(wall_loops|sparse_infill_density|sparse_infill_pattern|top_shell_layers|"
        r"bottom_shell_layers|top_shell_thickness|bottom_shell_thickness|"
        r"internal_solid_infill_pattern|top_surface_pattern|bottom_surface_pattern|"
        r"wall_generator|.*line_width)$")),
    ("supports", re.compile(r"^(enable_support|support_|tree_support)")),
    ("material", re.compile(r"^(filament_density|filament_diameter|filament_flow_ratio|"
                            r"filament_shrink|nozzle_diameter)")),
    ("surface", re.compile(r"(fuzzy_skin|seam|ironing)")),
    ("machine limits", re.compile(r"^machine_max_")),
]
# Keys that change between legs without changing the print (names, ids, paths…)
_IGNORE = re.compile(
    r"(^name$|_settings_id$|^inherits|^print_settings_id|^filament_settings_id|"
    r"^printer_settings_id|_id$|_ids$|^version$|^from$|^description$|^compatible_|"
    r"^different_settings_to_system$|^inherits_group$|_gcode$|^post_process$|"
    r"^filename_format$|^thumbnails|^upward_compatible_machine$|^setting_id$|"
    r"^print_compatible_printers$|^filament_vendor$|^default_print_profile$|"
    r"^default_filament_profile$|^bed_custom|^printer_model$|^printer_variant$|"
    r"^printable_area$|^bed_exclude_area$|^extruder_colour$|^filament_colour$|"
    r"^_flattened_from$|^instantiation$|^is_custom_defined$|^print_sequence$|"
    r"^printer_notes$|^filament_notes$|^notes$|^wipe_tower_x$|^wipe_tower_y$)"
)


def group_of(key: str) -> Optional[str]:
    if _IGNORE.search(key):
        return None
    for name, pat in _GROUPS:
        if pat.search(key):
            return name
    return "other"


# ---------- data ----------


@dataclass
class Leg:
    label: str
    slicer: str                     # "bambu" | "orca"
    filament: Path
    process: Path
    machine: Path
    slicer_bin: Optional[str] = None

    def bin(self) -> str:
        if self.slicer_bin:
            return self.slicer_bin
        return DEFAULT_BAMBU_BIN if self.slicer == "bambu" else DEFAULT_ORCA_BIN

    def describe(self) -> str:
        return f"{self.slicer} · {Path(self.process).stem} · {Path(self.filament).stem}"


@dataclass
class FeatureStats:
    length_mm: float = 0.0
    feed_x_len: float = 0.0          # sum(F mm/s * length)
    accel_x_len: float = 0.0         # sum(accel * length)
    accel_len: float = 0.0           # length that had a known accel

    @property
    def speed(self) -> Optional[float]:
        return self.feed_x_len / self.length_mm if self.length_mm else None

    @property
    def accel(self) -> Optional[float]:
        return self.accel_x_len / self.accel_len if self.accel_len else None


@dataclass
class LegResult:
    leg: Leg
    ok: bool
    error: str = ""
    print_time_seconds: Optional[float] = None
    filament_grams: Optional[float] = None
    filament_meters: Optional[float] = None
    layer_count: Optional[int] = None
    max_z: Optional[float] = None
    slicer_version: str = ""
    feature_times: Dict[str, float] = field(default_factory=dict)   # from result.json
    features: Dict[str, FeatureStats] = field(default_factory=dict)  # from g-code
    settings: Dict[str, Any] = field(default_factory=dict)          # post-inheritance
    wall_seconds: float = 0.0


@dataclass
class Fingerprint:
    metric: str
    severity: str                    # PASS | INFO | WARN | FAIL
    a: Any
    b: Any
    delta: str                       # human, e.g. "+72.6 %" or "x1.73"
    sources: List[str] = field(default_factory=list)   # settings behind it
    note: str = ""


@dataclass
class Attribution:
    group: str
    keys: List[str]
    time_seconds: Optional[float]
    grams: Optional[float]
    share_of_time_gap: Optional[float]    # fraction of (B - A) closed by this group alone
    share_of_grams_gap: Optional[float]
    skipped: str = ""


@dataclass
class DiffReport:
    model: str
    a: LegResult
    b: LegResult
    verdict: str
    fingerprints: List[Fingerprint] = field(default_factory=list)
    settings_diff: Dict[str, List[Tuple[str, Any, Any]]] = field(default_factory=dict)
    attribution: List[Attribution] = field(default_factory=list)
    residual: Optional[Dict[str, Any]] = None
    notes: List[str] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return self.verdict in ("PASS", "INFO", "WARN")

    def format(self) -> str:
        L = [f"Slicer diff: {self.model}"]
        L.append(f"  A: {self.a.leg.label:<10s} {self.a.leg.describe()}" + (f"  [{self.a.slicer_version}]" if self.a.slicer_version else ""))
        L.append(f"  B: {self.b.leg.label:<10s} {self.b.leg.describe()}" + (f"  [{self.b.slicer_version}]" if self.b.slicer_version else ""))
        for r in (self.a, self.b):
            if not r.ok:
                L.append(f"  {r.leg.label}: {r.error}")
        if self.verdict == "SKIP":
            L.append("  SKIP — no comparison (this is NOT a pass)")
            for n in self.notes:
                L.append(f"  note: {n}")
            return "\n".join(L)
        L.append("  fingerprints:")
        for h in self.fingerprints:
            src = f"  <- {'; '.join(h.sources)}" if h.sources else ""
            L.append(f"    [{h.severity:4s}] {h.metric:<26s} A={_fmt(h.a):>10s}  B={_fmt(h.b):>10s}  {h.delta:>9s}{src}")
            if h.note:
                L.append(f"           {h.note}")
        if self.settings_diff:
            n = sum(len(v) for v in self.settings_diff.values())
            L.append(f"  settings that differ (effective, post-inheritance): {n}")
            for g, items in self.settings_diff.items():
                shown = ", ".join(f"{k} {_short(va)}->{_short(vb)}" for k, va, vb in items[:6])
                more = f" (+{len(items) - 6})" if len(items) > 6 else ""
                L.append(f"    {g}: {shown}{more}")
        if self.attribution:
            L.append("  attribution (A re-sliced with B's values for one group):")
            for at in self.attribution:
                if at.skipped:
                    L.append(f"    {at.group:<20s} not tested: {at.skipped}")
                    continue
                t = _human_time(int(at.time_seconds)) if at.time_seconds else "?"
                st = f"{at.share_of_time_gap * 100:+.0f}% of time gap" if at.share_of_time_gap is not None else ""
                sg = f", {at.share_of_grams_gap * 100:+.0f}% of grams gap" if at.share_of_grams_gap is not None else ""
                L.append(f"    {at.group:<20s} -> {t:>11s}  {st}{sg}")
        if self.residual:
            L.append(f"  residual (A with ALL of B's settings vs B): {self.residual['summary']}")
        for n in self.notes:
            L.append(f"  note: {n}")
        L.append(f"  VERDICT: {self.verdict}")
        return "\n".join(L)


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return f"{v:.2f}" if abs(v) < 1000 else f"{v:.0f}"
    return str(v)


def _short(v: Any) -> str:
    if isinstance(v, list):
        uniq = list(dict.fromkeys(str(x) for x in v))
        v = uniq[0] if len(uniq) == 1 else ",".join(uniq)
    s = str(v)
    return s if len(s) <= 18 else s[:15] + "..."


# ---------- g-code fingerprint ----------

_FEATURE_RE = re.compile(r"^;\s*(?:FEATURE:|TYPE:)\s*(.+?)\s*$")
_LAYER_RE = re.compile(r"^;\s*(?:CHANGE_LAYER|LAYER_CHANGE)\b")
_M204_RE = re.compile(r"^M204\b(.*)")
_WORD_RE = re.compile(r"([A-Z])(-?[\d.]+)")


def gcode_fingerprint(lines: Iterable[str]) -> Tuple[Dict[str, FeatureStats], int, Optional[float]]:
    """Walk the g-code once: per feature, extrusion path length, length-weighted
    feedrate (mm/s) and length-weighted acceleration (mm/s^2, last M204 S/P in
    force). Also counts layer-change markers and the highest printed Z.

    Works for Bambu Studio 2.x and OrcaSlicer 2.x BBL-flavour g-code
    ("; FEATURE: Outer wall", "; CHANGE_LAYER", "M204 S5000") and for the
    generic Orca/Prusa flavour (";TYPE:Outer wall", ";LAYER_CHANGE").
    """
    stats: Dict[str, FeatureStats] = defaultdict(FeatureStats)
    feature = "Undefined"
    accel: Optional[float] = None
    feed = 0.0           # mm/s
    x = y = z = 0.0
    e_abs = 0.0
    relative_e = True
    relative_xyz = False
    layers = 0
    max_z_print: Optional[float] = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line[0] == ";":
            m = _FEATURE_RE.match(line)
            if m:
                feature = m.group(1)
            elif _LAYER_RE.match(line):
                layers += 1
            continue
        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        head = code.split(None, 1)[0]
        if head == "M83":
            relative_e = True
            continue
        if head == "M82":
            relative_e = False
            continue
        if head == "G90":
            relative_xyz = False
            continue
        if head == "G91":
            relative_xyz = True
            continue
        if head == "G92":
            w = dict(_WORD_RE.findall(code[3:]))
            if "E" in w:
                e_abs = float(w["E"])
            continue
        if head == "M204":
            w = dict(_WORD_RE.findall(code[4:]))
            v = w.get("S") or w.get("P")
            if v is not None:
                try:
                    accel = float(v)
                except ValueError:
                    pass
            continue
        if head not in ("G0", "G1", "G2", "G3"):
            continue
        w = {k: float(v) for k, v in _WORD_RE.findall(code[len(head):]) if _num_ok(v)}
        if "F" in w:
            feed = w["F"] / 60.0
        nx = x + w["X"] if relative_xyz and "X" in w else w.get("X", x)
        ny = y + w["Y"] if relative_xyz and "Y" in w else w.get("Y", y)
        nz = z + w["Z"] if relative_xyz and "Z" in w else w.get("Z", z)
        de = 0.0
        if "E" in w:
            if relative_e:
                de = w["E"]
            else:
                de = w["E"] - e_abs
                e_abs = w["E"]
        if head in ("G2", "G3") and ("I" in w or "J" in w):
            dist = _arc_length(x, y, nx, ny, w.get("I", 0.0), w.get("J", 0.0), head == "G2")
        else:
            dist = math.hypot(nx - x, ny - y)
        if de > 0 and dist > 0:
            s = stats[feature]
            s.length_mm += dist
            s.feed_x_len += feed * dist
            if accel is not None:
                s.accel_x_len += accel * dist
                s.accel_len += dist
            if max_z_print is None or nz > max_z_print:
                max_z_print = nz
        elif dist > 0 and de <= 0:
            s = stats["Travel"]
            s.length_mm += dist
            s.feed_x_len += feed * dist
            if accel is not None:
                s.accel_x_len += accel * dist
                s.accel_len += dist
        x, y, z = nx, ny, nz
    return dict(stats), layers, max_z_print


def _num_ok(v: str) -> bool:
    try:
        float(v)
        return True
    except ValueError:
        return False


def _arc_length(x0: float, y0: float, x1: float, y1: float, i: float, j: float, cw: bool) -> float:
    cx, cy = x0 + i, y0 + j
    r = math.hypot(i, j)
    if r == 0:
        return math.hypot(x1 - x0, y1 - y0)
    a0 = math.atan2(y0 - cy, x0 - cx)
    a1 = math.atan2(y1 - cy, x1 - cx)
    sweep = a0 - a1 if cw else a1 - a0
    while sweep <= 0:
        sweep += 2 * math.pi
    if abs(x1 - x0) < 1e-9 and abs(y1 - y0) < 1e-9:
        sweep = 2 * math.pi
    return r * sweep


# ---------- running one leg ----------


def build_leg_cmd(leg: Leg, model: Path, outdir: Path, *, orient: bool,
                  timeout_seconds: int,
                  process_override: Optional[Path] = None,
                  filament_override: Optional[Path] = None) -> List[str]:
    """Like slicer_simulate.build_slicer_cmd, but with --outputdir so the CLI
    also writes result.json (Bambu puts per-feature times there) and the plain
    plate_1.gcode next to the 3MF."""
    process = process_override or leg.process
    filament = filament_override or leg.filament
    cmd = [
        leg.bin(),
        "--load-filaments", str(filament),
        "--load-settings", f"{process};{leg.machine}",
        "--orient", "1" if orient else "0",
        "--arrange", "1",
        "--slice", "0",
    ]
    if leg.slicer == "bambu":
        cmd += ["--mstpp", str(max(30, timeout_seconds - 30)), "--skip-useless-pick"]
    cmd += ["--outputdir", str(outdir), "--export-3mf", "sliced.3mf", str(model)]
    return cmd


def run_leg(leg: Leg, model: Path, workdir: Path, *, orient: bool = False,
            timeout_seconds: int = 900,
            process_override: Optional[Path] = None,
            filament_override: Optional[Path] = None) -> LegResult:
    import time as _time

    res = LegResult(leg=leg, ok=False)
    if not Path(leg.bin()).exists():
        res.error = f"slicer binary not found: {leg.bin()}"
        return res
    outdir = workdir
    outdir.mkdir(parents=True, exist_ok=True)
    cmd = build_leg_cmd(leg, model.resolve(), outdir, orient=orient, timeout_seconds=timeout_seconds,
                        process_override=process_override, filament_override=filament_override)
    t0 = _time.time()
    try:
        # slicer_guard: disk / output-size / time brake around the slicer process
        from verify_print import slicer_guard
        proc = slicer_guard.run(cmd, label=f"verify_print/diff:{leg.label}", timeout=timeout_seconds,
                                watch=[outdir], cwd=str(outdir))
    except subprocess.TimeoutExpired:
        res.error = f"slicer timed out after {timeout_seconds}s"
        return res
    except RuntimeError as e:   # SlicerGuardRefused / SlicerGuardKilled
        res.error = str(e)
        return res
    res.wall_seconds = _time.time() - t0
    result_json: Dict[str, Any] = {}
    try:
        result_json = json.loads((outdir / "result.json").read_text())
    except (OSError, json.JSONDecodeError):
        pass
    sliced = outdir / "sliced.3mf"
    if proc.returncode != 0 or not sliced.exists():
        res.error = (f"slicer exit {proc.returncode}: "
                     f"{result_json.get('error_string') or (proc.stdout + proc.stderr)[-300:].strip()}")
        return res
    res.ok = True
    read_leg_outputs(res, sliced, outdir, result_json)
    return res


def read_leg_outputs(res: LegResult, sliced_3mf: Path, outdir: Path, result_json: Dict[str, Any]) -> None:
    """Fill a LegResult from the slicer's artefacts (3MF + result.json + g-code)."""
    info = _parse_3mf_slice_info(sliced_3mf)
    res.print_time_seconds = info.get("print_time_seconds")
    res.filament_grams = info.get("filament_grams")
    res.filament_meters = info.get("filament_meters")

    plates = result_json.get("sliced_plates") or []
    if plates:
        ft = plates[0].get("feature_type_times") or {}
        res.feature_times = {k: float(v) for k, v in ft.items()}
        if res.print_time_seconds is None and plates[0].get("total_predication"):
            res.print_time_seconds = float(plates[0]["total_predication"])

    with zipfile.ZipFile(sliced_3mf) as zf:
        names = zf.namelist()
        if "Metadata/project_settings.config" in names:
            try:
                res.settings = json.loads(_read_settings(zf, "Metadata/project_settings.config"))
            except json.JSONDecodeError:
                res.settings = {}
        gnames = [n for n in names if n.endswith(".gcode")]
        if gnames:
            # stream: g-code can be hundreds of MB, never load it whole
            with zf.open(gnames[0]) as raw:
                _read_gcode(res, io.TextIOWrapper(raw, encoding="utf-8", errors="replace"))
            return
    plain = sorted(outdir.glob("plate_*.gcode"))
    if plain:
        with plain[0].open(encoding="utf-8", errors="replace") as fh:
            _read_gcode(res, fh)


def _read_settings(zf: zipfile.ZipFile, name: str) -> bytes:
    try:
        return read_member(zf, name)
    except MemberTooLarge:
        return b"{}"


def _read_gcode(res: LegResult, lines: Iterable[str]) -> None:
    """One streaming pass: fingerprint every move, keep only the first 30 and last
    400 lines for the header/footer summary."""
    head_lines: List[str] = []
    tail_lines: deque = deque(maxlen=400)

    def tee() -> Iterator[str]:
        for ln in lines:
            if len(head_lines) < 30:
                head_lines.append(ln)
            tail_lines.append(ln)
            yield ln

    feats, layers, zmax = gcode_fingerprint(tee())
    if head_lines:
        head = "\n".join(head_lines)
        m = re.search(r"(BambuStudio|OrcaSlicer)\s+([\d.]+)", head)
        if m:
            res.slicer_version = f"{m.group(1)} {m.group(2)}"
        m = re.search(r"total layer number:\s*(\d+)", head)
        if m:
            res.layer_count = int(m.group(1))
        m = re.search(r"max_z_height:\s*([\d.]+)", head)
        if m:
            res.max_z = float(m.group(1))
        tail = "\n".join(tail_lines)
        parsed = _parse_slicer_output(head, "")
        parsed.update(_parse_slicer_output(tail, ""))
        if res.print_time_seconds is None:
            res.print_time_seconds = parsed.get("print_time_seconds")
        if res.filament_grams is None:
            res.filament_grams = parsed.get("filament_grams")
        if res.layer_count is None:
            res.layer_count = parsed.get("layer_count")
    res.features = feats
    if res.layer_count is None and layers:
        res.layer_count = layers
    if res.max_z is None:
        res.max_z = zmax


# ---------- comparison ----------


def _rel(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or a == 0:
        return None
    return b / a - 1.0


def _sev(rel: Optional[float], warn: float, fail: float, missing: str = "WARN") -> str:
    """Severity of a relative gap. A value that could not be read (or is 0 on leg A)
    is never a pass: `missing` decides how loud that is."""
    if rel is None:
        return missing
    r = abs(rel)
    if r >= fail:
        return "FAIL"
    if r >= warn:
        return "WARN"
    return "PASS"


def _delta_str(rel: Optional[float]) -> str:
    if rel is None:
        return "n/a"
    if abs(rel) >= 0.5:
        return f"x{1 + rel:.2f}"
    return f"{rel * 100:+.1f} %"


def _norm(v: Any) -> Any:
    """Normalise a config value for comparison: lists of identical items collapse,
    numeric strings compare as numbers ('0.20' == '0.2')."""
    if isinstance(v, list):
        items = [_norm(x) for x in v]
        if items and all(i == items[0] for i in items):
            return items[0]
        return tuple(items)
    if isinstance(v, str):
        s = v.strip()
        try:
            return float(s.rstrip("%"))
        except ValueError:
            return s
    return v


def settings_diff(a: Dict[str, Any], b: Dict[str, Any]) -> Dict[str, List[Tuple[str, Any, Any]]]:
    out: Dict[str, List[Tuple[str, Any, Any]]] = defaultdict(list)
    for k in sorted(set(a) | set(b)):
        g = group_of(k)
        if g is None:
            continue
        if k not in a or k not in b:
            # a key only one slicer knows is not a difference we can act on
            continue
        if _norm(a[k]) != _norm(b[k]):
            out[g].append((k, a[k], b[k]))
    ordered = {name: out[name] for name, _ in _GROUPS if name in out}
    if "other" in out:
        ordered["other"] = out["other"]
    return ordered


# Which settings groups can move which metric (used to name sources when no
# counterfactual was run).
_DRIVERS = {
    "time": ["accelerations", "speeds", "volumetric flow", "cooling", "layers",
             "walls and infill", "supports", "surface", "machine limits"],
    "grams": ["walls and infill", "supports", "material", "layers"],
    "layers": ["layers"],
}

# Feature -> the setting keys that set its speed / acceleration.
_FEATURE_KEYS = {
    "Outer wall": ("outer_wall_speed", "outer_wall_acceleration"),
    "Inner wall": ("inner_wall_speed", "inner_wall_acceleration"),
    "Sparse infill": ("sparse_infill_speed", "sparse_infill_acceleration"),
    "Internal solid infill": ("internal_solid_infill_speed", "internal_solid_infill_acceleration"),
    "Top surface": ("top_surface_speed", "top_surface_acceleration"),
    "Bottom surface": ("initial_layer_speed", "initial_layer_acceleration"),
    "Bridge": ("bridge_speed", "bridge_acceleration"),
    "Overhang wall": ("overhang_4_4_speed", "outer_wall_acceleration"),
    "Gap infill": ("gap_infill_speed", "default_acceleration"),
    "Travel": ("travel_speed", "travel_acceleration"),
    "Support": ("support_speed", "default_acceleration"),
}


def _clean_feature_times(ft: Dict[str, float]) -> Dict[str, float]:
    """Bambu 2.8 result.json reports travel twice ("Travel" and "Undefined", within
    ~0.1 %), so the per-feature sum exceeds the total. Drop the duplicate."""
    out = dict(ft)
    t, u = out.get("Travel"), out.get("Undefined")
    if t and u and abs(t - u) <= 0.01 * max(t, u):
        out.pop("Undefined")
    return out


def _setting_str(s: Dict[str, Any], key: Optional[str]) -> Optional[str]:
    if not key or key not in s:
        return None
    return _short(s[key])


def _feature_sources(f: str, fa: Optional[FeatureStats], fb: Optional[FeatureStats],
                     sa: Dict[str, Any], sb: Dict[str, Any]) -> List[str]:
    """Name the effective acceleration / speed gap of one feature and the setting
    that sets it (falling back to default_acceleration when the per-feature key is
    absent, 0 = inherit, or a percentage of the default)."""
    out: List[str] = []
    skey, akey = _FEATURE_KEYS.get(f, (None, None))
    acc_a, acc_b = (fa.accel if fa else None), (fb.accel if fb else None)
    spd_a, spd_b = (fa.speed if fa else None), (fb.speed if fb else None)
    ra, rs = _rel(acc_a, acc_b), _rel(spd_a, spd_b)
    if ra is not None and abs(ra) >= FEATURE_SETTING_DELTA:
        keys = []
        for k in (akey, "default_acceleration"):
            va, vb = _setting_str(sa, k), _setting_str(sb, k)
            if va is not None and vb is not None and va != vb and k not in [x[0] for x in keys]:
                keys.append((k, va, vb))
        why = "; ".join(f"{k} {va}->{vb}" for k, va, vb in keys)
        out.append(f"effective accel {acc_a:.0f}->{acc_b:.0f} mm/s2" + (f" ({why})" if why else ""))
    if rs is not None and abs(rs) >= FEATURE_SETTING_DELTA:
        va, vb = _setting_str(sa, skey), _setting_str(sb, skey)
        why = f" ({skey} {va}->{vb})" if va is not None and vb is not None and va != vb else \
              " (same speed setting: limited by accel / volumetric flow / layer-time cooling)"
        out.append(f"effective speed {spd_a:.0f}->{spd_b:.0f} mm/s{why}")
    la, lb = (fa.length_mm if fa else None), (fb.length_mm if fb else None)
    rl = _rel(la, lb)
    if rl is not None and abs(rl) >= FEATURE_SETTING_DELTA:
        keys = [(k, _setting_str(sa, k), _setting_str(sb, k)) for k in _FEATURE_STRUCTURE.get(f, ())]
        why = "; ".join(f"{k} {va}->{vb}" for k, va, vb in keys if va is not None and vb is not None and va != vb)
        out.append(f"path {la / 1000:.1f}->{lb / 1000:.1f} m" + (f" ({why})" if why else ""))
    return out


# Feature -> settings that change HOW MUCH of it is printed (path length).
_FEATURE_STRUCTURE = {
    "Outer wall": ("wall_loops", "layer_height"),
    "Inner wall": ("wall_loops", "layer_height", "inner_wall_line_width"),
    "Sparse infill": ("sparse_infill_density", "sparse_infill_pattern", "sparse_infill_line_width"),
    "Internal solid infill": ("top_shell_layers", "bottom_shell_layers", "wall_loops"),
    "Top surface": ("top_shell_layers", "top_surface_pattern"),
    "Bottom surface": ("bottom_shell_layers", "bottom_surface_pattern"),
    "Support": ("enable_support", "support_type", "support_style"),
}


def compare(model: str, a: LegResult, b: LegResult) -> DiffReport:
    if not a.ok or not b.ok:
        missing = [r for r in (a, b) if not r.ok]
        rep = DiffReport(model=model, a=a, b=b, verdict="SKIP")
        for r in missing:
            rep.notes.append(f"leg {r.leg.label} did not slice: {r.error}")
        return rep

    rep = DiffReport(model=model, a=a, b=b, verdict="PASS")
    sd = settings_diff(a.settings, b.settings)
    rep.settings_diff = sd

    def sources_for(metric: str) -> List[str]:
        out = []
        for g in _DRIVERS[metric]:
            for k, va, vb in sd.get(g, [])[:3]:
                out.append(f"{k} {_short(va)}->{_short(vb)}")
        return out[:6]

    # totals
    rel_t = _rel(a.print_time_seconds, b.print_time_seconds)
    rep.fingerprints.append(Fingerprint(
        "total time", _sev(rel_t, TIME_WARN, TIME_FAIL, missing="SKIP"),
        _human_time(int(a.print_time_seconds)) if a.print_time_seconds else None,
        _human_time(int(b.print_time_seconds)) if b.print_time_seconds else None,
        _delta_str(rel_t), sources_for("time") if rel_t and abs(rel_t) >= TIME_WARN else []))
    rel_g = _rel(a.filament_grams, b.filament_grams)
    rep.fingerprints.append(Fingerprint(
        "filament (g)", _sev(rel_g, GRAMS_WARN, GRAMS_FAIL), a.filament_grams, b.filament_grams,
        _delta_str(rel_g), sources_for("grams") if rel_g and abs(rel_g) >= GRAMS_WARN else []))
    rel_m = _rel(a.filament_meters, b.filament_meters)
    rep.fingerprints.append(Fingerprint(
        "filament (m)", _sev(rel_m, GRAMS_WARN, GRAMS_FAIL), a.filament_meters, b.filament_meters,
        _delta_str(rel_m)))
    if a.layer_count is not None and b.layer_count is not None:
        dl = b.layer_count - a.layer_count
        rel_l = dl / a.layer_count if a.layer_count else None
        sev = "PASS" if dl == 0 else ("FAIL" if rel_l is not None and abs(rel_l) > LAYERS_FAIL else "WARN")
        note = ""
        if dl and a.max_z and b.max_z and abs(a.max_z - b.max_z) > 0.05:
            note = (f"max Z differs ({a.max_z:.2f} vs {b.max_z:.2f} mm): the legs did not print the "
                    f"same geometry/orientation — fix that before trusting any other fingerprint")
        rep.fingerprints.append(Fingerprint("layers", sev, a.layer_count, b.layer_count, f"{dl:+d}",
                                  sources_for("layers") if dl else [], note))

    # features: slicer's own per-feature time (Bambu result.json) + measured effective settings
    fta, ftb = _clean_feature_times(a.feature_times), _clean_feature_times(b.feature_times)
    tot_a = a.print_time_seconds or sum(fta.values())
    feats = sorted(set(fta) | set(ftb) | set(a.features) | set(b.features))
    rows = []
    for f in feats:
        ta, tb = fta.get(f), ftb.get(f)
        fa, fb = a.features.get(f), b.features.get(f)
        share = (ta / tot_a) if (ta and tot_a) else None
        dt = (tb - ta) if (ta is not None and tb is not None) else None
        rows.append((f, ta, tb, fa, fb, share, dt))
    rows.sort(key=lambda r: -abs(r[6] or 0))
    for f, ta, tb, fa, fb, share, dt in rows:
        timed = ta is not None and tb is not None
        if timed and (share is None or share < FEATURE_MIN_SHARE):
            continue
        srcs = _feature_sources(f, fa, fb, a.settings, b.settings)
        if timed:
            rel_f = _rel(ta, tb)
            sev = "INFO" if (rel_f is None or abs(rel_f) < TIME_WARN) else "WARN"
            if not srcs and sev == "INFO":
                continue
            rep.fingerprints.append(Fingerprint(
                f"time · {f}", sev, f"{ta / 60:.1f} min", f"{tb / 60:.1f} min",
                _delta_str(rel_f), srcs, f"{share * 100:.0f}% of A's time" if share else ""))
        elif srcs and fa and fb and fa.length_mm >= 1000:
            # no slicer timing for this feature (e.g. Orca has no feature_type_times):
            # still name a big effective-setting gap on a feature with real path length
            rep.fingerprints.append(Fingerprint(f"g-code · {f}", "INFO", None, None, "", srcs,
                                      f"{fa.length_mm / 1000:.1f} m of path; no per-feature time from the slicer"))

    # Only the totals decide the verdict. Feature rows explain WHERE a total moved;
    # on their own they are not a defect (a 10x accel change on a 2 % feature is
    # worth naming, not worth blocking a print).
    totals = [h for h in rep.fingerprints if not h.metric.startswith(("time ·", "g-code ·"))]
    sevs = [h.severity for h in totals]
    if "FAIL" in sevs:
        rep.verdict = "FAIL"
    elif "SKIP" in sevs:
        rep.verdict = "SKIP"     # time unreadable on a leg: nothing was really compared
        rep.notes.append("total time could not be read on one leg — comparison not made")
    else:
        rep.verdict = max(sevs, key=lambda s: SEVERITY_ORDER[s], default="PASS")
    if rep.verdict == "INFO":
        rep.verdict = "PASS"
    return rep


# ---------- counterfactual attribution ----------


def _patch_profile(src: Path, values: Dict[str, Any], dst: Path) -> List[str]:
    """Write a copy of a flat profile JSON with `values` applied to keys it already has.
    Returns the keys that were patched."""
    data = json.loads(Path(src).read_text())
    patched = []
    for k, v in values.items():
        if k in data:
            cur = data[k]
            if isinstance(cur, list) and not isinstance(v, list):
                v = [v] * len(cur)
            elif isinstance(cur, list) and isinstance(v, list) and len(v) != len(cur) and v:
                v = (v * len(cur))[: len(cur)]
            elif not isinstance(cur, list) and isinstance(v, list):
                v = v[0] if v else cur
            data[k] = v
            patched.append(k)
    data["name"] = f"{data.get('name', 'profile')}-cf"
    dst.write_text(json.dumps(data, indent=2, ensure_ascii=False))
    return patched


def attribute(rep: DiffReport, model: Path, workdir: Path, *, orient: bool = False,
              timeout_seconds: int = 900) -> None:
    """Re-slice leg A with leg B's effective values, one settings group at a time,
    then all at once. Only process/filament keys present in A's (flat) JSONs can be
    patched; machine keys are listed as not tested."""
    a, b = rep.a, rep.b
    if rep.verdict == "SKIP" or not rep.settings_diff:
        return
    try:
        proc_keys = set(json.loads(Path(a.leg.process).read_text()))
        fil_keys = set(json.loads(Path(a.leg.filament).read_text()))
    except (OSError, json.JSONDecodeError) as e:
        rep.notes.append(f"attribution skipped: cannot read leg A profiles ({e})")
        return
    gap_t = (b.print_time_seconds or 0) - (a.print_time_seconds or 0)
    gap_g = (b.filament_grams or 0) - (a.filament_grams or 0)
    all_proc: Dict[str, Any] = {}
    all_fil: Dict[str, Any] = {}

    for i, (group, items) in enumerate(rep.settings_diff.items()):
        proc_vals = {k: vb for k, va, vb in items if k in proc_keys}
        fil_vals = {k: vb for k, va, vb in items if k in fil_keys and k not in proc_keys}
        keys = [k for k, _, _ in items]
        if not proc_vals and not fil_vals:
            rep.attribution.append(Attribution(group, keys, None, None, None, None,
                                               skipped="keys live in the machine/system profile"))
            continue
        all_proc.update(proc_vals)
        all_fil.update(fil_vals)
        r = _cf_slice(a.leg, model, workdir / f"cf{i}", proc_vals, fil_vals, orient, timeout_seconds)
        if not r.ok:
            rep.attribution.append(Attribution(group, keys, None, None, None, None, skipped=r.error))
            continue
        st = ((r.print_time_seconds or 0) - (a.print_time_seconds or 0)) / gap_t if abs(gap_t) >= 1 else None
        sg = ((r.filament_grams or 0) - (a.filament_grams or 0)) / gap_g if abs(gap_g) >= 0.05 else None
        rep.attribution.append(Attribution(group, keys, r.print_time_seconds, r.filament_grams, st, sg))

    if all_proc or all_fil:
        r = _cf_slice(a.leg, model, workdir / "cf_all", all_proc, all_fil, orient, timeout_seconds)
        if r.ok:
            rt = _rel(b.print_time_seconds, r.print_time_seconds)
            rg = _rel(b.filament_grams, r.filament_grams)
            rep.residual = {
                "time_seconds": r.print_time_seconds,
                "grams": r.filament_grams,
                "rel_time_vs_b": rt,
                "rel_grams_vs_b": rg,
                "summary": (f"time {_human_time(int(r.print_time_seconds or 0))} vs B "
                            f"{_human_time(int(b.print_time_seconds or 0))} ({_delta_str(rt)}), "
                            f"grams {_delta_str(rg)}"
                            + (" — settings explain the gap" if rt is not None and abs(rt) < TIME_WARN
                               else " — part of the gap is NOT in the settings (estimator/slicer)")),
            }


def _cf_slice(leg: Leg, model: Path, outdir: Path, proc_vals: Dict[str, Any],
              fil_vals: Dict[str, Any], orient: bool, timeout_seconds: int) -> LegResult:
    outdir.mkdir(parents=True, exist_ok=True)
    proc_override = fil_override = None
    if proc_vals:
        proc_override = outdir / "process-cf.json"
        _patch_profile(leg.process, proc_vals, proc_override)
    if fil_vals:
        fil_override = outdir / "filament-cf.json"
        _patch_profile(leg.filament, fil_vals, fil_override)
    return run_leg(leg, model, outdir / "out", orient=orient, timeout_seconds=timeout_seconds,
                   process_override=proc_override, filament_override=fil_override)


# ---------- entry ----------


def diff_slice(model: Path | str, a: Leg, b: Leg, *, workdir: Optional[Path | str] = None,
               orient: bool = False, do_attribute: bool = False,
               timeout_seconds: int = 900, keep: bool = False) -> DiffReport:
    """Slice `model` with both legs and compare. Orientation is OFF by default:
    two slicers' auto-orient can pick different faces, which would make every
    other fingerprint meaningless."""
    model = Path(model)
    own_tmp = workdir is None
    work = Path(tempfile.mkdtemp(prefix="verify_print_diff_")) if own_tmp else Path(workdir)
    work.mkdir(parents=True, exist_ok=True)
    try:
        ra = run_leg(a, model, work / "A", orient=orient, timeout_seconds=timeout_seconds)
        rb = run_leg(b, model, work / "B", orient=orient, timeout_seconds=timeout_seconds)
        rep = compare(model.name, ra, rb)
        if do_attribute and rep.verdict != "SKIP":
            attribute(rep, model, work, orient=orient, timeout_seconds=timeout_seconds)
        if not orient:
            rep.notes.append("auto-orient off on both legs (same geometry in, same geometry sliced)")
        return rep
    finally:
        if own_tmp and not keep:
            shutil.rmtree(work, ignore_errors=True)


def report_to_dict(rep: DiffReport) -> Dict[str, Any]:
    def leg(r: LegResult) -> Dict[str, Any]:
        return {
            "label": r.leg.label, "slicer": r.leg.slicer, "slicer_version": r.slicer_version,
            "filament": str(r.leg.filament), "process": str(r.leg.process), "machine": str(r.leg.machine),
            "ok": r.ok, "error": r.error, "print_time_seconds": r.print_time_seconds,
            "filament_grams": r.filament_grams, "filament_meters": r.filament_meters,
            "layer_count": r.layer_count, "max_z": r.max_z, "feature_times": r.feature_times,
            "features": {k: {"length_mm": round(v.length_mm, 1),
                             "speed_mm_s": round(v.speed, 1) if v.speed else None,
                             "accel_mm_s2": round(v.accel) if v.accel else None}
                         for k, v in r.features.items()},
        }
    return {
        "model": rep.model, "verdict": rep.verdict, "passed": rep.passed,
        "a": leg(rep.a), "b": leg(rep.b),
        "fingerprints": [h.__dict__ for h in rep.fingerprints],
        "settings_diff": {g: [{"key": k, "a": va, "b": vb} for k, va, vb in items]
                          for g, items in rep.settings_diff.items()},
        "attribution": [at.__dict__ for at in rep.attribution],
        "residual": rep.residual, "notes": rep.notes,
    }
