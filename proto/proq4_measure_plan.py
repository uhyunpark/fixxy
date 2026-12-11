"""Pro-Q 4 BLACK-BOX MEASUREMENT KIT -- render planner (research sec. 9, M1-M5).

WHAT THIS DOES
  Turns the measurement recipe into a job list that `ReferencePluginHost --batch`
  executes against the real VST3 (one plug-in instance, one impulse-response WAV per
  setting).  proq4_measure_analyze.py then compares every render with fixxy EQ's own
  model (proto/proq_units.py + proto/matched_kernel.py) and fits the unknowns.

WHY PARAMETER NAMES ARE NOT HARD-CODED
  Nobody here has seen Pro-Q 4's host-visible parameter table.  The planner therefore
  needs a `--dump-params` JSON from the real plug-in, and resolves each logical key
  (band used/freq/gain/Q/shape/slope; global mode/resolution/Gain-Q/...) against the
  REAL names through the alias lists in proq4_param_map.json.  An unresolved required
  key aborts with the closest real names, so you fix the alias file, never the code.
  Shape / mode / resolution VALUES are sent as display text and matched by the host
  against the plug-in's own getText (so "Tilt Shelf" is whatever the plug-in calls it).
  Numeric values (freq, gain, Q, slope) are sent as REAL values; the host finds the
  normalized value by scanning + bisection on the displayed number, and reports the
  value actually achieved.  The analyzer compares against the achieved values.

CASES (meta.group)
  m0 defaults   new band per shape; read back default Q/slope (shelf default Q 0.3?)
  m1 bell       f=1k, Q x gain grid, Gain-Q off and on; slope grid at Q=1, +12 dB
  m2 shelves    Low/High shelf: Q grid @12 dB/oct, slope grid, Q x slope, 6 vs 12@Q.422 null
  m3 cuts       Low/High cut: slope x Q incl. 0/3/9 (fractional) and Brickwall
  m4 tilt       Tilt Shelf and Flat Tilt, gain convention and Q
  m5 modes      bell 15k +12 and high cut 15k/24 in Zero/Natural/Linear at 44.1/48/96,
                plus latency table (every mode/resolution at each rate)
  sweep         a few cases re-rendered with a log sweep (nonlinearity / dynamics check)

Run (repo root):
  ./proto/.venv/bin/python proto/proq4_measure_plan.py --dump proq4/dump.json --out proq4
"""
import argparse
import difflib
import json
import os
import re
import sys

import numpy as np
from scipy.io import wavfile

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_MAP = os.path.join(HERE, "proq4_param_map.json")
FS_LIST = (44100, 48000, 96000)
BASE_FS = 48000
IMPULSE_AMP = 0.5                    # -6 dBFS (research sec. 9)
GAIN_SHAPES = {"bell", "low_shelf", "high_shelf", "tilt", "flat_tilt"}
CUT_SHAPES = {"low_cut", "high_cut"}


def norm_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


# ------------------------------------------------------------ name resolution
class ResolveError(RuntimeError):
    pass


def resolve_names(dump, pmap):
    """logical key -> real parameter name in the dump (band 1 for band keys)."""
    names = [p["name"] for p in dump["parameters"]]
    by_norm = {}
    for n in names:
        by_norm.setdefault(norm_key(n), n)
    resolved, tried = {}, {}

    def lookup(candidates):
        for c in candidates:
            if norm_key(c) in by_norm:
                return by_norm[norm_key(c)]
        return None

    for key, aliases in pmap["band_keys"].items():
        cands = [t.format(n=1, key=a) for t in pmap["band_templates"] for a in aliases]
        tried[key] = cands
        hit = lookup(cands)
        if hit:
            resolved[key] = hit
    for key, aliases in pmap["global_keys"].items():
        tried[key] = list(aliases)
        hit = lookup(aliases)
        if hit:
            resolved[key] = hit

    missing = [k for k in pmap["required"] if k not in resolved]
    if missing:
        lines = ["required parameter keys not found in the dump: %s" % ", ".join(missing)]
        for k in missing:
            close = difflib.get_close_matches(tried[k][0], names, n=8, cutoff=0.3)
            lines.append("  %-7s tried %s\n          closest real names: %s" % (k, tried[k][:4], close))
        lines.append("Edit the alias lists in proq4_param_map.json (names above are real).")
        raise ResolveError("\n".join(lines))
    return resolved


def check_values(dump, resolved, pmap):
    """Soft validation: warn when a value alias list matches nothing the plug-in shows."""
    warns = []
    by_name = {p["name"]: p for p in dump["parameters"]}

    def shown(pname):
        p = by_name[pname]
        texts = [v["text"] for v in p.get("values", [])] + [s["text"] for s in p.get("samples", [])]
        return {norm_key(t) for t in texts}, texts

    def check(pname, table, what):
        seen, raw = shown(pname)
        for name, aliases in table.items():
            if not any(norm_key(a) in seen for a in aliases):
                warns.append("%s '%s': none of %s among displayed values %s" % (what, name, aliases, raw[:12]))

    if "shape" in resolved:
        check(resolved["shape"], pmap["shape_values"], "shape")
    if "mode" in resolved:
        check(resolved["mode"], pmap["mode_values"], "mode")
    if "resolution" in resolved:
        check(resolved["resolution"], pmap["resolution_values"], "resolution")
    return warns


# --------------------------------------------------------------- input signals
def write_wav(path, mono, fs):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    stereo = np.stack([mono, mono], axis=1).astype(np.float32)
    wavfile.write(path, int(fs), stereo)


def impulse(fs):
    n = 1 << (17 if fs > 50000 else 16)
    x = np.zeros(n)
    x[0] = IMPULSE_AMP
    return x


def log_sweep(fs, seconds=6.0, tail=2.0, f1=20.0):
    f2 = min(20000.0, 0.45 * fs)
    t = np.arange(int(seconds * fs)) / fs
    k = np.log(f2 / f1)
    x = 0.25 * np.sin(2 * np.pi * f1 * seconds / k * (np.exp(t / seconds * k) - 1.0))
    fade = int(0.02 * fs)
    x[:fade] *= np.linspace(0, 1, fade)
    x[-fade:] *= np.linspace(1, 0, fade)
    return np.concatenate([x, np.zeros(int(tail * fs))])


# ------------------------------------------------------------------- the plan
class Plan:
    def __init__(self, out_dir, resolved, pmap, quick):
        self.out_dir, self.res, self.pmap, self.quick = out_dir, resolved, pmap, quick
        self.jobs, self.ids, self.skipped, self.signals = [], set(), [], set()

    # --- setting builders -------------------------------------------------
    def _bool(self, key, on):
        vals = self.pmap["bool_values"]["on" if on else "off"]
        return {"param": self.res[key], "logical": key, "text": vals, "fallback_normalized": 1.0 if on else 0.0}

    def _text(self, key, aliases):
        return {"param": self.res[key], "logical": key, "text": aliases}

    def _real(self, key, value, unit):
        return {"param": self.res[key], "logical": key, "real": float(value), "unit": unit}

    def _globals(self, c):
        s = []
        for key, spec in self.pmap.get("fixed_globals", {}).items():
            if key.startswith("_") or key not in self.res:
                continue
            n0 = len(s)
            if "text" in spec:
                s.append(self._text(key, spec["text"]))
            elif "bool" in spec:
                s.append(self._bool(key, spec["bool"] == "on"))
            elif "real" in spec:
                s.append(self._real(key, spec["real"], spec.get("unit", "")))
            for item in s[n0:]:
                item["optional"] = True
        if "gain_q" in self.res:
            s.append(self._bool("gain_q", c["gain_q"]))
        if "mode" in self.res:
            s.append(self._text("mode", self.pmap["mode_values"][c["mode"]]))
            if c["mode"] == "linear" and "resolution" in self.res and c.get("res"):
                s.append(self._text("resolution", self.pmap["resolution_values"][c["res"]]))
        return s

    def _band(self, c):
        s = [self._bool("used", True), self._text("shape", self.pmap["shape_values"][c["shape"]])]
        if c.get("slope") is not None:
            if c["slope"] == "brickwall":
                s.append(self._text("slope", ["Brickwall", "Brick Wall", "Brick-wall"]))
            else:
                s.append(self._real("slope", c["slope"], "dB/oct"))
        s.append(self._real("freq", c["f0"], "Hz"))
        if c.get("gain") is not None and c["shape"] in GAIN_SHAPES:
            s.append(self._real("gain", c["gain"], "dB"))
        if c.get("q_ui") is not None:
            s.append(self._real("q", c["q_ui"], ""))
        return s

    # --- case registry -------------------------------------------------------
    @staticmethod
    def _tag(v):
        return re.sub(r"[^A-Za-z0-9]", lambda m: {"+": "p", "-": "m", ".": "d"}.get(m.group(), "_"), "%g" % v
                      if isinstance(v, (int, float)) else str(v))

    def add(self, group, shape, f0=1000.0, gain=None, q_ui=None, slope=None, gain_q=False, mode="zero",
            res=None, fs=BASE_FS, readback=False, signal="impulse", twin=None, extra=None):
        c = dict(group=group, shape=shape, f0=f0, gain=gain, q_ui=q_ui, slope=slope, gain_q=gain_q,
                 mode=mode, res=res, fs=fs, signal=signal)
        if shape not in self.pmap["shape_values"] or (slope == "brickwall" and not self.pmap.get("brickwall", True)):
            self.skipped.append("%s: shape '%s' not in the map" % (group, shape))
            return None
        if gain_q and "gain_q" not in self.res:
            self.skipped.append("%s: Gain-Q parameter not resolved" % group)
            return None
        if mode != "zero" and "mode" not in self.res:
            self.skipped.append("%s fs%d: processing-mode parameter not resolved" % (mode, fs))
            return None
        if mode == "linear" and res and "resolution" not in self.res:
            self.skipped.append("linear %s: resolution parameter not resolved" % res)
            return None
        parts = [group, shape, "f" + self._tag(f0)]
        if gain is not None:
            parts.append("g" + self._tag(gain))
        if q_ui is not None:
            parts.append("q" + self._tag(q_ui))
        if slope is not None:
            parts.append("s" + self._tag(slope))
        if gain_q:
            parts.append("gqon")
        parts += [mode + (("_" + res) if res else ""), "fs%d" % fs]
        if signal != "impulse":
            parts.append(signal)
        if readback:
            parts.append("rb")
        jid = "__".join(parts)
        if jid in self.ids:
            return jid
        self.ids.add(jid)
        sigfile = "in/%s_%d.wav" % (signal, fs)
        self.signals.add((signal, fs))
        job = {
            "id": jid, "input": sigfile, "output": "out/%s.wav" % jid, "tail_seconds": 0.0,
            "settings": self._globals(c) + self._band(c),
            "readback": [self.res[k] for k in ("q", "slope", "gain", "freq") if k in self.res] if readback else [],
            "meta": dict(c, **({"twin": twin} if twin else {}), **(extra or {})),
        }
        self.jobs.append(job)
        return jid

    # --- the recipe -------------------------------------------------------------
    def m0(self):
        for sh in ("bell", "low_shelf", "high_shelf", "low_cut", "high_cut", "notch", "band_pass", "tilt",
                   "flat_tilt", "all_pass"):
            if sh not in self.pmap["shape_values"]:
                continue
            self.add("m0", sh, gain=12.0 if sh in GAIN_SHAPES else None, readback=True)

    def m1(self):
        qs = (0.1, 1.0, 10.0) if self.quick else (0.025, 0.1, 0.5, 1.0, 2.0, 4.0, 10.0, 40.0)
        gains = (-12.0, 12.0) if self.quick else (-30.0, -12.0, -3.0, 3.0, 12.0, 30.0)
        for gq in (False, True):
            for g in gains:
                for q in qs:
                    self.add("m1", "bell", gain=g, q_ui=q, slope=12.0, gain_q=gq)
        for s in (12.0, 18.0, 24.0, 48.0, 96.0):
            self.add("m1s", "bell", gain=12.0, q_ui=1.0, slope=s)

    def m2(self):
        qs = (0.3, 1.0, 5.0) if self.quick else (0.025, 0.3, 0.5, 1.0, 2.0, 5.0, 10.0)
        gains = (12.0,) if self.quick else (-30.0, -12.0, 12.0, 30.0)
        slopes = (6.0, 9.0, 12.0, 15.0, 24.0) if self.quick else (6.0, 9.0, 12.0, 15.0, 18.0, 24.0, 48.0, 96.0)
        for sh in ("low_shelf", "high_shelf"):
            for g in gains:
                for q in qs:
                    self.add("m2q", sh, gain=g, q_ui=q, slope=12.0)
            for s in slopes:
                self.add("m2s", sh, gain=12.0, q_ui=1.0, slope=s)
            if not self.quick:
                for s in slopes:
                    for q in qs:
                        self.add("m2sq", sh, gain=12.0, q_ui=q, slope=s)
            for g in (3.0, 12.0, 24.0):           # user's null test (topic 3485)
                self.add("m2null", sh, gain=g, slope=6.0)
                self.add("m2null", sh, gain=g, q_ui=0.422, slope=12.0)

    def m3(self):
        qs = (0.5, 1.0, 5.0) if self.quick else (0.5, 1.0, 2.0, 5.0, 10.0)
        qslopes = (12.0, 24.0, 48.0) if self.quick else (12.0, 18.0, 24.0, 48.0, 96.0)
        for sh in ("low_cut", "high_cut"):
            for s in qslopes:
                for q in qs:
                    self.add("m3", sh, q_ui=q, slope=s)
            for s in (0.0, 3.0, 6.0, 9.0, 36.0) if not self.quick else (0.0, 3.0, 6.0, 9.0):
                self.add("m3", sh, q_ui=1.0, slope=s)
            self.add("m3", sh, q_ui=1.0, slope="brickwall")

    def m4(self):
        gains = (-12.0, 12.0) if self.quick else (-30.0, -12.0, -6.0, 6.0, 12.0, 30.0)
        qs = (1.0,) if self.quick else (0.5, 1.0, 2.0)
        for g in gains:
            for q in qs:
                self.add("m4", "tilt", gain=g, q_ui=q)
            self.add("m4", "flat_tilt", gain=g)

    def m5(self):
        fss = (48000, 96000) if self.quick else FS_LIST
        modes = [("zero", None), ("natural", None), ("linear", "medium")]
        for fs in fss:
            for mode, res in modes:
                self.add("m5", "bell", f0=15000.0, gain=12.0, q_ui=1.0, slope=12.0, mode=mode, res=res, fs=fs)
                self.add("m5", "high_cut", f0=15000.0, q_ui=1.0, slope=24.0, mode=mode, res=res, fs=fs)
        reslist = ("low", "medium", "max") if self.quick else ("low", "medium", "high", "very_high", "max")
        for fs in fss:
            self.add("m5lat", "bell", gain=6.0, q_ui=1.0, slope=12.0, mode="zero", fs=fs)
            self.add("m5lat", "bell", gain=6.0, q_ui=1.0, slope=12.0, mode="natural", fs=fs)
            for r in reslist:
                self.add("m5lat", "bell", gain=6.0, q_ui=1.0, slope=12.0, mode="linear", res=r, fs=fs)

    def sweeps(self):
        twins = [dict(shape="bell", gain=12.0, q_ui=1.0, slope=12.0),
                 dict(shape="high_shelf", gain=12.0, q_ui=1.0, slope=12.0),
                 dict(shape="low_cut", q_ui=1.0, slope=24.0)]
        for t in twins:
            base = self.add("m1" if t["shape"] == "bell" else ("m2q" if "shelf" in t["shape"] else "m3"), **t)
            if base:
                self.add("sweep", signal="sweep", twin=base, **t)


def build(dump, pmap, out_dir, groups, quick, plugin_path=""):
    resolved = resolve_names(dump, pmap)
    warnings = check_values(dump, resolved, pmap)
    plan = Plan(out_dir, resolved, pmap, quick)
    for g in groups:
        {"m0": plan.m0, "m1": plan.m1, "m2": plan.m2, "m3": plan.m3, "m4": plan.m4, "m5": plan.m5,
         "sweep": plan.sweeps}[g]()
    for sig, fs in sorted(plan.signals):
        mono = impulse(fs) if sig == "impulse" else log_sweep(fs)
        write_wav(os.path.join(out_dir, "in", "%s_%d.wav" % (sig, fs)), mono, fs)
    doc = {
        "format": "proq4-plan-1", "plugin": plugin_path, "block_size": 512, "warmup_seconds": 0.5,
        "pump_ms": 150, "resolved": resolved, "plugin_name": dump.get("name"),
        "plugin_version": dump.get("version"), "warnings": warnings, "skipped": plan.skipped,
        "jobs": plan.jobs,
    }
    path = os.path.join(out_dir, "plan.json")
    with open(path, "w") as f:
        json.dump(doc, f, indent=1)
    return doc, path


def synthetic_dump(pmap):
    """A dump shaped like the real one, built from the alias files (selftest / dry run only)."""
    def p(name, texts=None):
        d = {"name": name, "samples": [], "values": []}
        if texts:
            d["values"] = [{"normalized": i / max(1, len(texts) - 1), "text": t} for i, t in enumerate(texts)]
        return d
    tmpl = pmap["band_templates"][0]
    params = []
    for key, aliases in pmap["band_keys"].items():
        texts = None
        if key == "shape":
            texts = [v[0] for v in pmap["shape_values"].values()]
        params.append(p(tmpl.format(n=1, key=aliases[0]), texts))
    for key, aliases in pmap["global_keys"].items():
        texts = {"mode": [v[0] for v in pmap["mode_values"].values()],
                 "resolution": [v[0] for v in pmap["resolution_values"].values()]}.get(key)
        params.append(p(aliases[0], texts))
    return {"name": "synthetic", "version": "0", "parameters": params}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dump", required=True, help="JSON from ReferencePluginHost --dump-params")
    ap.add_argument("--out", required=True, help="kit directory (gets in/, plan.json; host writes out/)")
    ap.add_argument("--map", default=DEFAULT_MAP, help="alias file (default proto/proq4_param_map.json)")
    ap.add_argument("--groups", default="m0,m1,m2,m3,m4,m5,sweep")
    ap.add_argument("--quick", action="store_true", help="coarse grids (~100 jobs) for a first smoke run")
    ap.add_argument("--plugin", default="", help="plug-in path to embed in plan.json (host --plugin overrides)")
    a = ap.parse_args()
    with open(a.dump) as f:
        dump = json.load(f)
    with open(a.map) as f:
        pmap = json.load(f)
    try:
        doc, path = build(dump, pmap, a.out, a.groups.split(","), a.quick, a.plugin)
    except ResolveError as e:
        print("ERROR:", e, file=sys.stderr)
        return 2
    print("resolved parameters:")
    for k, v in doc["resolved"].items():
        print("  %-10s -> %r" % (k, v))
    for w in doc["warnings"]:
        print("WARNING:", w)
    for w in sorted(set(doc["skipped"])):
        print("SKIPPED:", w)
    print("wrote %s: %d jobs" % (path, len(doc["jobs"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
