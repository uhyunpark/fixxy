# Pro-Q 4 black-box measurement procedure

Goal: settle every `[MEASURE]` item of `/home/claude/research/proq4-research.md` (sec. 9, M1-M5)
by rendering impulse responses through the real FabFilter Pro-Q 4 VST3 and comparing them with
fixxy EQ's own response (`proto/proq_units.py` + `proto/matched_kernel.py`, the verified protos the
C++ kernels are pinned to). One command per stage; no DAW, no manual bouncing.

Pieces:

| File | Role |
|---|---|
| `test/reference_plugin_host.cpp` (`ReferencePluginHost`) | `--dump-params`, `--batch`: loads the VST3, sets parameters by name and real value, reads latency, renders 32-bit float WAVs |
| `proto/proq4_param_map.json` | logical key -> candidate parameter names (aliases) and shape/mode/resolution display texts |
| `proto/proq4_measure_plan.py` | resolves names from the dump, writes `in/*.wav` + `plan.json` (the job list) |
| `proto/proq4_measure_analyze.py` | reads renders, latency-compensates, compares with fixxy, fits the unknowns (`--selftest` = verification gate) |

Nothing is hard-coded about Pro-Q's parameter names. The planner resolves them from the dump and
stops with the closest real names if it cannot.

## 0. Prerequisites (Mac)

Pro-Q 4 trial installed (VST3 normally at `/Library/Audio/Plug-Ins/VST3/FabFilter Pro-Q 4.vst3`).
FabFilter's trial needs no iLok. Open Pro-Q 4 once in any DAW first so the trial/licence dialog is
dismissed; the host cannot click UI. If a load ever blocks, the host exits with code 124 after its
watchdog timeout (default 120 s for the load, 240 s per job) instead of hanging.

```sh
cd ~/projects/sound
git status                       # kit files must be present (this branch)
./proto/.venv/bin/python proto/proq4_measure_analyze.py --selftest    # must print VERDICT: PASS
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build --target ReferencePluginHost -j 6
export HOST="$PWD/build/ReferencePluginHost_artefacts/Release/ReferencePluginHost"
test -x "$HOST" || HOST=$(find build -name ReferencePluginHost -type f -perm -u+x | head -1)
export PQ="/Library/Audio/Plug-Ins/VST3/FabFilter Pro-Q 4.vst3"
export KIT="$PWD/proto/out/proq4_kit"
mkdir -p "$KIT"
```

## 1. Parameter dump

```sh
"$HOST" --dump-params "$PQ" "$KIT/dump.json" --sample-rate 48000
```

Prints `wrote ... (N parameters, latency L samples)`. Quick look at what the host sees:

```sh
./proto/.venv/bin/python - <<'PY'
import json, os
d = json.load(open(os.environ["KIT"] + "/dump.json"))
for p in d["parameters"][:60]:
    print(p["index"], repr(p["name"]), p["default_text"], "|", p["min_text"], "..", p["max_text"])
PY
```

## 2. Plan

```sh
./proto/.venv/bin/python proto/proq4_measure_plan.py --dump "$KIT/dump.json" --out "$KIT" \
    --plugin "$PQ" --quick                  # ~110 jobs smoke run; drop --quick for the full ~435
```

Output lists `resolved parameters: used -> 'Band 1 ...'` etc. Check it.

- `ERROR: required parameter keys not found` -> the message names the closest real parameter
  names. Put the right ones into `proto/proq4_param_map.json` (`band_keys`, `band_templates`,
  `global_keys`) and rerun. Do not edit Python.
- `WARNING: shape 'X': none of [...] among displayed values` -> the plug-in calls that shape
  something else; add the real text to `shape_values` (same for `mode_values`, `resolution_values`).
- `SKIPPED: ... not resolved` -> that feature has no parameter the planner could find
  (Gain-Q, processing mode, resolution); the dependent cases are dropped. Fix the alias if the
  parameter exists under another name; Gain-Q and the modes are needed for M1-on and M5.

Grids (full): M1 Q {0.025..40} x gain {+-3,12,30} x Gain-Q off/on, bell slope {12..96}; M2 shelf
Q {0.025..10} x gain, slope {6,9,12,15,18,24,48,96}, Q x slope, null test; M3 low/high cut slope
{0,3,6,9,12,18,24,36,48,96,Brickwall} x Q {0.5..10}; M4 Tilt Shelf and Flat Tilt gain {+-6,12,30} x
Q {0.5,1,2}; M5 modes x 44.1/48/96 kHz + latency table; 3 sweep cross-checks. Fixed state per job:
Character Clean, Auto Gain off, Gain Scale 100 %, output 0 dB (set when those parameters resolve).
Input is a -6 dBFS unit impulse, 65536 samples (131072 at 96 kHz), stereo identical.

## 3. Render

```sh
"$HOST" --batch "$KIT/plan.json" --plugin "$PQ" 2>&1 | tee "$KIT/host.log" | tail -5
```

Writes `$KIT/out/<id>.wav` (32-bit float, plug-in channel count; length = input + reported latency)
and `$KIT/plan.results.json` (per job: status, latency before/after warm-up, the value text the
plug-in actually displays for every setting, read-backs, warnings). Already rendered jobs are
skipped on a rerun (resume); add `--overwrite` to redo, `--only SUBSTR` to run a subset.
Exit code 3 means some jobs failed; their `error` field says why (typically a display text the map
does not cover). ~435 jobs take minutes; Linear Phase Max jobs are the slow ones.

Per job the host: resets every parameter to its default, applies the settings in plan order,
pumps the event loop, prepares at the render sample rate, runs 0.5 s of silence for smoothing,
reads latency, renders. Numeric values are found by scanning/bisecting the displayed number; the
analysis uses the displayed (achieved) value, and lists any case where it differs by > 2 %.

## 4. Analyze

```sh
./proto/.venv/bin/python proto/proq4_measure_analyze.py --kit "$KIT" --plots | tee "$KIT/analysis.txt"
```

Writes `$KIT/analysis/{report.txt,cases.csv,summary.json,worst_cases.png}`.

## 5. What to send back

Small, text: `$KIT/analysis/report.txt`, `summary.json`, `cases.csv`, `$KIT/dump.json`,
`$KIT/plan.results.json`, `$KIT/host.log`. Also the plug-in version string (it is in `dump.json`).
Raw WAVs only if asked: `tar czf proq4_out.tgz -C "$KIT" out in` (a few hundred MB).

## 6. What each analysis decides

| Report line | Decides | Action if it differs |
|---|---|---|
| `M0` read-back table | default Q of a new shelf (0.3?), bell (1?), default slope per shape | fixxy new-band defaults |
| `VERDICT bell Q map` (Qscale, error vs fixxy) | whether Pro-Q Q = our RBJ Q x sqrt2 for the bell at all Q/gain, i.e. whether `proq_units.py` is right. Median scale within 2 % and rms < 0.1 dB = confirmed | change `q_internal`, bell kernel |
| `Gain-Q ON vs OFF` | Q_eff/Q_off and extra dB vs gain and Q | model the Gain-Q law (research G8) |
| bell slope block (m1s) | half-dB bandwidth, peak and skirt for 12-96 dB/oct bells (fixxy has none) | validate the order-M LP->BP bell (G2b) |
| `VERDICT shelf Q map` (`q_int_eff = k * Q^p`) | shelf Q convention. k = 0.7071, p = 1 means "same as bell" (research G1 provisional rule); other values give the exact map. The per-Q medians are listed too, so a non-power-law map can be tabulated | shelf Q map in `ProQUnits.h` |
| shelf slope block, over/dip, width, fractional position | how slope changes shelf shape, overshoot, and whether 9/15 dB/oct interpolate linearly in width | choose the fractional-slope rule (dB crossfade vs fractional order) |
| 6 dB/oct vs 12 dB/oct Q 0.422 null | whether the forum "100 dB null" is real at any gain | settles shelf Q low end |
| cut table + `VERDICT cut Q distribution` (`last`, `first`, `all`, `split`) | which cascade section(s) Q moves; `last` = fixxy's current rule (`BandResponse.h:123`) | change `planLowHighPassCascade` Q rule |
| fractional slopes (`w`, residual) | 3/9 dB/oct as a dB-crossfade of integer orders: `w` equal to the linear-in-order ideal and residual < 1 dB = crossfade is right; large residual = needs fractional-order poles. Slope 0 = flat? | slope interpolation rule |
| Brickwall line | stopband attenuation at 1/4..2 oct, passband ripple, -3 dB point | pick the Brickwall design (elliptic IIR vs FIR) |
| `VERDICT tilt convention` (`c`) | `c = 1`: Pro-Q gain is the total span (fixxy's +-g/2); `c = 2`: gain is per side (+-g), fixxy tilt must be fed 2 x gain; `c < 0`: opposite sign. `span/gain` column cross-checks | tilt gain mapping |
| `VERDICT flat tilt` | dB/oct per dB of gain (guess 0.2) and pivot offset | Flat Tilt shelf-chain design |
| `M5` table | host latency per mode/resolution/rate (Natural Phase value, linear 3072..66560 x fs/44100), whether reported latency equals the measured LF group delay, pre-ring energy, magnitude and latency-compensated phase vs the analog prototype | Natural Phase design and the decramping target at 44.1/48/96 kHz |
| per-group error table, `cases.csv` | max and rms dB error (20 Hz - 20 kHz) of fixxy for every case with a fixxy equivalent; `f-refit` is the error after a free +-4 % f0 fit (separates display rounding of frequency from a real shape error) | priorities for kernel work |
| SWEEP lines | sweep vs impulse magnitude; > 0.3 dB means level dependence (Gain-Q/dynamics/Character leaking in) | check the fixed state |

`n/a` in an error column means fixxy has no equivalent (slope on bells/shelves, fractional cut slopes,
Brickwall, Flat Tilt); those cases are characterised by the measured metrics instead.

Not covered (research M6-M8: dynamics, Character, Auto Gain) - they need level-dependent inputs,
not impulses.

## 7. Dry run without Pro-Q (already exercised)

The same chain runs against fixxy EQ's own VST3, whose parameters follow Pro-Q units:

```sh
"$HOST" --dump-params "build/EQ_artefacts/Release/VST3/fixxy EQ.vst3" /tmp/fx/dump.json
./proto/.venv/bin/python proto/proq4_measure_plan.py --dump /tmp/fx/dump.json --out /tmp/fx \
    --map proto/proq4_param_map_fixxy_eq.json --quick
"$HOST" --batch /tmp/fx/plan.json --plugin "build/EQ_artefacts/Release/VST3/fixxy EQ.vst3"
./proto/.venv/bin/python proto/proq4_measure_analyze.py --kit /tmp/fx
```

Expect errors near 0 dB for every case fixxy supports (that is the sanity check of host, planner
and analyzer together).
