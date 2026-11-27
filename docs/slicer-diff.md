# Slicer diff: where the thresholds come from

`verify-print slice --diff` slices one model with two legs and reports every difference as a fingerprint. This page holds the measurements behind its thresholds. All numbers: Bambu Studio 2.8.2 CLI, P1S 0.4 mm, the bundled `Volta-Tech-PETG-P1S-Standard` profile, auto-orient off.

## Noise: the same leg twice

Bambu Studio is deterministic up to a few seconds: re-slicing the same model with the same profiles moved the time by ≤ 0.15 % (at most 9 s on a 1 h 45 min print) and the grams by 0 %. Any gap above that is real.

## Signal: one realistic mistake at a time

Six real parts, each re-sliced with one setting changed. Each cell is the change in time (t) and grams (g) versus the base profile.

| Part (base) | accel 500/1500 (draft) | accel 6000 | outer wall −20 % | max vol. 15→12 | walls 3→2 | infill 15→20 % | layer 0.16 |
|---|---|---|---|---|---|---|---|
| display stand base — 121.8 min, 49.97 g | t +56 % | t +3.4 % | t +0.2 % | t +2.7 % | g −11.3 % | t +5.3 %, g +4.9 % | t +20 % |
| display topper — 53.6 min, 24.28 g | t +96 % | t +5.6 % | t +0.1 % | t +1.2 % | g −8.2 % | t +12.8 %, g +14.0 % | t +19 % |
| small cup — 25.4 min, 3.45 g | t +11.5 % | t +0.3 % | 0 % | 0 % | g −20.3 % | g +3.5 % | t +25 % |
| tall small cup — 35.3 min, 4.83 g | t +14.2 % | t +0.3 % | 0 % | 0 % | g −20.9 % | g +3.7 % | t +25 % |
| 3 small cups on one plate — 30.1 min, 10.29 g | t +64 % | t +2.4 % | 0 % | t +0.3 % | g −20.2 % | t +3.9 %, g +4.7 % | t +24 % |
| calibration coupon — 46.3 min, 23.73 g | t +129 % | t +8.7 % | t +0.6 % | t +5.6 % | g −8.4 % | t +7.3 %, g +4.8 % | t +13 % |

The layer-0.16 column also adds ~25 % more layers, which the layer check catches on its own.

## Thresholds

| Metric | Warn | Fail | Reason |
|---|---|---|---|
| time | ≥ 10 % | ≥ 25 % | Fail catches draft accelerations on every part not limited by layer cooling (+56…+129 %). Warn catches them on single small parts (+11.5 / +14.2 %), where minimum layer time hides most of the effect. Changes under 10 % (accel 6000, max vol. 12) leave room for slicer-vs-slicer disagreement. |
| grams | ≥ 3 % | ≥ 8 % | Warn catches +5 % infill on all six parts (+3.5…+14 %). Fail catches one wall fewer on all six (−8.2…−20.9 %). |
| layers | any difference | > 2 % | When max Z also differs, the report says the legs did not print the same geometry. |

Per-feature rows (≥ 5 % of leg A's time) are marked warn at ≥ 10 %, but they do not set the verdict: they show where the total moved. An effective acceleration, speed or path length is named when it differs by ≥ 20 %.

## Attribution works

With `--attribute`, draft accelerations versus the base profile came out as **100 % of the time gap from the `accelerations` group on all 7 models tried** (the 6 above plus a 4-colour 3MF project). The residual after applying every differing setting was within ±0.1 %. Mixing four mistakes on the display stand (draft accelerations, 2 walls, 20 % infill, outer wall −20 %) gave: accelerations 82 % of the time gap, walls and infill 6 % of the time gap and 100 % of the grams gap, speeds 0 %, residual 0.0 %. The shares need not add up to 100 %, because groups interact. That is why there is a final run with everything applied at once.

One lesson from the table: whether accelerations matter depends on whether minimum layer time is the bottleneck. One small cup barely notices draft accelerations, but three cups on the same plate take ×1.64.

## Not measured yet

The slicer-vs-slicer noise floor: Bambu Studio vs OrcaSlicer with identical effective settings. If that residual turns out above ~5 %, the time warn threshold needs to rise for cross-slicer runs. The attribution residual is exactly the number to look at.
