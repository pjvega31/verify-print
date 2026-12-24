"""Tests for detail_check and the R13 rule that reads it.

The g-code is synthetic: a square body on filament 1 and a small rectangle standing in for
a letter on filament 2, written the way Bambu Studio / OrcaSlicer tag their output.
"""
import json
import zipfile
from pathlib import Path

from verify_print import project_check
from verify_print.detail_check import check_details, parse_runs
from verify_print.project_check import check_project

SETTINGS = {
    "printer_settings_id": "Bambu Lab P1S 0.4 nozzle",
    "print_settings_id": "0.20mm Standard @BBL X1C",
    "filament_settings_id": ["Bambu PLA Matte @BBL X1C", "Bambu PLA Matte @BBL X1C"],
    "filament_colour": ["#A03CF7", "#FFFFFF"],
    "filament_max_volumetric_speed": ["22", "22"],
    "layer_height": "0.2", "sparse_infill_density": "15%", "wall_loops": "2",
    "enable_support": "0", "default_acceleration": "10000", "outer_wall_acceleration": "5000",
    "fuzzy_skin": "none",
    "different_settings_to_system": ["", "", ""],
}

TWO_PART_MODEL = """<?xml version="1.0" encoding="UTF-8"?>
<config>
  <object id="3"><metadata key="name" value="Assembly"/>
    <part id="1"><metadata key="name" value="{a}"/><metadata key="extruder" value="1"/></part>
    <part id="2"><metadata key="name" value="{b}"/><metadata key="extruder" value="2"/></part>
  </object>
  <plate><metadata key="plater_id" value="1"/><model_instance><metadata key="object_id" value="3"/></model_instance></plate>
</config>"""


def _rect(x0, y0, w, h, e=0.05):
    pts = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h), (x0, y0)]
    return f"G1 X{pts[0][0]} Y{pts[0][1]}\n" + "".join(f"G1 X{x:.3f} Y{y:.3f} E{e}\n" for x, y in pts[1:])


def _lettered_gcode(letter_depth: float, layers: int = 6) -> str:
    """A 20 mm square body on filament 1 and a 6 mm wide letter on filament 2, same layers."""
    g = ["M83", "M620 S0A", "T0"]
    for n in range(layers):
        g += [f"; Z_HEIGHT: {0.2 * (n + 1):.1f}", "M620 S0A", "T0",
              "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", _rect(0, 0, 20, 20),
              "; FEATURE: Inner wall", "; LINE_WIDTH: 0.45", _rect(0.44, 0.44, 19.12, 19.12),
              "; FEATURE: Sparse infill", "; LINE_WIDTH: 0.45", "G1 X2 Y2\nG1 X18 Y18 E0.5",
              "M620 S1A", "T1",
              "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42", _rect(30, 0, 6, letter_depth)]
        if letter_depth >= 1.8:
            g += ["; FEATURE: Inner wall", "; LINE_WIDTH: 0.45", _rect(30.44, 0.44, 5.12, letter_depth - 0.88)]
            g += ["; FEATURE: Internal solid infill", "; LINE_WIDTH: 0.42",
                  f"G1 X31 Y{letter_depth / 2}\nG1 X35 Y{letter_depth / 2} E0.1"]
        else:
            g += ["; FEATURE: Gap infill", "; LINE_WIDTH: 0.33",
                  f"G1 X30.6 Y{letter_depth / 2}\nG1 X35.4 Y{letter_depth / 2} E0.05"]
    return "\n".join(g) + "\n"


def _sliced_3mf(path: Path, gcode, parts=("body.stl", "letters.stl")) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Metadata/project_settings.config", json.dumps(SETTINGS))
        zf.writestr("Metadata/model_settings.config", TWO_PART_MODEL.format(a=parts[0], b=parts[1]))
        if gcode is not None:
            zf.writestr("Metadata/plate_1.gcode", gcode)
    return path


def _r13(report):
    return [f for f in report.findings if f.rule == "R13"]


def test_letters_one_loop_deep_are_flagged(tmp_path: Path):
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", _lettered_gcode(1.1, layers=8)))
    r13 = _r13(r)
    assert len(r13) == 1 and r13[0].severity == "WARN" and r13[0].value == 1.0
    assert "filament 2" in r13[0].message and "8 of 8 islands" in r13[0].message
    assert "come out as threads" in r13[0].message
    d = r.plates[0].thin_details[0]
    assert d["thread_layers"] == 8 and 0.9 < d["approx_thickness_mm"] < 1.3
    assert r.passed, "R13 warns; it never blocks"


def test_solid_letters_pass(tmp_path: Path):
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", _lettered_gcode(2.0)))
    assert not _r13(r)
    assert r.plates[0].thin_details == []


def test_needs_more_than_a_couple_of_layers(tmp_path: Path):
    """The tip of a dome or of a letter is a single loop for a layer or two: not a finding."""
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", _lettered_gcode(1.1, layers=2)))
    assert not _r13(r)


def test_shallow_inlay_is_info_not_warn(tmp_path: Path):
    """Three or four layers of a one-loop colour let into a top surface: an inlay, not a thread."""
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", _lettered_gcode(1.1, layers=4)))
    r13 = _r13(r)
    assert len(r13) == 1 and r13[0].severity == "INFO" and "come out as threads" not in r13[0].message


def test_thin_shell_is_a_wall_not_threads(tmp_path: Path):
    """A hollow container with a 1.2 mm wall: two outer walls back to back all the way up."""
    g = ["M83", "M620 S0A", "T0"]
    for n in range(40):
        g += [f"; Z_HEIGHT: {0.2 * (n + 1):.1f}", "; FEATURE: Outer wall", "; LINE_WIDTH: 0.42",
              _rect(0, 0, 30, 30), _rect(0.78, 0.78, 28.44, 28.44),
              "; FEATURE: Gap infill", "; LINE_WIDTH: 0.33", _rect(0.4, 0.4, 29.2, 29.2)]
    r = check_project(_sliced_3mf(tmp_path / "shell.3mf", "\n".join(g) + "\n", parts=("shell.stl", "lid.stl")))
    r13 = _r13(r)
    assert len(r13) == 1 and r13[0].severity == "INFO" and "thin walls on 40 layers" in r13[0].message
    assert r.plates[0].thin_details[0]["thread_islands"] == 0


def test_project_without_gcode_says_nothing(tmp_path: Path):
    """A project saved without slicing carries no g-code: R13 has nothing to read."""
    r = check_project(_sliced_3mf(tmp_path / "unsliced.3mf", None))
    assert not _r13(r)
    assert r.plates[0].thin_details == [] and r.plates[0].detail_skipped is None


def test_gcode_over_the_limit_is_reported_as_not_checked(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(project_check, "MAX_DETAIL_GCODE_BYTES", 1024)
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", _lettered_gcode(1.1, layers=8)))
    r13 = _r13(r)
    assert len(r13) == 1 and r13[0].severity == "INFO" and "were not checked" in r13[0].message
    assert r.plates[0].thin_details == []


def test_unreadable_gcode_is_reported_as_not_checked(tmp_path: Path):
    """Downloaded files are untrusted: a broken number must not crash the gate."""
    r = check_project(_sliced_3mf(tmp_path / "part.3mf", "; Z_HEIGHT: not-a-number\nG1 X1 Y1 E1\n"))
    r13 = _r13(r)
    assert len(r13) == 1 and r13[0].severity == "INFO" and "could not be parsed" in r13[0].message


def test_parser_walks_arcs_and_first_filament_load():
    g = "M83\nM620 S1A\n; Z_HEIGHT: 0.2\n; FEATURE: Outer wall\n; LINE_WIDTH: 0.42\nG1 X10 Y0\nG3 X-10 Y0 I-10 J0 E1\n"
    runs = list(parse_runs(g))
    assert len(runs) == 1 and runs[0].tool == 1
    assert abs(runs[0].length - 31.416) < 0.1          # half a circle of radius 10, not its 20 mm chord


def test_supports_and_prime_tower_are_not_details():
    g = ("M83\nT0\n; Z_HEIGHT: 0.2\n; FEATURE: Support\n; LINE_WIDTH: 0.42\n" + _rect(0, 0, 3, 1)
         + "; FEATURE: Prime tower\n" + _rect(10, 0, 3, 1))
    assert check_details(g * 5) == []
