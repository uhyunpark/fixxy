"""Pro-Q 4 BLACK-BOX MEASUREMENT KIT -- analyzer (research sec. 9, M1-M5).

INPUT   <kit>/plan.json (proq4_measure_plan.py), <kit>/plan.results.json (host), <kit>/out/*.wav
OUTPUT  per-case table, per-group fits, VERDICT lines, <kit>/analysis/{cases.csv,summary.json}

METHOD
  H(f) = FFT(out) * conj(FFT(in)) / (|FFT(in)|^2 + eps)   (impulse: a flat scale; sweep: deconvolution)
  Latency compensation: Hc = H * exp(+j 2 pi f L / fs), L = latency the host read from the plug-in
  AFTER the parameters settled (results.json "latency_samples").  Magnitude is delay-invariant;
  the compensation only matters for phase.
  fixxy EQ's response comes from proto/proq_units.py (matched_mag / cascade_mag_db), i.e. the same
  verified proto the C++ kernels are pinned to -- nothing is re-derived here.  Each case is evaluated
  with the ACHIEVED parameter values the host read back (display rounding is real), and error is
  reported both as-is and after a free +-4 % frequency refit (isolates display rounding of f0).
  Errors are computed on a log-spaced 20 Hz - 20 kHz grid (equal weight per octave); both curves are
  floored at -120 dB so a float32 noise floor in a deep stopband is not scored as an error.

FITS (what each decides is in docs/proq4-measurement-procedure.md)
  bell      Q scale vs the RBJ-at-Q/sqrt2 hypothesis; Gain-Q: Q_eff(gain) and extra gain
  shelf     Q map q_int_eff = k * Q_ui^p (hypothesis k = 0.7071, p = 1); slope behaviour; 6-vs-12 null
  tilt      gain convention c in g_ours = c * g_ProQ  (c=1: +-g/2 per side ... c=2: +-g per side), sign
  flat tilt dB/oct per dB of gain, pivot offset
  cuts      Q distribution among cascade sections (last / first / all / split), fractional slopes
            as a dB crossfade weight w, 0 dB/oct and Brickwall metrics
  modes     magnitude + phase vs analog, host latency vs measured group delay, pre-ring

--selftest renders fake "Pro-Q" responses from our own model with a deliberately injected shelf-Q
factor, tilt convention, Gain-Q law, cut Q distribution and fractional-slope law, runs this whole
pipeline on them and asserts the injected values are recovered.
"""
import argparse
import csv
import json
import os
import shutil
import sys
import tempfile

import numpy as np
from scipy import signal
from scipy.io import wavfile
from scipy.optimize import least_squares, minimize_scalar

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import proq_units as pu            # noqa: E402  (verified fixxy model)
import proq4_measure_plan as planner  # noqa: E402

REPO = os.path.dirname(HERE)
DEFAULT_KIT = os.path.join(REPO, "proto", "out", "proq4_kit")
FGRID = np.geomspace(20.0, 20000.0, 600)
FLOOR_DB = -120.0
SQRT_HALF = pu.SQRT_HALF
LINEAR_LAT_44K = {"low": 3072, "medium": 5120, "high": 9216, "very_high": 17408, "max": 66560}  # research sec.4


# =============================================================== measurement
def load_wav(path):
    fs, x = wavfile.read(path)
    x = np.asarray(x, dtype=np.float64)
    return fs, (x if x.ndim == 1 else x[:, 0])


def transfer(x, y, fs, lat):
    n = 1 << int(np.ceil(np.log2(max(len(x), len(y)))))
    N = max(2 * n, 1 << 18)
    X, Y = np.fft.rfft(x, N), np.fft.rfft(y, N)
    f = np.fft.rfftfreq(N, 1.0 / fs)
    den = np.abs(X) ** 2
    H = Y * np.conj(X) / (den + 1e-9 * den.max())
    return f, H * np.exp(2j * np.pi * f * lat / fs)


def on_grid(f, Hc):
    mag = np.maximum(20 * np.log10(np.abs(Hc) + 1e-300), FLOOR_DB)
    ph = np.unwrap(np.angle(Hc))
    return np.interp(FGRID, f, mag), np.interp(FGRID, f, ph)


class Case:
    pass


def load_cases(kit, results_path):
    with open(os.path.join(kit, "plan.json")) as fh:
        plan = json.load(fh)
    results = {}
    if os.path.exists(results_path):
        with open(results_path) as fh:
            results = {j["id"]: j for j in json.load(fh)["jobs"]}
    cases, missing = [], []
    for job in plan["jobs"]:
        r = results.get(job["id"])
        outp = os.path.join(kit, job["output"])
        if r is None or r.get("status") != "ok" or not os.path.exists(outp):
            missing.append((job["id"], (r or {}).get("error", "no render")))
            continue
        c = Case()
        c.id, c.meta, c.job, c.res = job["id"], dict(job["meta"]), job, r
        c.lat = int(r["latency_samples"])
        eff = dict(c.meta)
        c.mismatch = []
        for row in r.get("applied", []):
            lg = row.get("logical")
            if "achieved_real" not in row:
                continue
            key = {"freq": "f0", "gain": "gain", "q": "q_ui", "slope": "slope"}.get(lg)
            if key and eff.get(key) is not None and eff[key] != "brickwall":
                want, got = float(eff[key]), float(row["achieved_real"])
                if abs(got - want) > 0.02 * max(abs(want), 1.0):
                    c.mismatch.append("%s wanted %g got %g" % (key, want, got))
                eff[key] = got
        c.eff = eff
        fs, y = load_wav(outp)
        _, x = load_wav(os.path.join(kit, job["input"]))
        c.fs = fs
        c.f_dense, c.Hc = transfer(x, y, fs, c.lat)
        c.y = y
        c.mag, c.phase = on_grid(c.f_dense, c.Hc)
        cases.append(c)
    return plan, cases, missing


# ================================================================ fixxy model
def _q_int(q_ui):
    return pu.q_internal(q_ui)


def fixxy_db(e, freqs, q_scale=1.0, g_scale=1.0, dg=0.0, f_scale=1.0):
    """fixxy EQ magnitude for effective case dict e, or None when fixxy has no equivalent
    (slopes on bell/shelves, fractional/0/Brickwall cuts, Flat Tilt, All Pass, modes are
    magnitude-identical so they are fine)."""
    shape, fs = e["shape"], e["fs"]
    f0 = pu.clamp_f0(e["f0"] * f_scale, fs)
    q = e.get("q_ui")
    slope = e.get("slope")
    if shape in ("bell", "low_shelf", "high_shelf", "tilt", "notch", "band_pass"):
        if shape not in ("tilt", "notch", "band_pass") and slope not in (None, 12, 12.0):
            return None
        if q is None:
            return None
        bt = {"band_pass": "bandpass"}.get(shape, shape)
        g = (e.get("gain") or 0.0) * g_scale + dg
        return pu.matched_mag(bt, fs, f0, _q_int(q * q_scale), g, freqs)
    if shape in ("low_cut", "high_cut"):
        if slope in (None, "brickwall") or q is None:
            return None
        if slope < 6 or abs(slope / 6 - round(slope / 6)) > 1e-6:
            return None
        bt = "highpass" if shape == "low_cut" else "lowpass"
        return pu.cascade_mag_db(bt, f0, _q_int(q * q_scale), float(slope), fs, freqs, SQRT_HALF)
    return None


def err_stats(meas, model):
    d = meas - np.maximum(model, FLOOR_DB)
    return float(np.max(np.abs(d))), float(np.sqrt(np.mean(d * d)))


def fit_f0(c):
    fn = lambda ls: err_stats(c.mag, fixxy_db(c.eff, FGRID, f_scale=np.exp(ls)))[1]
    r = minimize_scalar(fn, bounds=(-0.04, 0.04), method="bounded", options={"xatol": 1e-5})
    return float(np.exp(r.x)), float(r.fun)


def fit_scalars(c, with_dg=False, with_g=False):
    """least-squares fit of q_scale (and dg / g_scale) of the fixxy model to the measurement."""
    def resid(p):
        m = fixxy_db(c.eff, FGRID, q_scale=np.exp(p[0]), dg=p[1] if with_dg else 0.0,
                     g_scale=p[1] if with_g else 1.0)
        return c.mag - np.maximum(m, FLOOR_DB)
    best = None
    starts = [(-0.5, 0.0), (0.0, 0.0), (0.5, 0.0)] if not with_g else [(0.0, 1.0), (0.0, 2.0), (0.0, 0.5), (0.0, -1.0)]
    for s0 in starts:
        lo = [-2.5, -40.0 if with_dg else (-6.0 if with_g else -1e-9)]
        hi = [2.5, 40.0 if with_dg else (6.0 if with_g else 1e-9)]
        x0 = list(s0) if (with_dg or with_g) else [s0[0], 0.0]
        x0[1] = min(max(x0[1], lo[1] + 1e-12), hi[1] - 1e-12)
        r = least_squares(resid, x0, bounds=(lo, hi), x_scale=[0.3, 1.0])
        if best is None or r.cost < best.cost:
            best = r
    return float(np.exp(best.x[0])), float(best.x[1]), float(np.sqrt(2 * best.cost / len(FGRID)))


# ---------------------------------------------------------------- curve metrics
def crossing(f, y, level, near):
    """frequency where y crosses level, the crossing closest (in log f) to `near`."""
    s = np.sign(y - level)
    idx = np.where(s[:-1] * s[1:] < 0)[0]
    if len(idx) == 0:
        return None
    best = idx[np.argmin(np.abs(np.log(f[idx] / near)))]
    t = (level - y[best]) / (y[best + 1] - y[best])
    return float(np.exp(np.log(f[best]) + t * (np.log(f[best + 1]) - np.log(f[best]))))


def shelf_metrics(c):
    g = c.eff["gain"]
    sgn = 1.0 if g >= 0 else -1.0
    y = sgn * c.mag
    G = abs(g)
    f0 = c.eff["f0"]
    low = c.eff["shape"] == "low_shelf"
    f10, f50, f90 = (crossing(FGRID, y, k * G, f0) for k in (0.1, 0.5, 0.9))
    return {"over_db": float(np.max(y) - G), "dip_db": float(-np.min(y)),
            "f_half_ratio": (f50 / f0) if f50 else None,
            "width_oct": (abs(np.log2(f10 / f90)) if f10 and f90 else None), "low": low}


def half_db_bw_oct(c):
    g = c.eff["gain"]
    if not g:
        return None
    sgn = 1.0 if g > 0 else -1.0
    y = sgn * c.mag
    f0 = c.eff["f0"]
    lo = crossing(FGRID[FGRID < f0 * 1.001], y[FGRID < f0 * 1.001], abs(g) / 2, f0)
    hi = crossing(FGRID[FGRID > f0 * 0.999], y[FGRID > f0 * 0.999], abs(g) / 2, f0)
    return float(np.log2(hi / lo)) if lo and hi else None


def stopband_slope(c):
    f0 = c.eff["f0"]
    sel = (FGRID < f0 / 4) & (FGRID > f0 / 32) if c.eff["shape"] == "low_cut" else (FGRID > 4 * f0) & (FGRID < 16 * f0)
    sel &= c.mag > FLOOR_DB + 10
    if sel.sum() < 8:
        return None
    sl = np.polyfit(np.log2(FGRID[sel]), c.mag[sel], 1)[0]
    return float(abs(sl))


# --------------------------------------------------------- cut Q distribution
def cut_candidate_db(bt, f0, q_ui, slope, fs, freqs, cand):
    N = max(1, min(16, int(round(slope / 6.0))))
    n_pairs = N // 2
    tan_f = np.tan(pu.PI * np.asarray(freqs, float) / fs)
    H = np.ones(len(freqs), complex)
    for i in range(1, n_pairs + 1):
        base = 1.0 / (2.0 * np.sin((2 * i - 1) * pu.PI / (2 * N)))
        scale = {"last": q_ui if i == n_pairs else 1.0, "first": q_ui if i == 1 else 1.0,
                 "all": q_ui, "split": q_ui ** (1.0 / max(n_pairs, 1))}[cand]
        H = H * pu.svf_eval(pu.svf_recipe(bt, f0, 0.0, base * scale, fs), tan_f)
    if N % 2 == 1:
        W = tan_f / np.tan(pu.PI * f0 / fs)
        H = H * (1j * W / (1 + 1j * W) if bt == "highpass" else 1 / (1 + 1j * W))
    return 20 * np.log10(np.abs(H) + 1e-300)


# ============================================================== group reports
class Report:
    def __init__(self):
        self.lines, self.summary = [], {}

    def p(self, s=""):
        self.lines.append(s)
        print(s)

    def head(self, s):
        self.p("")
        self.p("=" * 78)
        self.p(s)
        self.p("=" * 78)


def fmt(v, spec="%.3f"):
    return "n/a" if v is None else spec % v


def per_case_errors(cases, rep):
    rows = []
    for c in cases:
        m = fixxy_db(c.eff, FGRID)
        row = {"id": c.id, "group": c.meta["group"], "mismatch": ";".join(c.mismatch)}
        if m is None:
            row.update(err_max=None, err_rms=None, f_fit=None, rms_fit=None)
        else:
            row["err_max"], row["err_rms"] = err_stats(c.mag, m)
            if c.eff["shape"] in ("bell", "low_shelf", "high_shelf", "tilt", "notch", "band_pass"):
                row["f_fit"], row["rms_fit"] = fit_f0(c)
            else:
                row["f_fit"], row["rms_fit"] = None, None
        c.row = row
        rows.append(row)
    return rows


def group_summary_table(rows, rep):
    rep.head("PER-GROUP fixxy EQ magnitude error (20 Hz - 20 kHz, dB)")
    groups = {}
    for r in rows:
        if r["err_max"] is not None:
            groups.setdefault(r["group"], []).append(r)
    rep.p("%-8s %5s %10s %10s %10s %s" % ("group", "n", "max|err|", "rms mean", "rms worst", "worst case"))
    for g, rs in sorted(groups.items()):
        w = max(rs, key=lambda r: r["err_rms"])
        rep.p("%-8s %5d %10.3f %10.3f %10.3f %s" % (g, len(rs), max(r["err_max"] for r in rs),
              np.mean([r["err_rms"] for r in rs]), w["err_rms"], w["id"]))
    rep.summary["group_err"] = {g: {"n": len(rs), "max": max(r["err_max"] for r in rs),
                                    "rms_mean": float(np.mean([r["err_rms"] for r in rs]))} for g, rs in groups.items()}


def report_m0(cases, rep):
    cs = [c for c in cases if c.meta["group"] == "m0"]
    if not cs:
        return
    rep.head("M0  new-band defaults (read back from the plug-in after only shape/freq/gain were set)")
    rep.p("%-12s %-12s %-14s %s" % ("shape", "Q shown", "slope shown", "fitted Q_ui (fixxy bell/shelf family, from curve)"))
    for c in cs:
        rb = {r["param"]: r["text"] for r in c.res.get("readback", [])}
        q = rb.get(c.job["readback"][0], "?") if c.job["readback"] else "?"
        sl = rb.get(c.job["readback"][1], "?") if len(c.job["readback"]) > 1 else "?"
        fit = "-"
        if c.eff["shape"] in ("bell", "low_shelf", "high_shelf"):
            e = dict(c.eff, q_ui=1.0, slope=None)
            m = fixxy_db(e, FGRID)
            if m is not None:
                cc = Case(); cc.eff, cc.mag = e, c.mag
                s, _, rms = fit_scalars(cc)
                fit = "%.3f (rms %.3f dB)" % (s, rms)
        rep.p("%-12s %-12s %-14s %s" % (c.eff["shape"], q, sl, fit))


def report_m1(cases, rep):
    cs = [c for c in cases if c.meta["group"] == "m1" and not c.meta.get("twin") and c.eff["shape"] == "bell"]
    off = [c for c in cs if not c.meta["gain_q"]]
    on = [c for c in cs if c.meta["gain_q"]]
    if not off:
        return
    rep.head("M1  Bell Q x gain (Gain-Q off): fixxy error and Q-scale fit")
    rep.p("%7s %6s %9s %9s %9s %9s %8s %8s" % ("gain", "Q_ui", "max|err|", "rms", "f-refit", "BW1/2dB", "Qscale", "fit rms"))
    scales = []
    for c in sorted(off, key=lambda c: (c.eff["gain"], c.eff["q_ui"])):
        s, _, frms = fit_scalars(c)
        scales.append((c.eff["gain"], c.eff["q_ui"], s))
        rep.p("%+7.1f %6.3f %9.3f %9.3f %9s %9s %8.3f %8.3f" % (c.eff["gain"], c.eff["q_ui"], c.row["err_max"],
              c.row["err_rms"], fmt(c.row["rms_fit"]), fmt(half_db_bw_oct(c), "%.3f"), s, frms))
    med = float(np.median([s for _, _, s in scales]))
    rep.summary["bell_q_scale_median"] = med
    rep.summary["bell_err_rms_median"] = float(np.median([c.row["err_rms"] for c in off]))
    rep.p("VERDICT bell Q map: median fitted Q scale vs 'Pro-Q Q = RBJ Q * sqrt2' = %.4f; median rms err %.3f dB -> %s"
          % (med, rep.summary["bell_err_rms_median"],
             "hypothesis holds (fixxy bell == Pro-Q bell)" if abs(med - 1) < 0.02 and rep.summary["bell_err_rms_median"] < 0.1
             else "MISMATCH: see Qscale column"))
    if on:
        rep.p("")
        rep.p("Gain-Q ON vs OFF (same f/gain/Q): fitted Q scale and extra gain, relative to the fixxy bell")
        rep.p("%7s %6s %9s %9s %9s %10s" % ("gain", "Q_ui", "Qscale", "extra dB", "fit rms", "Qeff/Qoff"))
        offmap = {(c.eff["gain"], c.eff["q_ui"]): c for c in off}
        ratios = {}
        for c in sorted(on, key=lambda c: (c.eff["gain"], c.eff["q_ui"])):
            s, dg, frms = fit_scalars(c, with_dg=True)
            o = offmap.get((c.eff["gain"], c.eff["q_ui"]))
            so = fit_scalars(o)[0] if o else 1.0
            ratios.setdefault(c.eff["gain"], []).append(s / so)
            rep.p("%+7.1f %6.3f %9.3f %9.3f %9.3f %10.3f" % (c.eff["gain"], c.eff["q_ui"], s, dg, frms, s / so))
        rep.summary["gain_q_ratio_by_gain"] = {("%+g" % g): float(np.median(v)) for g, v in ratios.items()}
        rep.p("VERDICT Gain-Q: median Q_eff/Q_off per gain = %s  (ratio > 1: Q gets higher/narrower with |gain|)"
              % {k: round(v, 3) for k, v in rep.summary["gain_q_ratio_by_gain"].items()})
    sl = [c for c in cases if c.meta["group"] == "m1s"]
    if sl:
        rep.p("")
        rep.p("Bell slope (Q=1, +12 dB): measured half-dB BW, peak, skirt level 2 oct out (fixxy has slope 12 only)")
        for c in sorted(sl, key=lambda c: c.eff["slope"]):
            f0 = c.eff["f0"]
            pk = float(np.max(c.mag))
            skirt = float(np.interp(f0 * 4, FGRID, c.mag))
            rep.p("  slope %5.1f: BW %s oct  peak %+.2f dB  @4*f0 %+.2f dB  fixxy err %s" % (
                  c.eff["slope"], fmt(half_db_bw_oct(c)), pk, skirt, fmt(c.row["err_rms"])))


def report_m2(cases, rep):
    q12 = [c for c in cases if c.meta["group"] == "m2q" and not c.meta.get("twin")]
    if q12:
        rep.head("M2  Shelves @ 12 dB/oct: Q map")
        rows = []
        rep.p("%-10s %7s %6s %9s %9s %8s %8s %8s" % ("type", "gain", "Q_ui", "max|err|", "rms", "Qscale", "over dB", "dip dB"))
        for c in sorted(q12, key=lambda c: (c.eff["shape"], c.eff["gain"], c.eff["q_ui"])):
            s, _, _ = fit_scalars(c)
            m = shelf_metrics(c)
            rows.append((c.eff["q_ui"], s))
            rep.p("%-10s %+7.1f %6.3f %9.3f %9.3f %8.3f %8.2f %8.2f" % (c.eff["shape"], c.eff["gain"], c.eff["q_ui"],
                  c.row["err_max"], c.row["err_rms"], s, m["over_db"], m["dip_db"]))
        qs = np.array([r[0] for r in rows])
        sc = np.array([r[1] for r in rows])
        ok = (qs >= 0.2) & (qs <= 12)
        if ok.sum() >= 3 and len(set(qs[ok])) >= 2:
            p, lk = np.polyfit(np.log(qs[ok]), np.log(sc[ok] * qs[ok] * SQRT_HALF), 1)
            k = float(np.exp(lk))
        else:
            p, k = 1.0, SQRT_HALF
        by_q = {}
        for q, s in rows:
            by_q.setdefault(q, []).append(s)
        rep.p("median Qscale by Q_ui: %s" % {q: round(float(np.median(v)), 3) for q, v in sorted(by_q.items())})
        rep.summary["shelf_q_by_qui"] = {str(q): float(np.median(v)) for q, v in by_q.items()}
        rep.summary["shelf_q_k"], rep.summary["shelf_q_p"] = k, float(p)
        rep.summary["shelf_q_factor"] = k / SQRT_HALF
        rep.p("VERDICT shelf Q map: q_int_eff = %.4f * Q_ui^%.3f   (hypothesis: %.4f * Q_ui^1; factor vs hypothesis %.3f)"
              % (k, p, SQRT_HALF, k / SQRT_HALF))
    sl = [c for c in cases if c.meta["group"] == "m2s"]
    if sl:
        rep.p("")
        rep.p("Shelf slope (Q=1, +12 dB): transition width, half-gain freq, overshoot, dip  (fixxy err only at 12)")
        out = {}
        for sh in ("low_shelf", "high_shelf"):
            for c in sorted([c for c in sl if c.eff["shape"] == sh], key=lambda c: c.eff["slope"]):
                m = shelf_metrics(c)
                out.setdefault(sh, {})[c.eff["slope"]] = m["width_oct"]
                rep.p("  %-10s slope %5.1f: width10-90 %s oct  f50/f0 %s  over %+.2f dB  dip %.2f dB  fixxy rms %s" % (
                      sh, c.eff["slope"], fmt(m["width_oct"]), fmt(m["f_half_ratio"]), m["over_db"], m["dip_db"], fmt(c.row["err_rms"])))
        rep.summary["shelf_slope_width"] = {sh: {str(k): v for k, v in d.items()} for sh, d in out.items()}
        for sh, d in out.items():
            for a, lo, hi in ((9.0, 6.0, 12.0), (15.0, 12.0, 18.0)):
                if all(d.get(k) for k in (a, lo, hi)):
                    t = (d[lo] - d[a]) / (d[lo] - d[hi])
                    rep.p("  %-10s fractional %g dB/oct sits at fraction %.2f between %g and %g (0.5 = linear in width)" % (sh, a, t, lo, hi))
    nulls = {}
    for c in cases:
        if c.meta["group"] == "m2null":
            nulls.setdefault((c.eff["shape"], c.eff["gain"]), {})[c.eff["slope"]] = c
    if nulls:
        rep.p("")
        rep.p("User's null test (topic 3485): 6 dB/oct shelf vs 12 dB/oct shelf at Q=0.422")
        for (sh, g), d in sorted(nulls.items()):
            if 6.0 in d and 12.0 in d:
                a, b = d[6.0], d[12.0]
                ia, ib = np.interp(FGRID, a.f_dense, a.Hc.real) + 1j * np.interp(FGRID, a.f_dense, a.Hc.imag), \
                    np.interp(FGRID, b.f_dense, b.Hc.real) + 1j * np.interp(FGRID, b.f_dense, b.Hc.imag)
                null = -20 * np.log10(np.sqrt(np.mean(np.abs(ia - ib) ** 2) / np.mean(np.abs(ia) ** 2)) + 1e-300)
                mdiff = float(np.max(np.abs(a.mag - b.mag)))
                rep.p("  %-10s %+5.1f dB: complex null depth %.1f dB, max magnitude difference %.3f dB" % (sh, g, null, mdiff))
                rep.summary.setdefault("shelf_null_depth_db", {})["%s%+g" % (sh, g)] = float(null)


def report_m3(cases, rep):
    cs = [c for c in cases if c.meta["group"] == "m3" and not c.meta.get("twin")]
    if not cs:
        return
    rep.head("M3  Cut filters: slope x Q")
    rep.p("%-9s %9s %6s %9s %9s %9s %9s %9s" % ("type", "slope", "Q_ui", "max|err|", "rms", "peak dB", "peak Hz", "meas.skirt"))
    for c in sorted(cs, key=lambda c: (c.eff["shape"], str(c.eff["slope"]) if c.eff["slope"] == "brickwall" else "%08.2f" % c.eff["slope"], c.eff["q_ui"])):
        pk_i = int(np.argmax(c.mag))
        rep.p("%-9s %9s %6.2f %9s %9s %9.2f %9.0f %9s" % (c.eff["shape"], c.eff["slope"], c.eff["q_ui"],
              fmt(c.row["err_max"]), fmt(c.row["err_rms"]), c.mag[pk_i], FGRID[pk_i], fmt(stopband_slope(c), "%.1f")))
    # --- Q distribution verdict (slopes with >= 2 pairs and Q != 1; f0 1 kHz at 48 kHz only)
    scores = {k: [] for k in ("last", "first", "all", "split")}
    n = 0
    for c in cs:
        e = c.eff
        if e["slope"] in (None, "brickwall") or e["slope"] < 18 or abs(e["slope"] / 6 - round(e["slope"] / 6)) > 1e-6:
            continue
        if abs(e["q_ui"] - 1.0) < 0.05 or c.fs != 48000:
            continue
        bt = "highpass" if e["shape"] == "low_cut" else "lowpass"
        for cand in scores:
            m = cut_candidate_db(bt, pu.clamp_f0(e["f0"], c.fs), e["q_ui"], e["slope"], c.fs, FGRID, cand)
            scores[cand].append(err_stats(c.mag, m)[1])
        n += 1
    if n:
        med = {k: float(np.median(v)) for k, v in scores.items()}
        best = min(med, key=med.get)
        rep.summary["cut_candidate_rms"], rep.summary["cut_verdict"] = med, best
        rep.p("")
        rep.p("Cut Q distribution over %d cases (median rms dB): %s" % (n, {k: round(v, 3) for k, v in med.items()}))
        rep.p("  last = fixxy today (lowest-Q pair scaled); first = highest-Q pair; all = every pair; split = every pair by Q^(1/pairs)")
        rep.p("VERDICT cut Q distribution: '%s' fits best (rms %.3f dB%s)" % (best, med[best],
              "; fixxy's rule" if best == "last" else "; DIFFERS from fixxy's last-section rule"))
    # --- fractional / 0 / brickwall
    frac = []
    rep.p("")
    rep.p("Fractional / special slopes (Q=1):")
    for c in sorted(cs, key=lambda c: (c.eff["shape"], str(c.eff["slope"]))):
        e = c.eff
        if e["slope"] == "brickwall":
            f0 = e["f0"]
            sgn = -1 if e["shape"] == "low_cut" else 1
            att = {k: float(np.interp(f0 * 2.0 ** (-sgn * k), FGRID, c.mag)) for k in (0.25, 0.5, 1.0, 2.0)}
            pb = c.mag[(FGRID < f0 / 2) if e["shape"] == "high_cut" else (FGRID > f0 * 2)]
            rep.p("  %-9s Brickwall: atten at +1/4,1/2,1,2 oct into stopband %s dB; passband ripple (>1 oct inside) %.3f dB; -3 dB at %s Hz"
                  % (e["shape"], [round(v, 1) for v in att.values()], float(np.max(np.abs(pb))) if len(pb) else float("nan"),
                     fmt(crossing(FGRID, c.mag, -3.0, f0), "%.0f")))
            continue
        s = e["slope"]
        if s is None or abs(s / 6 - round(s / 6)) < 1e-6 and s >= 6:
            continue
        bt = "highpass" if e["shape"] == "low_cut" else "lowpass"
        if s == 0:
            rep.p("  %-9s slope 0: max |gain| = %.3f dB (expect ~0 if no filtering)" % (e["shape"], float(np.max(np.abs(c.mag)))))
            continue
        lo, hi = int(np.floor(s / 6)) * 6, int(np.ceil(s / 6)) * 6
        mlo = np.zeros(len(FGRID)) if lo == 0 else cut_candidate_db(bt, e["f0"], 1.0, lo, c.fs, FGRID, "last")
        mhi = cut_candidate_db(bt, e["f0"], 1.0, hi, c.fs, FGRID, "last")
        mlo, mhi = np.maximum(mlo, FLOOR_DB), np.maximum(mhi, FLOOR_DB)
        d = mhi - mlo
        w = float(np.clip(np.dot(c.mag - mlo, d) / np.dot(d, d), -0.5, 1.5))
        res = float(np.sqrt(np.mean((c.mag - (mlo + w * d)) ** 2)))
        ideal = (s - lo) / 6.0
        frac.append({"shape": e["shape"], "slope": s, "w": w, "ideal": ideal, "rms": res, "stop_slope": stopband_slope(c)})
        rep.p("  %-9s slope %4.1f: dB-crossfade weight between %d and %d dB/oct w=%.3f (linear-in-order ideal %.3f), residual rms %.3f dB, measured skirt %s dB/oct"
              % (e["shape"], s, lo, hi, w, ideal, res, fmt(stopband_slope(c), "%.1f")))
    rep.summary["frac_slopes"] = frac
    if frac:
        rep.p("VERDICT fractional slope: %s" % ("consistent with a dB-domain crossfade of adjacent integer orders (residuals %.2f dB)" % max(f["rms"] for f in frac)
              if max(f["rms"] for f in frac) < 1.0 else "NOT a plain dB crossfade (residual up to %.2f dB); inspect skirt slopes / consider fractional-order poles"
              % max(f["rms"] for f in frac)))


def report_m4(cases, rep):
    tl = [c for c in cases if c.meta["group"] == "m4" and c.eff["shape"] == "tilt"]
    fl = [c for c in cases if c.meta["group"] == "m4" and c.eff["shape"] == "flat_tilt"]
    if tl:
        rep.head("M4a Tilt Shelf: gain convention  (fixxy: positive gain = +g/2 highs, -g/2 lows)")
        rep.p("%7s %6s %9s %9s %9s %9s %8s %8s" % ("gain", "Q_ui", "dB@20Hz", "dB@f0", "dB@20k", "span/gain", "c fit", "fit rms"))
        cs = []
        for c in sorted(tl, key=lambda c: (c.eff["q_ui"], c.eff["gain"])):
            s, cfit, rms = fit_scalars(c, with_g=True)
            lo, mid, hi = (float(np.interp(f, FGRID, c.mag)) for f in (20.0, c.eff["f0"], 20000.0))
            cs.append(cfit)
            rep.p("%+7.1f %6.2f %+9.2f %+9.2f %+9.2f %9.3f %8.3f %8.3f" % (c.eff["gain"], c.eff["q_ui"], lo, mid, hi,
                  (hi - lo) / c.eff["gain"], cfit, rms))
        cm = float(np.median(cs))
        label = ("c=+1: Pro-Q gain = TOTAL span (+-g/2 around pivot): same as fixxy" if abs(cm - 1) < 0.1 else
                 "c=+2: Pro-Q gain = PER-SIDE (+-g): fixxy tilt must be fed 2*g" if abs(cm - 2) < 0.15 else
                 "c=+0.5: Pro-Q gain = half of fixxy's" if abs(cm - 0.5) < 0.08 else
                 "c<0: opposite sign convention (positive gain = more LOWS)" if cm < -0.1 else "non-standard factor %.3f" % cm)
        rep.summary["tilt_c"], rep.summary["tilt_label"] = cm, label
        rep.p("VERDICT tilt convention: median c = %.3f -> %s" % (cm, label))
    if fl:
        rep.head("M4b Flat Tilt: constant dB/octave tilt")
        rep.p("%7s %9s %10s %9s %9s %9s %9s" % ("gain", "dB/oct", "slope/gain", "dB@f0", "dB@20Hz", "dB@20k", "lin.rms"))
        ratios = []
        for c in sorted(fl, key=lambda c: c.eff["gain"]):
            sel = (FGRID > 100) & (FGRID < 10000)
            x = np.log2(FGRID[sel])
            sl, ic = np.polyfit(x, c.mag[sel], 1)
            res = float(np.sqrt(np.mean((c.mag[sel] - (sl * x + ic)) ** 2)))
            piv = float(np.interp(c.eff["f0"], FGRID, c.mag))
            ratios.append(sl / c.eff["gain"])
            rep.p("%+7.1f %9.3f %10.4f %+9.2f %+9.2f %+9.2f %9.3f" % (c.eff["gain"], sl, sl / c.eff["gain"], piv,
                  float(c.mag[0]), float(c.mag[-1]), res))
        rm = float(np.median(ratios))
        rep.summary["flat_tilt_slope_per_db"] = rm
        rep.p("VERDICT flat tilt: slope = %.4f dB/oct per dB of gain (research guess 1/5 = 0.2); dB@pivot offset in table" % rm)


def analog_response(c):
    e = c.eff
    w = 2 * np.pi * c.f_dense[1:]
    w0 = 2 * np.pi * e["f0"]
    q_int = _q_int(e["q_ui"])
    if e["shape"] == "bell":
        A = 10 ** (e["gain"] / 40.0)
        _, h = signal.freqs([1.0, A / q_int, 1.0], [1.0, 1.0 / (A * q_int), 1.0], worN=w / w0)
    else:
        bt = "high" if e["shape"] == "low_cut" else "low"
        N = int(round(e["slope"] / 6))
        b, a = signal.butter(N, w0, btype=bt, analog=True)
        _, h = signal.freqs(b, a, worN=w)
    return np.concatenate([[1.0], h])


def report_m5(cases, rep):
    cs = [c for c in cases if c.meta["group"] in ("m5", "m5lat")]
    if not cs:
        return
    rep.head("M5  Processing modes: latency, analog match (magnitude / phase), pre-ring")
    rep.p("%-6s %-9s %-10s %7s %7s %9s %9s %9s %9s %9s %9s" % ("fs", "shape", "mode/res", "lat", "lat@prep", "tau_est", "peak_i", "preringdB", "mag-ana", "mag-fixxy", "phase-ref"))
    table = []
    for c in sorted(cs, key=lambda c: (c.meta["group"], c.eff["shape"], c.fs, c.meta["mode"], str(c.meta.get("res")))):
        h = c.y
        pk = int(np.argmax(np.abs(h)))
        e2 = np.cumsum(h * h)
        pre_end = max(c.lat - 16, 0)
        pre = float(10 * np.log10((e2[pre_end - 1] if pre_end > 0 else 0.0) / (e2[-1] + 1e-300) + 1e-30))
        sel = (c.f_dense > 100) & (c.f_dense < 1000)
        ph_raw = np.unwrap(np.angle(c.Hc[sel] * np.exp(-2j * np.pi * c.f_dense[sel] * c.lat / c.fs)))
        tau = float(-np.polyfit(2 * np.pi * c.f_dense[sel] / c.fs, ph_raw, 1)[0])
        ana = analog_response(c) if c.meta["group"] == "m5" else None
        mag_ana = ph_ana = None
        if ana is not None:
            fa = np.interp(FGRID, c.f_dense, 20 * np.log10(np.abs(ana) + 1e-300))
            mag_ana = err_stats(c.mag, fa)[1]
            pa = np.interp(FGRID, c.f_dense, np.unwrap(np.angle(ana)))
            if c.meta["mode"] == "linear":      # linear phase: compensated phase should be ~0, not the analog phase
                pa = np.zeros_like(pa)
            sel2 = (FGRID < min(18000.0, 0.4 * c.fs)) & (c.mag > -60)
            d = np.angle(np.exp(1j * (c.phase - pa)))[sel2]
            ph_ana = float(np.degrees(np.sqrt(np.mean(d * d)))) if len(d) else None
        row = {"fs": c.fs, "shape": c.eff["shape"], "mode": c.meta["mode"], "res": c.meta.get("res"), "lat": c.lat,
               "lat_prepare": int(c.res.get("latency_at_prepare", c.lat)), "tau_est": tau, "peak": pk, "pre_db": pre,
               "mag_analog_rms": mag_ana, "phase_analog_rms_deg": ph_ana, "mag_fixxy_rms": c.row["err_rms"], "group": c.meta["group"]}
        table.append(row)
        rep.p("%-6d %-9s %-10s %7d %7d %9.1f %9d %9.1f %9s %9s %9s" % (c.fs, c.eff["shape"], c.meta["mode"] + ("/" + c.meta["res"] if c.meta.get("res") else ""),
              c.lat, row["lat_prepare"], tau, pk, pre, fmt(mag_ana), fmt(c.row["err_rms"]), fmt(ph_ana, "%.2f")))
    rep.summary["modes"] = table
    lat = {}
    for r in table:
        lat.setdefault((r["mode"], r["res"]), {})[r["fs"]] = r["lat"]
    rep.p("")
    rep.p("Reported latency table (samples) by mode/resolution and rate; research table at 44.1 kHz: %s" % LINEAR_LAT_44K)
    for k, v in sorted(lat.items(), key=lambda kv: str(kv[0])):
        rep.p("  %-8s %-10s %s" % (k[0], k[1] or "-", dict(sorted(v.items()))))
    bad = [r for r in table if abs(r["tau_est"] - r["lat"]) > max(4.0, 0.002 * r["lat"]) and r["mode"] != "natural"]
    rep.p("VERDICT latency: host-reported latency %s the measured LF group delay for zero/linear modes (%d disagreements); natural-phase tau differs by design if its HF correction is not a pure delay"
          % ("matches" if not bad else "DISAGREES with", len(bad)))
    rep.summary["latency_disagreements"] = len(bad)


def report_sweep(cases, rep):
    by = {c.id: c for c in cases}
    rows = []
    for c in cases:
        t = c.meta.get("twin")
        if c.meta["group"] == "sweep" and t in by:
            sel = (FGRID > 30) & (FGRID < 15000)
            rows.append((c.id, float(np.max(np.abs(c.mag[sel] - by[t].mag[sel])))))
    if rows:
        rep.head("SWEEP vs impulse (nonlinearity / level-dependence check)")
        for i, d in rows:
            rep.p("  %-70s max |sweep - impulse| = %.3f dB" % (i, d))
        rep.summary["sweep_max_diff_db"] = max(d for _, d in rows)


def analyze(kit, results, out_dir=None, plots=False):
    rep = Report()
    plan, cases, missing = load_cases(kit, results)
    rep.p("Pro-Q 4 measurement analysis: kit=%s  %d cases rendered, %d missing/failed (plugin %s %s)" % (
        kit, len(cases), len(missing), plan.get("plugin_name"), plan.get("plugin_version")))
    for i, why in missing[:40]:
        rep.p("  [TODO] %s: %s" % (i, why))
    if len(missing) > 40:
        rep.p("  ... %d more" % (len(missing) - 40))
    mism = [(c.id, c.mismatch) for c in cases if c.mismatch]
    if mism:
        rep.p("NOTE: %d cases where the plug-in's displayed value differs from the request (analysis uses the displayed value):" % len(mism))
        for i, m in mism[:15]:
            rep.p("   %s: %s" % (i, "; ".join(m)))
    rows = per_case_errors(cases, rep)
    group_summary_table(rows, rep)
    report_m0(cases, rep)
    report_m1(cases, rep)
    report_m2(cases, rep)
    report_m3(cases, rep)
    report_m4(cases, rep)
    report_m5(cases, rep)
    report_sweep(cases, rep)
    out_dir = out_dir or os.path.join(kit, "analysis")
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "cases.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "group", "err_max", "err_rms", "f_fit", "rms_fit", "mismatch"])
        w.writeheader()
        w.writerows(rows)
    with open(os.path.join(out_dir, "summary.json"), "w") as fh:
        json.dump(rep.summary, fh, indent=1, default=float)
    with open(os.path.join(out_dir, "report.txt"), "w") as fh:
        fh.write("\n".join(rep.lines))
    if plots:
        plot_worst(cases, out_dir)
    rep.p("\nwrote %s/{report.txt,cases.csv,summary.json}" % out_dir)
    return rep.summary, cases


def plot_worst(cases, out_dir):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    ranked = sorted([c for c in cases if c.row["err_rms"] is not None], key=lambda c: -c.row["err_rms"])[:12]
    fig, axs = plt.subplots(4, 3, figsize=(15, 12))
    for ax, c in zip(axs.ravel(), ranked):
        ax.semilogx(FGRID, c.mag, label="measured")
        ax.semilogx(FGRID, np.maximum(fixxy_db(c.eff, FGRID), FLOOR_DB), "--", label="fixxy")
        ax.set_title(c.id[:48], fontsize=7)
        ax.grid(True, alpha=0.3)
    axs.ravel()[0].legend()
    fig.tight_layout()
    fig.savefig(os.path.join(out_dir, "worst_cases.png"), dpi=90)


# ===================================================================== SELFTEST
INJ_SHELF_Q = 1.25
INJ_TILT_C = 2.0
INJ_GQ_K = 0.02          # Gain-Q: Q_eff = Q * (1 + 0.02 |gain|)
INJ_FLAT_PER_DB = 0.2


def _analog_shelf_db(low, f, f0, g_db, M):
    """research sec. 8 G2 Butterworth-type shelf of (integer or fractional) order M; fractional = dB crossfade."""
    def one(m):
        G = 10 ** (g_db / 20.0)
        s = 1j * (f / f0)
        if not low:
            s = 1.0 / s
        sp = s * G ** (1.0 / (2 * m))
        H = np.ones_like(sp, dtype=complex)
        for k in range(1, m // 2 + 1):
            th = (2 * k - 1) * np.pi / (2 * m)
            H *= (sp ** 2 + 2 * np.sin(th) * G ** (1.0 / m) * sp + G ** (2.0 / m)) / (sp ** 2 + 2 * np.sin(th) * sp + 1)
        if m % 2:
            H *= (sp + G ** (1.0 / m)) / (sp + 1)
        if not low:
            H = H / G
        return 20 * np.log10(np.abs(H))
    lo, hi = int(np.floor(M)), int(np.ceil(M))
    if lo == hi:
        return one(lo)
    a, b = (np.zeros_like(f) if lo == 0 else one(lo)), one(hi)
    return a + (M - lo) * (b - a)


def fake_proq_db(c, freqs):
    """The fake 'Pro-Q' magnitude for planner meta c.  Carries every injected law."""
    sh, fs, g, q, s = c["shape"], c["fs"], c.get("gain"), c.get("q_ui"), c.get("slope")
    f0 = pu.clamp_f0(c["f0"], fs)
    if sh == "all_pass":
        return np.zeros(len(freqs))
    if sh in ("notch", "band_pass"):
        return pu.matched_mag({"band_pass": "bandpass"}.get(sh, sh), fs, f0, _q_int(q if q is not None else 1.0), 0.0, freqs)
    if sh in ("low_cut", "high_cut") and s is None:
        s = 12.0
    if sh in ("bell", "tilt") and q is None:
        q = 1.0
    if sh in ("low_cut", "high_cut") and q is None:
        q = 1.0
    if sh == "bell":
        qq = q * ((1 + INJ_GQ_K * abs(g)) if c.get("gain_q") else 1.0)
        return pu.matched_mag("bell", fs, f0, _q_int(qq), g, freqs)
    if sh in ("low_shelf", "high_shelf"):
        if s in (None, 12.0):
            return pu.matched_mag(sh, fs, f0, _q_int(q if q is not None else 0.3) * INJ_SHELF_Q, g, freqs)
        return _analog_shelf_db(sh == "low_shelf", freqs, f0, g, s / 6.0)
    if sh == "tilt":
        return pu.matched_mag("tilt", fs, f0, _q_int(q), g * INJ_TILT_C, freqs)
    if sh == "flat_tilt":
        return np.clip(INJ_FLAT_PER_DB * g * np.log2(np.maximum(freqs, 1.0) / f0), -1.5 * abs(g), 1.5 * abs(g))
    if sh in ("low_cut", "high_cut"):
        bt = "highpass" if sh == "low_cut" else "lowpass"
        if s == "brickwall":
            sos = signal.ellip(14, 0.05, 110, f0 / (fs / 2), btype="high" if bt == "highpass" else "low", output="sos")
            _, h = signal.sosfreqz(sos, worN=np.asarray(freqs), fs=fs)
            return 20 * np.log10(np.abs(h) + 1e-300)
        if s == 0:
            return np.zeros(len(freqs))
        if abs(s / 6 - round(s / 6)) > 1e-6:
            lo, hi = int(np.floor(s / 6)) * 6, int(np.ceil(s / 6)) * 6
            a = np.zeros(len(freqs)) if lo == 0 else cut_candidate_db(bt, f0, 1.0, lo, fs, freqs, "all")
            b = cut_candidate_db(bt, f0, 1.0, hi, fs, freqs, "all")
            return a + (s - lo) / 6.0 * (b - a)
        return cut_candidate_db(bt, f0, q, s, fs, freqs, "all")     # injected: Q on EVERY pair
    raise ValueError(sh)


def _min_phase_ir(mag_lin, n_fft):
    full = np.concatenate([mag_lin, mag_lin[-2:0:-1]])
    c = np.fft.ifft(np.log(np.maximum(full, 1e-6))).real
    cm = np.zeros(n_fft)
    cm[0], cm[n_fft // 2] = c[0], c[n_fft // 2]
    cm[1:n_fft // 2] = 2 * c[1:n_fft // 2]
    return np.fft.ifft(np.exp(np.fft.fft(cm))).real


def fake_render(job, kit, rng_lat):
    c = job["meta"]
    fs = c["fs"]
    _, x = load_wav(os.path.join(kit, job["input"]))
    n_fft = 1 << 18
    f = np.fft.rfftfreq(n_fft, 1.0 / fs)
    mag = 10 ** (fake_proq_db(c, f) / 20.0)
    mode, res = c["mode"], c.get("res")
    if mode == "linear":
        lat = int(round(LINEAR_LAT_44K[res] * fs / 44100.0))
        h0 = np.fft.irfft(mag, n_fft)
        h = np.roll(h0, lat)
    else:
        lat = 0 if mode == "zero" else 48
        h = _min_phase_ir(mag, n_fft)
        h = np.concatenate([np.zeros(lat), h])[:n_fft]
    total = len(x) + lat
    y = np.zeros(total)
    if np.count_nonzero(x) == 1 and x[0] != 0:
        y[:min(total, len(h))] = x[0] * h[:total]
    else:
        y = signal.fftconvolve(x, h)[:total]
    return y.astype(np.float32), lat


def make_fake_results(plan_doc, kit):
    jobs = []
    for job in plan_doc["jobs"]:
        y, lat = fake_render(job, kit, None)
        outp = os.path.join(kit, job["output"])
        os.makedirs(os.path.dirname(outp), exist_ok=True)
        wavfile.write(outp, job["meta"]["fs"], np.stack([y, y], axis=1))
        applied = []
        for s in job["settings"]:
            if "real" in s:
                applied.append({"param": s["param"], "logical": s["logical"], "requested_real": s["real"],
                                "achieved_real": s["real"], "text": "%g" % s["real"]})
        rb = []
        if job["readback"]:
            rb = [{"param": p, "text": t} for p, t in zip(job["readback"], ("1.00", "12 dB/oct", "+12.0 dB", "1.00 kHz"))]
        jobs.append({"id": job["id"], "status": "ok", "output": outp, "latency_samples": lat, "latency_at_prepare": lat,
                     "applied": applied, "readback": rb})
    path = os.path.join(kit, "plan.results.json")
    with open(path, "w") as fh:
        json.dump({"plugin": "fake", "jobs": jobs}, fh)
    return path


def selftest():
    with open(planner.DEFAULT_MAP) as fh:
        pmap = json.load(fh)
    broken = planner.synthetic_dump(pmap)
    broken["parameters"] = [p for p in broken["parameters"] if "Frequency" not in p["name"]]
    try:
        planner.resolve_names(broken, pmap)
        raise AssertionError("planner should reject a dump without a frequency parameter")
    except planner.ResolveError as e:
        assert "freq" in str(e) and "closest real names" in str(e)
    print("test 1 PASS: planner aborts with candidate names when a required parameter cannot be resolved")

    tmp = tempfile.mkdtemp(prefix="proq4_selftest_")
    try:
        doc, _ = planner.build(planner.synthetic_dump(pmap), pmap, tmp, ["m0", "m1", "m2", "m3", "m4", "m5", "sweep"], True)
        assert len(doc["jobs"]) > 80, len(doc["jobs"])
        assert doc["resolved"]["freq"] == "Band 1 Frequency", doc["resolved"]
        assert all(j["input"].startswith("in/") for j in doc["jobs"])
        print("test 2 PASS: planner built %d jobs; names resolved from the dump (freq -> %r), %d skipped notes"
              % (len(doc["jobs"]), doc["resolved"]["freq"], len(doc["skipped"])))
        res = make_fake_results(doc, tmp)
        summ, cases = analyze(tmp, res)
        S = summ

        def check(name, ok, detail):
            print("%s %s: %s" % ("PASS" if ok else "FAIL", name, detail))
            assert ok, "%s: %s" % (name, detail)

        check("test 3 every planned job produced an analyzable case", len(cases) == len(doc["jobs"]),
              "%d of %d" % (len(cases), len(doc["jobs"])))
        gm1 = [c.row for c in cases if c.meta["group"] == "m1" and not c.meta["gain_q"] and c.row["err_rms"] is not None]
        worst = max(r["err_rms"] for r in gm1)
        check("test 4 bell magnitude error vs fixxy (no injection)", worst < 0.05, "worst rms %.4f dB over %d cases" % (worst, len(gm1)))
        check("test 5 bell Q-scale recovery", abs(S["bell_q_scale_median"] - 1.0) < 0.01, "%.4f (injected 1.0)" % S["bell_q_scale_median"])
        r12 = S["gain_q_ratio_by_gain"]["+12"]
        check("test 6 Gain-Q law recovery", abs(r12 - (1 + INJ_GQ_K * 12)) < 0.04, "Q_eff/Q_off @+12 dB = %.3f (injected %.3f)" % (r12, 1 + INJ_GQ_K * 12))
        check("test 7 shelf Q-map recovery", abs(S["shelf_q_factor"] - INJ_SHELF_Q) < 0.03 and abs(S["shelf_q_p"] - 1.0) < 0.03,
              "k/0.7071 = %.3f (injected %.2f), p = %.3f (injected 1)" % (S["shelf_q_factor"], INJ_SHELF_Q, S["shelf_q_p"]))
        check("test 8 tilt convention recovery", abs(S["tilt_c"] - INJ_TILT_C) < 0.06 and "PER-SIDE" in S["tilt_label"],
              "c = %.3f (injected %.1f): %s" % (S["tilt_c"], INJ_TILT_C, S["tilt_label"]))
        check("test 9 flat-tilt slope recovery", abs(S["flat_tilt_slope_per_db"] - INJ_FLAT_PER_DB) < 0.01,
              "%.4f dB/oct per dB (injected %.2f)" % (S["flat_tilt_slope_per_db"], INJ_FLAT_PER_DB))
        check("test 10 cut Q-distribution verdict", S["cut_verdict"] == "all",
              "verdict %r (injected 'all'); candidate rms %s" % (S["cut_verdict"], {k: round(v, 3) for k, v in S["cut_candidate_rms"].items()}))
        fr = {(f["shape"], f["slope"]): f for f in S["frac_slopes"]}
        for key in (("low_cut", 3.0), ("high_cut", 9.0)):
            f = fr[key]
            check("test 11 fractional slope %s %g" % key, abs(f["w"] - f["ideal"]) < 0.03 and f["rms"] < 0.5,
                  "w = %.3f (injected %.3f), residual %.3f dB" % (f["w"], f["ideal"], f["rms"]))
        check("test 12 reported latency == measured group delay", S["latency_disagreements"] == 0, "%d disagreements" % S["latency_disagreements"])
        lin = [r for r in S["modes"] if r["mode"] == "linear" and r["group"] == "m5lat" and r["fs"] == 96000 and r["res"] == "max"]
        check("test 13 linear-phase max latency @96k", lin and lin[0]["lat"] == round(66560 * 96000 / 44100),
              "%d samples" % lin[0]["lat"])
        zer = [r for r in S["modes"] if r["mode"] == "zero" and r["group"] == "m5" and r["shape"] == "bell"]
        linm = [r for r in S["modes"] if r["mode"] == "linear" and r["group"] == "m5" and r["shape"] == "bell"]
        check("test 14 latency-compensated phase", all(r["phase_analog_rms_deg"] is not None for r in zer + linm) and
              max(r["phase_analog_rms_deg"] for r in zer) < 12.0 and max(r["phase_analog_rms_deg"] for r in linm) < 1.0
              and max(abs(r["tau_est"] - r["lat"]) for r in linm) < 3.0,
              "zero-latency phase vs analog rms %.2f deg; latency-compensated linear-phase residual %.3f deg; tau_est-lat max %.2f samples" %
              (max(r["phase_analog_rms_deg"] for r in zer), max(r["phase_analog_rms_deg"] for r in linm),
               max(abs(r["tau_est"] - r["lat"]) for r in linm)))
        check("test 15 sweep == impulse", S["sweep_max_diff_db"] < 0.3, "max %.3f dB" % S["sweep_max_diff_db"])
        # fixxy error must flag the injected tilt/shelf/cut differences (analyzer is not blind)
        shelf_err = np.mean([c.row["err_rms"] for c in cases if c.meta["group"] == "m2q" and c.row["err_rms"] is not None])
        check("test 16 analyzer exposes injected deviation in the error column", shelf_err > 0.2, "shelf mean rms vs fixxy %.3f dB" % shelf_err)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("\nSUMMARY: 16 selftest checks")
    print("VERDICT: PASS")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--kit", default=DEFAULT_KIT, help="kit dir containing plan.json and out/")
    ap.add_argument("--results", default=None, help="host results json (default <kit>/plan.results.json)")
    ap.add_argument("--analysis-dir", default=None)
    ap.add_argument("--plots", action="store_true")
    ap.add_argument("--selftest", action="store_true")
    a = ap.parse_args()
    if a.selftest:
        selftest()
        return 0
    analyze(a.kit, a.results or os.path.join(a.kit, "plan.results.json"), a.analysis_dir, a.plots)
    return 0


if __name__ == "__main__":
    sys.exit(main())
