"""FabFilter Pro-Q units for fixxy EQ: Q convention, ranges, Nyquist clamp,
and session migration -- verified numerically before any C++ is touched.

WHY THESE MAPS (Stage-1 research sec 3 / G1):
  * FabFilter staff: Pro-Q displayed Q = Butterworth Q / sqrt(0.5).  So the
    value our kernels consume (RBJ/Butterworth Q, default 0.7071) is
        Q_internal = Q_ui * sqrt(0.5)          (Q_ui = 1  <->  Q_int = 0.70710678)
    This is a pure relabel of the knob: the filter *shape family* is unchanged
    (our bell is the RBJ peaking prototype), only the number shown/typed moves.
  * Third-party measurement (Pro-Q 3): half-gain-in-dB bandwidth is exactly
    1/2/3 octaves at Q_ui = 2.0/0.943/0.571 for +3/+12/+24 dB.  The RBJ
    peaking bell at Q_ui/sqrt(2) reproduces that: BW_oct = (2/ln2)*asinh(sqrt(2)/(2*Q_ui)),
    independent of gain (test 1 checks it with our matched kernel AND scipy).
  * Ranges: Q_ui 0.025..40 (internal 0.0177..28.28), gain +-30 dB,
    frequency 10 Hz..30 kHz.

NYQUIST CLAMP (test 3).  Measured, not assumed:
  * TPT-SVF (BandResponse.h/SvfBandNode.h): g = tan(pi*f0/fs).  At f0 == fs/2
    g ~ 1.6e16 (poles collapse onto z=-1: margin 0 in double) and for f0 > fs/2
    tan() goes NEGATIVE -> a1 = 1/(1+g(g+k)) flips sign -> poles OUTSIDE the unit
    circle.  Genuinely unstable, not merely inaccurate.
  * Ivantsov matched kernel: finite and nominally stable even above Nyquist
    (corrected_omega falls back to x for x<=2.001), but the curve there is a
    meaningless artefact, so it gets the same clamp.
  RULE:  f_eff = min(f, 0.49 * fs)   (applied to f0 BEFORE any kernel call,
  and in the UI curve recipe so drawn curve == filter).  The Q_ui/gain ranges
  need no extra clamp (test 3 proves it).

MIGRATION (test 4).  Old sessions stored raw internal Q in 0.1..18.
    Q_ui = Q_old / sqrt(0.5)                  (all types)
  Old gain +-24 and freq 20..20k lie inside the new ranges: no conversion.
  LP/HP cascade trap: BandResponse.h hard-codes the Butterworth reference
  0.7071 (not sqrt(0.5)) in kLast = kButter*0.7071/q.  Test 2 requires
  Q_ui=1 -> exactly Butterworth, so the port must use sqrt(0.5); that makes
  LP/HP of an old session differ by 1.4e-5 relative Q unless migrated with
  /0.7071 instead.  Test 4 quantifies both.

Run from repo root:  ./proto/.venv/bin/python proto/proq_units.py
"""
import os
import sys

import numpy as np
from scipy.optimize import brentq
from scipy.signal import freqs as scipy_freqs

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from matched_kernel import ivantsov_2nd, ivantsov_tilt  # noqa: E402  (verified, reused)
from matched_filters import matched_mag_db  # noqa: E402

SIGMA = 2.0283139124815617          # matched_kernel proto test2 sigma (= MatchedCoeffs.h)
SQRT_HALF = float(np.sqrt(0.5))
PI = np.pi

Q_UI_MIN, Q_UI_MAX, Q_UI_DEFAULT = 0.025, 40.0, 1.0
GAIN_MAX = 30.0
F_MIN, F_MAX = 10.0, 30000.0
NYQ_FRAC = 0.49

MATCHED_TYPES = ["bell", "low_shelf", "high_shelf", "tilt", "notch", "bandpass"]
GAIN_TYPES = {"bell", "low_shelf", "high_shelf", "tilt"}
SVF_SINGLE_TYPES = MATCHED_TYPES            # BandResponse.h recipes (same six)
CASCADE_TYPES = ["lowpass", "highpass"]


# ------------------------------------------------------------------ the maps
def q_internal(q_ui):
    return q_ui * SQRT_HALF


def q_ui_from_old(q_old):
    return q_old / SQRT_HALF


def clamp_f0(f0, fs):
    return min(f0, NYQ_FRAC * fs)


# ------------------------------------------------- matched-kernel wrappers
def matched_coeffs(bt, fs, f0, q_int, g):
    if bt == "tilt":
        return ivantsov_tilt(fs, f0, q_int, g, SIGMA)
    return ivantsov_2nd(bt, fs, f0, q_int, g, SIGMA)


def matched_mag(bt, fs, f0, q_int, g, freqs):
    return matched_mag_db(matched_coeffs(bt, fs, f0, q_int, g), np.asarray(freqs, float), fs)


def pole_radius(a1, a2):
    return float(np.max(np.abs(np.roots([1.0, a1, a2]))))


# -------------------- TPT-SVF recipe: port of BandResponse.h (single source)
def svf_recipe(bt, f0, gain_db, q, fs):
    A = 10 ** (gain_db / 40.0)
    t = np.tan(PI * f0 / fs)
    if bt == "bell":
        g, k = t, 1 / (q * A); m = (1.0, k * (A * A - 1), 0.0)
    elif bt == "low_shelf":
        k = 1 / q; g = t / np.sqrt(A); m = (1.0, k * (A - 1), A * A - 1)
    elif bt == "high_shelf":
        k = 1 / q; g = t * np.sqrt(A); m = (A * A, k * (1 - A) * A, 1 - A * A)
    elif bt == "tilt":
        k = 1 / q; g = t * np.sqrt(A); m = (A, k * (1 - A), 1 / A - A)
    elif bt == "notch":
        g, k = t, 1 / q; m = (1.0, -k, 0.0)
    elif bt == "bandpass":
        g, k = t, 1 / q; m = (0.0, k, 0.0)
    elif bt == "lowpass":
        g, k = t, 1 / q; m = (0.0, 0.0, 1.0)
    elif bt == "highpass":
        g, k = t, 1 / q; m = (1.0, -k, -1.0)
    else:
        raise ValueError(bt)
    return g, k, m


def svf_eval(rec, tan_f):
    g, k, (m0, m1, m2) = rec
    W = tan_f / g
    D = 1.0 - W * W + 1j * k * W
    return m0 + m1 * (1j * W) / D + m2 / D


def svf_poles(g, k):
    """z-plane poles of the TPT-SVF (bilinear image of s^2+k s+1 with s=(z-1)/(g(z+1))):
    (1+kg+g^2) z^2 + (2g^2-2) z + (1-kg+g^2) = 0."""
    return np.roots([1 + k * g + g * g, 2 * g * g - 2, 1 - k * g + g * g])


def cascade_plan(slope, q, qref):
    """Port of planLowHighPassCascade; qref is the Butterworth reference Q the
    knob is relative to (legacy code: 0.7071; new: sqrt(0.5))."""
    N = max(1, min(16, int(round(slope / 6.0))))
    n_pairs = N // 2
    qs = []
    for i in range(1, n_pairs + 1):
        kb = 2.0 * np.sin((2 * i - 1) * PI / (2 * N))
        if i == n_pairs:
            qs.append(1.0 / (kb * (qref / q)))
        else:
            qs.append(1.0 / kb)
    return qs, (N % 2 == 1)


def cascade_mag_db(bt, f0, q, slope, fs, freqs, qref):
    tan_f = np.tan(PI * np.asarray(freqs, float) / fs)
    H = np.ones(len(freqs), complex)
    qs, one_pole = cascade_plan(slope, q, qref)
    for qs_i in qs:
        H = H * svf_eval(svf_recipe(bt, f0, 0.0, qs_i, fs), tan_f)
    if one_pole:
        W = tan_f / np.tan(PI * f0 / fs)
        H = H * (1j * W / (1 + 1j * W) if bt == "highpass" else 1 / (1 + 1j * W))
    return 20 * np.log10(np.abs(H) + 1e-300)


def svf_mag_db(bt, f0, q, g, fs, freqs):
    return 20 * np.log10(np.abs(svf_eval(svf_recipe(bt, f0, g, q, fs),
                                         np.tan(PI * np.asarray(freqs, float) / fs))) + 1e-300)


# ============================================================ TEST 1
def half_gain_bw_oct(mag_fn, f0, gain_db):
    """Octaves between the two points where the response is gain_db/2 (in dB)."""
    target = gain_db / 2.0
    fn = lambda f: float(mag_fn(np.array([f]))[0]) - target
    lo = brentq(fn, f0 * 1e-3, f0, xtol=1e-10)
    hi = brentq(fn, f0, f0 * 1e3 if f0 * 1e3 < 22000 else 22000, xtol=1e-10)
    return np.log2(hi / lo)


def rbj_scipy_mag(f0, q_int, gain_db):
    A = 10 ** (gain_db / 40.0)
    def mag(freqs):
        w = 2 * PI * np.asarray(freqs) / (2 * PI * f0)
        _, h = scipy_freqs([1.0, A / q_int, 1.0], [1.0, 1.0 / (A * q_int), 1.0], worN=w)
        return 20 * np.log10(np.abs(h))
    return mag


def test1():
    print("\n=== TEST 1: Q map -> half-gain bandwidth (bell, 1 kHz @ 48 kHz) ===\n")
    fs, f0 = 48000.0, 1000.0
    cases = [(2.0, 3.0, 1.0), (0.943, 12.0, 2.0), (0.571, 24.0, 3.0)]
    exact_q = {1.0: np.sqrt(2) / (2 * np.sinh(np.log(2) / 2)),
               2.0: np.sqrt(2) / (2 * np.sinh(np.log(2))),
               3.0: np.sqrt(2) / (2 * np.sinh(1.5 * np.log(2)))}
    # Tolerances (stated, derived):
    #  analog scipy @ exact Q: 1e-6 oct (brentq + freqs round-off only).
    #  analog scipy @ published 3-digit Q: BW'(Q)*dQ with dQ<=5e-4 -> <=0.003 oct.
    #  matched @ 1 kHz/48k: the matched map still leaves a small residual
    #  (shoulder at up to 2.8 kHz): measured worst 0.006 oct, tolerance 0.01 oct.
    tol_exact, tol_pub, tol_match = 1e-6, 0.003, 0.01
    ok = True
    for qpub, g, boct in cases:
        for label, qui, tol in (("published", qpub, tol_pub), ("exact", exact_q[boct], tol_exact)):
            qi = q_internal(qui)
            bw_a = half_gain_bw_oct(rbj_scipy_mag(f0, qi, g), f0, g)
            bw_m = half_gain_bw_oct(lambda fr: matched_mag("bell", fs, f0, qi, g, fr), f0, g)
            tm, ta = tol_match, tol
            p1 = abs(bw_a - boct) < ta
            p2 = abs(bw_m - boct) < tm
            ok &= p1 and p2
            print(f"  Q_ui={qui:.6f} ({label:9s}) {g:+5.1f} dB: target {boct:.0f} oct | "
                  f"scipy RBJ {bw_a:.6f} (tol {ta:g}) [{'PASS' if p1 else 'FAIL'}] | "
                  f"matched {bw_m:.6f} (tol {tm:g}) [{'PASS' if p2 else 'FAIL'}]")
    # closed form
    for qpub, g, boct in cases:
        cf = 2 / np.log(2) * np.arcsinh(np.sqrt(2) / (2 * qpub))
        ok &= abs(cf - boct) < tol_pub
    assert ok, "test 1 failed"
    return ok


# ============================================================ TEST 2
def test2():
    print("\n=== TEST 2: Q_ui = 1 -> Butterworth 0.70710678 (LP/HP last section, shelves) ===\n")
    qi = q_internal(1.0)
    ok = abs(qi - np.sqrt(0.5)) < 1e-15
    print(f"  q_internal(1.0) = {qi:.10f}  vs sqrt(0.5) = {np.sqrt(0.5):.10f}  [{'PASS' if ok else 'FAIL'}]")
    # LP/HP last section: kLast = kB*qref/q -> must equal kB (exact Butterworth) at Q_ui=1.
    fs = 48000.0
    for N_slope in (12, 24, 48, 96):
        N = N_slope // 6
        qs, _ = cascade_plan(N_slope, qi, SQRT_HALF)
        kb = 2 * np.sin((2 * (N // 2) - 1) * PI / (2 * N))
        d = abs(1 / qs[-1] - kb)
        p = d < 1e-15
        ok &= p
        print(f"  slope {N_slope:2d}: last-section k = {1/qs[-1]:.12f} vs Butterworth {kb:.12f} |d|={d:.1e} [{'PASS' if p else 'FAIL'}]")
    # scipy Butterworth magnitude, 2nd order (N=2 -> slope 12)
    from scipy.signal import butter, freqs as sf
    fr = np.logspace(1, np.log10(2e4), 200)
    for bt, ftype in (("lowpass", "low"), ("highpass", "high")):
        for slope, order in ((12, 2), (24, 4), (48, 8), (96, 16)):
            f0 = 1000.0
            b, a = butter(order, 2 * PI * f0, btype=ftype, analog=True)
            _, h = sf(b, a, worN=2 * PI * fr)
            ref = 20 * np.log10(np.abs(h))
            # analog evaluation of OUR cascade (W = f/f0, no BLT warp): compare analog recipe
            Wf = fr / f0
            H = np.ones(len(fr), complex)
            qs, _ = cascade_plan(slope, qi, SQRT_HALF)
            for q_ in qs:
                k = 1 / q_
                s = 1j * Wf
                D = s * s + k * s + 1
                H = H * (s * s / D if bt == "highpass" else 1 / D)
            m = 20 * np.log10(np.abs(H))
            d = np.max(np.abs(m - ref))
            p = d < 1e-9
            ok &= p
            print(f"  {bt:8s} {slope:2d} dB/oct @ Q_ui=1 vs scipy butter({order}) analog: max|d| = {d:.2e} dB [{'PASS' if p else 'FAIL'}]")
    # Shelf: at Q=sqrt(.5) the 2nd-order shelf is the Butterworth (Holters-Zolzer) shelf:
    # analog 2nd-order shelf with half-gain at fc (dB) and no overshoot.
    for g in (6.0, 12.0, -12.0, 30.0):
        A = 10 ** (g / 40)
        for bt in ("low_shelf", "high_shelf"):
            fr = np.logspace(0, 3, 4000) * 20.0     # around f0 = 1k
            rec = svf_recipe(bt, 1000.0, g, qi, 48000.0)
            # analog (unwarped) evaluation: tan_f/g -> W = f/f0_eff; use W directly
            gk, k, (m0, m1, m2) = rec
            # shelf pivot: cutoff shifts by sqrt(A) in the analog prototype
            W = fr / 1000.0 / (np.sqrt(A) if bt == "high_shelf" else 1 / np.sqrt(A))
            s = 1j * W
            D = s * s + k * s + 1
            H = m0 + m1 * s / D + m2 / D
            mag = 20 * np.log10(np.abs(H))
            # Butterworth shelf closed form: H_HS = A^2... compare with explicit
            # Holters-Zolzer: |H|^2 monotone, no overshoot beyond [0,g]
            lo, hi = min(0, g), max(0, g)
            mono = np.all(np.diff(mag) * np.sign(g if bt == "high_shelf" else -g) >= -1e-9)
            nov = mag.min() >= lo - 1e-9 and mag.max() <= hi + 1e-9
            half = abs(float(np.interp(1000.0, fr, mag)) - g / 2)
            # k == sqrt(2) is the Butterworth damping
            kp = abs(k - np.sqrt(2)) < 1e-12
            p = mono and nov and half < 5e-3 and kp
            ok &= p
            print(f"  {bt:10s} {g:+5.1f} dB Q_ui=1: k={k:.8f} (sqrt2) monotone={mono} no-overshoot={nov} "
                  f"half-gain@f0 err={half:.1e} dB [{'PASS' if p else 'FAIL'}]")
    assert ok, "test 2 failed"
    return ok


# ============================================================ TEST 3
def grid_params():
    qui = np.unique(np.concatenate([np.logspace(np.log10(Q_UI_MIN), np.log10(Q_UI_MAX), 11), [1.0]]))
    gains = [-GAIN_MAX, -12.0, 0.0, 12.0, GAIN_MAX]
    fl = list(np.logspace(np.log10(F_MIN), np.log10(F_MAX), 25))
    return qui, gains, fl


def check_grid(clamp, label):
    qui, gains, fl = grid_params()
    stats = dict(n=0, nonfinite=0, unstable=0, minmargin_m=(9, None), minmargin_s=(9, None),
                 nonfinite_mag=0)
    probe = np.logspace(1, np.log10(20000), 48)
    for fs in (44100.0, 48000.0, 96000.0, 192000.0):
        pf = probe[probe < 0.49 * fs]
        specials = [0.3 * fs, 0.45 * fs, 0.49 * fs, 0.4999 * fs, 0.5 * fs, 0.51 * fs, 0.75 * fs]
        for f in fl + specials:
            if f < F_MIN or (f > F_MAX and f not in specials):
                continue
            if f in specials and f > F_MAX:
                continue
            f_eff = clamp_f0(f, fs) if clamp else f
            for bt in MATCHED_TYPES + CASCADE_TYPES:
                for q in qui:
                    qi = q_internal(q)
                    for g in (gains if bt in GAIN_TYPES else [0.0]):
                        stats["n"] += 1
                        key = (bt, fs, f, q, g)
                        # matched kernel (not LP/HP: those ship on the SVF path)
                        if bt in MATCHED_TYPES:
                            try:
                                with np.errstate(all="raise"):
                                    c = matched_coeffs(bt, fs, f_eff, qi, g)
                                    mag = matched_mag_db(c, pf, fs)
                                fin = np.all(np.isfinite(c)) and np.all(np.isfinite(mag))
                            except (FloatingPointError, ValueError):
                                fin = False
                            if not fin:
                                stats["nonfinite"] += 1
                                continue
                            r = pole_radius(c[3], c[4])
                            m = 1 - r
                            if m <= 0:
                                stats["unstable"] += 1
                            if m < stats["minmargin_m"][0]:
                                stats["minmargin_m"] = (m, key)
                        # SVF kernel: single section for the six types; for LP/HP the
                        # cascade sections (slopes 12..96) -- here the last-section Q.
                        secs = []
                        if bt in SVF_SINGLE_TYPES:
                            secs = [svf_recipe(bt, f_eff, g, qi, fs)]
                        else:
                            for slope in (12, 24, 48, 96):
                                qs, _ = cascade_plan(slope, qi, SQRT_HALF)
                                secs += [svf_recipe(bt, f_eff, 0.0, qq, fs) for qq in qs]
                        for rec in secs:
                            gg, k, _m = rec
                            if not (np.isfinite(gg) and np.isfinite(k)):
                                stats["nonfinite"] += 1
                                continue
                            rr = float(np.max(np.abs(svf_poles(gg, k))))
                            if not np.isfinite(rr):
                                stats["nonfinite"] += 1
                                continue
                            mg = 1 - rr
                            if mg <= 0 or gg <= 0:
                                stats["unstable"] += 1
                            if mg < stats["minmargin_s"][0]:
                                stats["minmargin_s"] = (mg, key)
    return stats


def test3():
    print("\n=== TEST 3: extended ranges + Nyquist clamp (fs 44.1/48/96/192k) ===\n")
    print("  Q_ui 0.025..40 (internal 0.0177..28.28), gain +-30, f 10..30k + specials near/above Nyquist")
    # (a) what the kernels do WITHOUT the clamp
    # Targeted: a few f0 values at/above Nyquist
    fs = 44100.0
    print("\n  (a) UNCLAMPED behaviour as f0 -> fs/2 and beyond (fs=44.1k, bell +12 dB, Q_ui=1):")
    qi = q_internal(1.0)
    for ratio in (0.45, 0.49, 0.4999, 0.5, 0.51, 0.6, 0.68):
        f0 = ratio * fs
        c = matched_coeffs("bell", fs, f0, qi, 12.0)
        rm = pole_radius(c[3], c[4])
        rec = svf_recipe("bell", f0, 12.0, qi, fs)
        rs = float(np.max(np.abs(svf_poles(rec[0], rec[1]))))
        print(f"    f0={ratio:.4f}*fs  matched: finite={bool(np.all(np.isfinite(c)))} |pole|={rm:.9f} | "
              f"SVF: g={rec[0]:+.3e} |pole|={rs:.9f} {'UNSTABLE' if rs >= 1 or rec[0] <= 0 else ''}")
    # (b) full grid unclamped (expected: failures) vs clamped
    s_un = check_grid(False, "unclamped")
    print(f"\n  (b) unclamped grid: {s_un['n']} configs -> unstable/g<=0 = {s_un['unstable']}, "
          f"non-finite = {s_un['nonfinite']}")
    assert s_un["unstable"] > 0, "expected the SVF to fail above Nyquist without a clamp"
    s = check_grid(True, "clamped")
    mm, km = s["minmargin_m"]
    ms, ks = s["minmargin_s"]
    print(f"  (c) clamped f_eff = min(f, {NYQ_FRAC}*fs): {s['n']} configs -> unstable = {s['unstable']}, "
          f"non-finite = {s['nonfinite']}")
    print(f"      min pole margin (1-|p|), matched kernel: {mm:.3e}  at {km}")
    print(f"      min pole margin (1-|p|), SVF sections  : {ms:.3e}  at {ks}")
    ok = s["unstable"] == 0 and s["nonfinite"] == 0 and mm > 0 and ms > 0
    print(f"  [{'PASS' if ok else 'FAIL'}] all stable + finite coefficients/magnitudes on the whole grid")
    assert ok, "test 3 failed"
    return ok, mm, ms


# ============================================================ TEST 4
def test4():
    print("\n=== TEST 4: session migration Q_ui = Q_old/sqrt(0.5) (old Q 0.1..18) ===\n")
    q_olds = [0.1, 0.3, 0.7071, 1.5, 6.0, 18.0]
    fs_list = (44100.0, 48000.0, 96000.0)
    f0s = (20.0, 100.0, 1000.0, 5000.0, 20000.0)
    gains = (-24.0, -6.0, 6.0, 24.0)
    freqs = np.logspace(np.log10(20), np.log10(20000), 200)
    worst = {}
    worst_uniform_lphp = 0.0
    for bt in MATCHED_TYPES + CASCADE_TYPES:
        w = 0.0
        for fs in fs_list:
            fq = freqs[freqs < 0.49 * fs]
            for f0 in f0s:
                fe = clamp_f0(f0, fs)
                for qo in q_olds:
                    for g in (gains if bt in GAIN_TYPES else (0.0,)):
                        if bt in MATCHED_TYPES:
                            before = matched_mag(bt, fs, fe, qo, g, fq)
                            after = matched_mag(bt, fs, fe, q_internal(q_ui_from_old(qo)), g, fq)
                            w = max(w, np.max(np.abs(before - after)))
                            b2 = svf_mag_db(bt, fe, qo, g, fs, fq)
                            a2 = svf_mag_db(bt, fe, q_internal(q_ui_from_old(qo)), g, fs, fq)
                            w = max(w, np.max(np.abs(b2 - a2)))
                        else:
                            for slope in (12, 24, 48, 96):
                                before = cascade_mag_db(bt, fe, qo, slope, fs, fq, 0.7071)  # legacy code
                                # exact LP/HP migration: kLast=kB*0.7071/q_old == kB*sqrt(.5)/(Q_ui*sqrt(.5))
                                q_ui_exact = qo / 0.7071
                                after = cascade_mag_db(bt, fe, q_internal(q_ui_exact), slope, fs, fq, SQRT_HALF)
                                w = max(w, np.max(np.abs(before - after)))
                                # uniform rule drift
                                after_u = cascade_mag_db(bt, fe, q_internal(q_ui_from_old(qo)), slope, fs, fq, SQRT_HALF)
                                worst_uniform_lphp = max(worst_uniform_lphp, np.max(np.abs(before - after_u)))
        worst[bt] = w
        p = w < 1e-9
        print(f"  {bt:10s} max|before-after| = {w:.2e} dB [{'PASS' if p else 'FAIL'}]")
        assert p, f"migration changed {bt} response"
    print(f"\n  LP/HP with the UNIFORM rule Q_ui=Q_old/sqrt(0.5) and sqrt(0.5) reference (cascade "
          f"constant 0.7071 -> sqrt(0.5)): max drift {worst_uniform_lphp:.2e} dB (information only)")
    print("  LP/HP exact rule: Q_ui = Q_old/0.7071 (reproduces the legacy kLast = kB*0.7071/q bit-for-bit);")
    print("  all other types: Q_ui = Q_old/sqrt(0.5).  Old gain +-24 dB and freq 20..20k are inside")
    print("  the new +-30 dB / 10..30k ranges: [PASS] no conversion needed")
    assert 24 <= GAIN_MAX and F_MIN <= 20 and 20000 <= F_MAX
    return worst, worst_uniform_lphp


# ============================================================ main
if __name__ == "__main__":
    ok1 = test1()
    ok2 = test2()
    ok3, mm, ms = test3()
    worst, drift = test4()
    print("\n" + "=" * 72 + "\nSUMMARY\n" + "=" * 72)
    print(f"Test 1 (half-gain BW 1/2/3 oct):   [{'PASS' if ok1 else 'FAIL'}]")
    print(f"Test 2 (Q_ui=1 == Butterworth):    [{'PASS' if ok2 else 'FAIL'}]")
    print(f"Test 3 (ranges + clamp, stable):   [{'PASS' if ok3 else 'FAIL'}]  "
          f"min margin matched={mm:.3e} svf={ms:.3e}; clamp f_eff=min(f,{NYQ_FRAC}*fs)")
    print(f"Test 4 (migration identity):       [PASS] worst {max(worst.values()):.2e} dB; "
          f"uniform-rule LP/HP drift {drift:.2e} dB")
    allok = ok1 and ok2 and ok3
    print(f"\nVERDICT: {'GO' if allok else 'NO-GO'}")
