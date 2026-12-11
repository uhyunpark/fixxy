#pragma once

#include <cmath>
#include <cstdio>
#include <string>

/**
    FabFilter Pro-Q parameter units for the fixxy EQ — the ONE place the
    user-facing Q convention, the parameter ranges, the Nyquist clamp and the
    legacy-session migration rule are defined. JUCE-free, header-only.

    Consumers (all of them go through this header, none re-derive):
      - plugins/eq/PluginProcessor.cpp: APVTS ranges, Q_ui -> internal Q at the
        audio boundary, state-version migration.
      - plugins/eq/ui/CurveView.h, DraggerLayer.h: the UI curve/handle evaluator
        (same Q_ui -> internal map as the processor), Q gesture limits.
      - dsp/BandResponse.h, dsp/MatchedCoeffs.h, dsp/SvfBandNode.h: clampF0()
        before every kernel AND UI-curve coefficient design.
      - dsp/EqSchema.h: ranges/defaults the LLM schema publishes.

    Ground truth: proto/proq_units.py (VERIFIED: half-gain bandwidth 1/2/3 oct
    at Q_ui 2/0.943/0.571, Q_ui=1 == exact Butterworth, full-grid stability
    with the clamp, migration identity). Fixtures:
    test/proq_units_fixtures.h (proto/dump_proq_units_fixtures.py).

    WHY Q_internal = Q_ui * sqrt(0.5) (the DSP "why"): Pro-Q's displayed Q is
    the Butterworth/RBJ Q divided by sqrt(0.5), so "Q 1" is the maximally-flat
    2nd-order shape (internal 0.70710678). Our kernels keep consuming the
    RBJ/Butterworth Q; only the number the user sees and types moves. It is a
    pure relabel — the bell/shelf shape family does not change.

    WHY the clamp: the TPT-SVF's g = tan(pi*f0/fs) diverges at fs/2 and turns
    NEGATIVE above it (poles leave the unit circle — genuinely unstable), and
    the matched design's response above Nyquist is a meaningless artefact. A
    30 kHz band in a 44.1 kHz session therefore runs (and is drawn) at
    0.49*fs. Applied inside the shared recipe functions so drawn == heard.
*/
namespace proqunits {

// sqrt(0.5) to full double precision (== std::sqrt(0.5) bit-for-bit).
inline constexpr double kSqrtHalf = 0.70710678118654752440;

// --- User-facing ranges (APVTS layout + schema) ---
inline constexpr double kQUiMin = 0.025;
inline constexpr double kQUiMax = 40.0;
inline constexpr double kQUiDefault = 1.0;

inline constexpr double kGainMinDb = -30.0;
inline constexpr double kGainMaxDb = 30.0;
inline constexpr double kGainStepDb = 0.1;

inline constexpr double kFreqMinHz = 10.0;
inline constexpr double kFreqMaxHz = 30000.0;
inline constexpr double kFreqSkewCentreHz = 1000.0;  // JUCE setSkewForCentre

// --- Nyquist clamp ---
inline constexpr double kNyquistFrac = 0.49;

/** Pro-Q display Q -> the RBJ/Butterworth Q every kernel consumes. ALL types. */
inline constexpr double qInternal(double qUi) { return qUi * kSqrtHalf; }

/** Inverse of qInternal (display of an internal Q). */
inline constexpr double qUiFromInternal(double qInt) { return qInt / kSqrtHalf; }

/** f_eff = min(f, 0.49*fs). Applied to f0 before every coefficient design
    (kernel and UI). Also used as the hold point for UI curve evaluation
    above the clamp, so a band handle and its drawn curve agree. */
inline double clampF0(double f0, double fs) {
    const double lim = kNyquistFrac * fs;
    return f0 < lim ? f0 : lim;
}

// --- Q knob normalisation: exact log map, geometric centre == 1.0 ---
// sqrt(0.025 * 40) == 1, so the default sits exactly at knob/automation centre
// and every octave of Q is the same knob distance (Pro-Q-style).
inline double qUiFromNormalised(double x) {
    x = x < 0.0 ? 0.0 : (x > 1.0 ? 1.0 : x);
    return kQUiMin * std::exp(x * std::log(kQUiMax / kQUiMin));
}

inline double qUiToNormalised(double qUi) {
    if (!(qUi > kQUiMin)) return 0.0;  // also catches NaN
    if (qUi >= kQUiMax) return 1.0;
    return std::log(qUi / kQUiMin) / std::log(kQUiMax / kQUiMin);
}

/** Text shown for a Q_ui value: 3 decimals below 1 (0.025 .. 0.999), 2 at and
    above (1.00 .. 40.00). */
inline std::string formatQ(double qUi) {
    char buf[32];
    std::snprintf(buf, sizeof buf, qUi < 0.9995 ? "%.3f" : "%.2f", qUi);
    return buf;
}

// ======================================================================
// Session migration (legacy state -> eqStateVersion 2)
// ======================================================================
//
// Legacy sessions stored the RAW INTERNAL Q (range 0.1..18, default 0.7071).
// Exact rules (proto/proq_units.py test 4):
//   Lowpass/Highpass: Q_ui = Q_old / 0.7071  — the legacy cascade used the
//       literal 0.7071 as its Butterworth reference (kLast = kB*0.7071/q); the
//       new one uses sqrt(0.5), and kB*sqrt(.5)/(Q_ui*sqrt(.5)) == kB*0.7071/Q_old,
//       so old LP/HP sessions null.
//   all other types:  Q_ui = Q_old / sqrt(0.5)  — exact inverse of qInternal().
//   then, if |Q_old - 0.7071| < 5e-5, Q_ui = 1.0 exactly (the old default reads
//   "1.00"; for non-LP/HP types this moves internal Q by 6.8e-6 relative,
//   ~1e-4 dB worst).
// Gain (+-24 dB) and freq (20..20k Hz) lie inside the new ranges: untouched.

inline constexpr int kStateVersion = 2;
inline constexpr const char* kStateVersionProperty = "eqStateVersion";
inline constexpr double kLegacyButterworthQ = 0.7071;
inline constexpr double kLegacyDefaultSnapTol = 5.0e-5;

// svfcoeffs::Type ordinals (BandResponse.h); duplicated as ints so this header
// stays dependency-free. ProqUnitsTest pins them against the enum.
inline constexpr int kTypeLowpassOrdinal = 6;
inline constexpr int kTypeHighpassOrdinal = 7;

inline double migrateLegacyQ(int typeOrdinal, double qOld) {
    const bool lphp = (typeOrdinal == kTypeLowpassOrdinal || typeOrdinal == kTypeHighpassOrdinal);
    double qUi = lphp ? (qOld / kLegacyButterworthQ) : (qOld / kSqrtHalf);
    if (std::fabs(qOld - kLegacyButterworthQ) < kLegacyDefaultSnapTol)
        qUi = 1.0;
    return qUi;
}

/** Pure migration over an abstract state. `State` provides:
        bool hasVersion() const;
        void setVersion(int);
        bool get(const std::string& id, double& out) const;   // false if absent
        void set(const std::string& id, double value);
    Band ids follow the APVTS pattern "band<N>Type" / "band<N>Q", N = 1..numBands.
    A missing Type reads as Bell (its APVTS default); a missing Q is left absent
    (APVTS then falls back to the NEW default, 1.0 — already Pro-Q units).
    Returns true iff the state was legacy and has been converted. Idempotent:
    the version mark it writes makes a second call a no-op, and a version-2
    state is never touched. */
template <typename State>
bool migrateLegacyEqState(State& s, int numBands) {
    if (s.hasVersion())
        return false;
    for (int n = 1; n <= numBands; ++n) {
        const std::string prefix = "band" + std::to_string(n);
        double typeVal = 0.0;
        const int type = s.get(prefix + "Type", typeVal)
                             ? static_cast<int>(std::lround(typeVal))
                             : 0;
        double qOld = 0.0;
        if (s.get(prefix + "Q", qOld))
            s.set(prefix + "Q", migrateLegacyQ(type, qOld));
    }
    s.setVersion(kStateVersion);
    return true;
}

}  // namespace proqunits
