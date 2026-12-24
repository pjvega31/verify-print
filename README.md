# verify-print

**Find out why a print will take 17 hours before you press Print.**

`verify-print` opens a Bambu Studio or OrcaSlicer 3MF project and tells you which settings will multiply the print time: a filament profile capped at a crawl, extra-fine layers, dense infill, supports, or anything else the project changed from the stock profile. It reads the file directly, so it needs no slicer and runs on any OS.

```bash
pip install verify-print
verify-print project downloaded_model.3mf
```

![verify-print project blocking a 3MF whose custom filament profile is capped at 2 mm³/s, and warning about 0.08 mm layers, 40 % infill, 6 walls and supports](https://raw.githubusercontent.com/pjvega31/verify-print/main/docs/demo.svg)

<sub>Real output on a sample project: `python scripts/make_demo.py` builds the 3MF, runs the command and redraws this image.</sub>

It also checks the other things that can be verified on the computer before a print: the STL mesh, wall thickness, the CadQuery parameters behind a part, and a real headless slice with limits on time and filament. Every check is deterministic and returns a CI-friendly exit code.

Built and used in production at **Volta Tech PR**, a 3D-printing shop in Puerto Rico running a small print farm (Bambu Lab P1S, Prusa XL, Anycubic Kobra).

> *Español:* hecho y usado en producción en **Volta Tech PR**, Puerto Rico. `verify-print` revisa el modelo, los parámetros CAD y el perfil del slicer **antes** de imprimir, para no perder horas de impresión ni filamento. Las instrucciones de abajo están en inglés; los issues en español son bienvenidos.

## Why it exists

It came out of a real enclosure project at Volta Tech PR that went through four design iterations (v2.0 → v2.4). Each failed print cost 20–44 hours of printer time. Looking back, every one of those bugs was detectable on the computer first:

| Real bug | Check that catches it |
|---|---|
| Cable opening modelled on the front face instead of the back | not caught automatically yet (`orientation` only reads open-boundary meshes, see limitations) |
| Magnet pockets left a 0.2 mm floor that cracked | `thickness` (partial — see [design note](https://github.com/pjvega31/verify-print/blob/main/docs/thin-pocket-detection.md)) |
| A hollow filament profile fell back to 2 mm³/s volumetric speed: **44 h instead of 22 h** | `slice --min-speed`, `project` |
| 18 magnet parameters still defined after the magnet code was commented out | `params` |
| Alignment posts and magnet pockets indistinguishable in the slicer preview | `feature_color` (library) |
| 4 alignment posts not fused to the body: 5 disconnected shells | `mesh` |

## Install

```bash
pip install verify-print                  # mesh, params, info, thickness, orientation, slice, project, compare
pip install "verify-print[mesh-repair]"   # + PyMeshLab deep checks and repair
pip install "verify-print[cad]"           # + CadQuery feature-color export
pip install "verify-print[all]"           # everything, including pytest
```

To work on the code instead, clone the repo and run `pip install -e ".[dev]"`.

Python ≥ 3.9. Slicing uses **Bambu Studio 2.8** (default) or **OrcaSlicer 2.3** (`--slicer orca`) installed at the standard macOS path (`/Applications/…`). Slicing on Linux/Windows is not wired up yet — the mesh, params, info and 3MF-settings checks work everywhere.

## Quick start

```bash
# Before printing a downloaded 3MF: which settings will multiply the print time?
verify-print project model.3mf

# Same, plus a real slice of every plate (macOS + Bambu Studio): fail over 6 h, name the top-3 time sinks
verify-print project model.3mf --printer "Bambu Lab P1S 0.4 nozzle" --slice --max-hours 6

# A sliced file (.gcode.3mf) gets one more check: lettering and other details too thin
# to print as solids, read from the g-code itself (R13). --no-details skips it.
verify-print project plate_1.gcode.3mf

# Is the mesh printable? (watertight, consistent normals, disconnected shells, bbox, volume)
verify-print mesh part.stl

# Bbox, volume, build-volume fit and mass — no slicer needed
verify-print info part.stl --build-volume 256,256,256 --density 1.27

# Thin walls (inward ray casting)
verify-print thickness part.stl --threshold 0.8 --samples 1000

# Parameters defined but never used (orphans) or used but never defined (ghosts)
verify-print params params.py body.py lid.py

# Real slice with gates: fail if volumetric speed < 5 mm³/s or the print exceeds 24 h.
# The profiles and flatten.py live in the repo, not in the pip package: run this from a clone.
python3 profiles/bambu/flatten.py --all   # once: builds flat/ from your Bambu Studio install
B="$HOME/Library/Application Support/BambuStudio/system/BBL"
verify-print slice part.stl \
  --filament profiles/bambu/flat/Volta-PETG-Black.json \
  --process  profiles/bambu/flat/Volta-Tech-PETG-P1S-Standard.json \
  --machine  "$B/machine/Bambu Lab P1S 0.4 nozzle.json" \
  --min-speed 5.0 --max-hours 24

# Two slicers (or two profiles) should agree: slice the same part with both and
# get every difference as a fingerprint — metric, size, and the settings behind it.
# --attribute re-slices to measure how much of the gap each settings group explains.
verify-print slice part.stl --filament ... --process ... --machine ... --diff --attribute    # Bambu vs Orca
verify-print slice part.stl --filament ... --process A.json --machine ... --diff \
  --b-slicer bambu --b-process B.json --attribute                                           # profile A vs B

# A whole part folder: mesh check on every STL plus the parameter linter
# (add --filament/--process/--machine to slice too)
verify-print all my_part/

# Was the last change better or worse?
verify-print all my_part/ --json > before.json
verify-print all my_part/ --json > after.json
verify-print compare before.json after.json
```

Exit codes: `0` pass · `1` fail · `2` usage error · `3` skipped (`slice --diff` could not slice one leg — never a pass). Every subcommand accepts `--json`, and every report carries a `passed` boolean.

Every slice this tool starts runs under a brake that stops a runaway slicer before it fills the disk (see *Slicer brake* below). The same brake is installed as its own command for scripts that call the slicer directly:

```bash
slicer-guard --timeout 600 --watch out/ -- <your slicer command and its arguments>
```

`slicer-guard` returns the slicer's own exit code, or `97` refused to start (low disk) · `98` killed (output too big or disk too low) · `124` killed (time limit).

## What each check does

**Mesh (trimesh).** Watertight, consistent normals, valid volume, disconnected shells, bounding box, volume and centre of mass (`info` adds build-volume fit and a mass estimate). `thickness` samples wall thickness by inward ray casting (use the P5 percentile on noisy meshes). `orientation` (experimental) compares the normal of the largest open boundary with the one you expect.

**Mesh repair (PyMeshLab, optional).** Self-intersections, non-manifold edges and vertices, duplicate faces, open holes; `--repair` writes a repaired STL and re-validates it.

**Slicer simulation.** Runs the Bambu Studio or OrcaSlicer CLI and reads the real numbers: print time, grams, metres, layers, and the *effective* `filament_max_volumetric_speed` after profile inheritance. Optional gates: `--max-hours`, `--max-grams`, `--min-speed`. Accepts several STLs or a folder.

**Slicer diff (`slice --diff`).** One slicer is the oracle for the other. Each model is sliced by two *legs* (slicer + filament/process/machine) with auto-orient off on both, and every difference comes out as a fingerprint: totals (time, grams, metres, layers, max Z — the only rows that set the verdict), per-feature time from the slicer's own `result.json`, the effective acceleration, speed and path length per feature measured from the g-code, and the post-inheritance settings that differ. `--attribute` re-slices leg A with leg B's values one settings group at a time (accelerations, speeds, cooling, walls and infill…), then all together; what is left after that is the part of the gap no setting explains. Thresholds: time warn ≥ 10 % / fail ≥ 25 %, grams warn ≥ 3 % / fail ≥ 8 %, any layer difference warns. The data behind them is in [docs/slicer-diff.md](docs/slicer-diff.md).

**Slicer brake (`slicer_guard`).** A slicer CLI that gets stuck can write gigabytes before any time limit fires: this exists because one Bambu Studio process wrote 8.6 GB in 70 minutes and froze the machine. Every slicer call made by `slice`, `slice --diff` and `project --slice` now goes through it. It refuses to start with less than 10 GB free on the disk that holds your home folder, and while the slicer runs it kills it if it has written more than 1 GB, if free disk falls under 8 GB, or at the time limit. After a kill it deletes only the files that appeared or changed in the output folder during that run. A stopped slice is reported as a failed slice by `slice`, as a skipped leg by `slice --diff`, and as an R9 warning by `project --slice`. That warning does not change the verdict, so look for it when you rely on `--max-hours`. The limits are yours to move with `SLICER_GUARD_MIN_FREE_START_GB`, `SLICER_GUARD_MIN_FREE_RUN_GB` and `SLICER_GUARD_MAX_OUTPUT_MB`. Each run adds one line to a log: `~/Library/Logs/slicer-guard.log` on macOS, `~/.local/state/verify-print/slicer-guard.log` elsewhere; `SLICER_GUARD_LOG` sets another file, or `off`.

**3MF project gate.** Reads `project_settings.config` and `model_settings.config` and applies these rules:

| Rule | Looks for | Severity |
|---|---|---|
| R0 | No slicer settings in the file (a plain CAD export) | fail: nothing could be checked |
| R1 | Filament max volumetric speed below the floor for the nozzle (5 mm³/s at 0.4 mm and up, 0.5 mm³/s at 0.2 mm; `--min-speed` to set your own) | fail when a custom profile or the project set it; info when it is the stock profile's own value or the slot is not assigned to an object |
| R2 | Layer height < 0.16 mm | warn |
| R3 | Infill > 30 % or more than 4 walls | warn |
| R4 | Supports on | warn |
| R5 | Accelerations < 2000 mm/s² | warn |
| R6 | Fuzzy skin on | info |
| R7 | Every key the project changed versus the stock profile | info |
| R8 | Printer preset differs from `--printer` | warn |
| R9 | With `--slice`: plate time over `--max-hours`, with the top-3 features eating the time | fail |
| R13 | In a sliced file: a detail the slicer could only build as a single wall loop, with no inner wall and no infill | warn when it stands 1 mm or taller and is 30 % or more of that filament; info for a shallow inlay or a thin shell |

R2, R3, R4 and R6 also run on per-object overrides, which a project-wide check would miss. Only a fail changes the exit code. R10–R12 are numbers used by checks that are not released yet.

What R13 is for: a feature thinner than two wall loops still slices without a warning. The slicer lays one outer-wall loop round it, drops a gap-fill thread in the middle, and the plate preview looks like the model. Printed, it is a loose loop of filament. It came from a two-colour part whose lettering, modelled 1.1 mm deep, passed every settings rule and came off the part as threads. R13 reads the g-code stored in a sliced file, groups each filament's extrusions on each layer into islands, and reports the islands that hold nothing but outer wall and gap fill. It takes about a second per MB of g-code (`--no-details` skips it); g-code over 64 MB, or g-code it cannot parse, is reported as not checked. It warns on the file from that failed print. On 138 other sliced files sampled from our own shop it warned on 2 (not checked against the printed parts), gave only an info line on 83, and said nothing on 53: expect the info line often, and look at the part when it warns.

Why R1 asks where the number came from: stock profiles for 0.2 mm nozzles and flexible filaments legitimately run at 0.5–4 mm³/s, so a fixed threshold would block normal prints. The floors come from the stock Bambu Studio 2.8 filament profiles, where the 10th percentile is 6 mm³/s at 0.4 mm and 0.5 mm³/s at 0.2 mm.

**Parameter linter (AST).** Finds keys defined in a params dict but never read (orphans) and keys read but never defined (ghosts — a runtime crash waiting to happen). Dynamic access (`**DICT`, f-string keys) switches that dict to review mode instead of guessing.

**Feature colour (CadQuery, optional).** Exports each feature class as a separately coloured object (STLs + `colors.json`, or one GLTF/STEP), so posts and pockets look different in the slicer.

```python
from verify_print import check_mesh, lint_params, slice_stl
from verify_print.feature_color import export_features   # needs [cad]

export_features(
    {"body": (body, "#00BCD4"), "posts": (posts, "#FFD600"), "pockets": (pockets, "#E53935")},
    output_dir="out/", format="stls",
)
```

## Bundled slicer profiles

`profiles/bambu/src/` holds PETG overrides for a Bambu Lab P1S with a 0.4 mm nozzle. The Bambu Studio CLI does not resolve `inherits` in user JSON, so `flatten.py` merges them onto your locally installed Bambu system profiles into `flat/` — generated on your machine, not shipped, because those base profiles are Bambu's (AGPL-3.0). See [profiles/bambu/README.md](https://github.com/pjvega31/verify-print/blob/main/profiles/bambu/README.md) for the measured time differences and the CLI gotchas.

## Known limitations

- The project gate only understands Bambu Studio and OrcaSlicer projects. It tells stock presets from custom ones by name (`… @BBL …`), not by reading your installed profiles, so the verdict is the same on every machine; a custom preset that keeps the `@` suffix is treated as stock.
- Filament slots used only through painted colours are not detected as in use, so a slow profile there is reported as info, not fail.
- Mesh checks read STL only; the geometry inside a 3MF is not checked.
- Wall thickness samples faces at random, one ray per face, without weighting by area: a thin wall made of a few large triangles can be missed, and wedges or thin embossed details can fail. Raise `--samples`, and treat a fail as "look here", not as proof.
- `orientation` is experimental: it needs an open boundary, so on an ordinary watertight solid it reports "mesh is watertight" and fails. It cannot tell which face of a closed part a cut-out is on.
- Filament weight is 0 g when the profile has no density, which makes `--max-grams` inert.
- The project gate reads all plates; plain `slice` reads `plate_1` only.
- Slicer time estimates are typically ±15–30 % off real prints; no printer calibration is applied.
- Slicer binaries are looked up at macOS paths only.
- `slice --diff`: the slicer-vs-slicer noise floor (same settings, Bambu vs Orca) is not measured yet, so the time thresholds come from single-setting mistakes and Bambu's own run-to-run noise. Attribution patches only keys present in leg A's process/filament JSON; machine-profile keys are listed, not tested, and a group that mixes both is patched partially — the all-settings residual shows it. On a 3MF project the CLI replaces the process and filament 1 only.
- R13 only runs on a file that carries sliced g-code (a `.gcode.3mf` exported from the slicer). A project saved without slicing has nothing to read, and the output of `--slice` is not fed to it yet. It relies on the feature labels Bambu Studio and OrcaSlicer write into their g-code. It cannot see stringing, ooze or a bad spool: it answers only whether the slicer built a detail out of more than one loop.
- The slicer brake checks free space on the disk that holds the home folder, even if the output goes to another disk. Bytes written by the slicer process are measured on macOS only; elsewhere the brake sees only the growth of the output folder.
- The parameter linter does not resolve dict aliasing (`p = CASE; p["x"]`); this is an `xfail` test on purpose.
- `feature_color` works at CAD-authoring time only; it cannot re-colour an existing STL.

## Tests

```bash
pip install -e ".[dev]"
python -m pytest
```

The test suite needs no slicer installed (slicer output parsing and command building are unit-tested); PyMeshLab and CadQuery tests skip when those extras are missing. `scripts/replay_backtest.py` replays the tool over the git history of a CAD repo to see which commits it would have flagged.

## Contributing

Bug reports with the failing STL or 3MF attached are the most useful thing you can send — see [CONTRIBUTING.md](https://github.com/pjvega31/verify-print/blob/main/CONTRIBUTING.md).

## License

MIT — see [LICENSE](https://github.com/pjvega31/verify-print/blob/main/LICENSE). Optional extras keep their own licenses: PyMeshLab is GPL-3.0, CadQuery is Apache-2.0. Bambu Studio and OrcaSlicer (AGPL-3.0) are called as external programs, never bundled.

Maintained as time allows; issues and PRs are reviewed but response times vary.
