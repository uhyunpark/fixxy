// Pro-Q units port check: dsp/ProQUnits.h + the Nyquist clamp inside
// BandResponse.h / MatchedCoeffs.h / SvfBandNode.h vs. the VERIFIED proto
// (proto/proq_units.py) through test/proq_units_fixtures.h
// (proto/dump_proq_units_fixtures.py — never hand-copied).
//
//   1. Constants: ranges, sqrt(0.5), clamp fraction == proto; type ordinals.
//   2. Per fixture: internal Q (1e-15 rel), clamped f0 (exact), matched
//      coefficients from the REQUESTED f0 (proves the clamp lives inside
//      computeBiquad) to 1e-9 rel (Notch: 1e-6, see kNotchCoeffTol), magnitudes
//      (kernel coefficients AND the UI prepareBandEval path) to 1e-8 dB above
//      -60 dB and 1e-9 in linear |H| below; LP/HP last-section Q to 1e-12 rel and
//      cascade magnitudes (UI evaluator) to 1e-9 dB.
//   3. Kernel: SvfBandNode impulse response at the requested (unclamped) f0 is
//      finite/bounded for every fixture, its DFT matches the fixture magnitude
//      where the IR has decayed, and f0 > 0.49*fs runs sample-identical to
//      f0 = 0.49*fs (incl. the odd-order one-pole section).
//   4. Q knob map (exact log, centre 1.0) and text formatting.
//   5. Session migration: legacy XML -> migrated values (exact rules), LP/HP
//      legacy null, other types within 2e-4 dB, version-2 state untouched,
//      idempotent.
//
// Plain C++ console target — no JUCE.

#include <algorithm>
#include <cmath>
#include <complex>
#include <cstdio>
#include <map>
#include <string>
#include <vector>

#include "dsp/BandResponse.h"
#include "dsp/MatchedCoeffs.h"
#include "dsp/ProQUnits.h"
#include "dsp/SvfBandNode.h"
#include "proq_units_fixtures.h"

namespace {

bool gAllPass = true;

void check(const char* tag, const std::string& name, bool cond, const std::string& detail) {
    if (!cond) gAllPass = false;
    std::printf("[%s] %s: %s -- %s\n", tag, cond ? "PASS" : "FAIL", name.c_str(), detail.c_str());
}

std::string fmt(const char* f, double a, double b = 0.0) {
    char buf[256];
    std::snprintf(buf, sizeof buf, f, a, b);
    return buf;
}

double relErr(double got, double ref) {
    const double d = std::fabs(got - ref);
    const double s = std::fabs(ref);
    return s > 1e-300 ? d / s : d;
}

// Gates (measured, stated):
//  * coefficients 1e-9 relative. Linux glibc vs numpy measures 2e-14, but
//    macOS libm measured 2.87e-10 on the extreme corner (bell, 10 Hz,
//    Q_ui 0.025, -30 dB, 96 kHz): there the phi-map arithmetic amplifies
//    1-ulp transcendental differences ~1e6x. Same formula, different libm;
//    the magnitude gate below (the audible quantity) still holds at ~2.5e-9 dB
//    on both platforms. 1e-9 still catches any formula/porting error, which
//    shows up at >=1e-6.
//  * Notch 1e-6 relative: the matched notch ZERO is phi1/phi2 at y=0, where
//    nu + kappa cancels to pure roundoff and sqrt() lifts it to ~1e-8
//    (MatchedCoeffs.h phi1 comment; pre-existing kernel property, independent
//    of this port). Measured 1.8e-7 on the clamped 25 kHz notch.
//  * magnitudes 1e-8 dB where |H| > -60 dB: the 30 Hz / Q_ui 20 bandpass at
//    192 kHz has a pole 3.5e-5 from the unit circle; evaluating
//    1 + a1 z^-1 + a2 z^-2 there cancels ~5 digits (measured 1.8e-9 dB with
//    bit-identical coefficients). Below -60 dB compare linear |H| to 1e-9
//    (a notch centre is a numerical zero; its dB value is meaningless).
constexpr double kCoeffTol = 1e-9;
constexpr double kNotchCoeffTol = 1e-6;
constexpr double kMagTolDb = 1e-8;
constexpr double kDeepLinTol = 1e-9;

bool magClose(double gotDb, double refDb, double& errOut) {
    if (refDb < -60.0) {
        errOut = std::fabs(std::pow(10.0, gotDb / 20.0) - std::pow(10.0, refDb / 20.0));
        return errOut < kDeepLinTol;
    }
    errOut = std::fabs(gotDb - refDb);
    return errOut < kMagTolDb;
}

constexpr double kPi = 3.14159265358979323846;
using Type = svfcoeffs::Type;

// ============================================================ 1
void testConstants() {
    check("const", "kSqrtHalf == fixture == std::sqrt(0.5) (bit-exact)",
          proqunits::kSqrtHalf == proqfix::kSqrtHalf && proqunits::kSqrtHalf == std::sqrt(0.5), "");
    check("const", "kNyquistFrac == proto", proqunits::kNyquistFrac == proqfix::kNyquistFrac, "");
    check("const", "Q_ui range/default == proto",
          proqunits::kQUiMin == proqfix::kQUiMin && proqunits::kQUiMax == proqfix::kQUiMax &&
              proqunits::kQUiDefault == proqfix::kQUiDefault,
          "0.025..40, default 1");
    check("const", "gain/freq ranges == proto",
          proqunits::kGainMaxDb == proqfix::kGainMaxDb && proqunits::kGainMinDb == -proqfix::kGainMaxDb &&
              proqunits::kFreqMinHz == proqfix::kFreqMinHz && proqunits::kFreqMaxHz == proqfix::kFreqMaxHz,
          "+-30 dB, 10..30k Hz");
    check("const", "LP/HP ordinals match svfcoeffs::Type",
          proqunits::kTypeLowpassOrdinal == static_cast<int>(Type::Lowpass) &&
              proqunits::kTypeHighpassOrdinal == static_cast<int>(Type::Highpass),
          "");
}

// ============================================================ 2
void testFixtures() {
    double worstQ = 0, worstC = 0, worstNotchC = 0, worstMag = 0, worstUi = 0, worstDeep = 0;
    double worstLastQ = 0, worstCasc = 0;
    int nMag = 0, nClamped = 0;
    bool fEffOk = true;
    for (const auto& fx : proqfix::kFixtures) {
        const Type type = static_cast<Type>(fx.typeOrdinal);
        const double qi = proqunits::qInternal(fx.qUi);
        worstQ = std::max(worstQ, relErr(qi, fx.qInternal));
        const double fe = proqunits::clampF0(fx.fRequested, fx.fs);
        fEffOk &= (fe == fx.fEff);
        nClamped += (fx.fEff != fx.fRequested);

        if (fx.matched) {
            // Requested f0 on purpose: the clamp must happen inside computeBiquad.
            const matched::Biquad bq =
                matched::computeBiquad(type, fx.fs, fx.fRequested, qi, fx.gainDb);
            const double e = std::max({relErr(bq.b0, fx.b0), relErr(bq.b1, fx.b1),
                                       relErr(bq.b2, fx.b2), relErr(bq.a1, fx.a1),
                                       relErr(bq.a2, fx.a2)});
            const bool isNotch = (type == Type::Notch);
            if (isNotch) worstNotchC = std::max(worstNotchC, e);
            else worstC = std::max(worstC, e);
            if (e > (isNotch ? kNotchCoeffTol : kCoeffTol))
                check("fixture", std::string(fx.name) + " coeffs", false, fmt("err %.3e", e));
            const matched::BandEval ui =
                matched::prepareBandEval(type, fx.fRequested, qi, fx.gainDb, fx.slope, fx.fs);
            for (int m = 0; m < fx.nMag; ++m) {
                const auto& ms = fx.mag[static_cast<std::size_t>(m)];
                const double got = matched::biquadMagnitudeDb(bq, fx.fs, ms.f);
                const double gotUi = ui.magnitudeDb(ms.f);
                double e1 = 0.0, e2 = 0.0;
                const bool ok1 = magClose(got, ms.magDb, e1);
                const bool ok2 = magClose(gotUi, ms.magDb, e2);
                if (ms.magDb >= -60.0) {
                    worstMag = std::max(worstMag, e1);
                    worstUi = std::max(worstUi, e2);
                } else {
                    worstDeep = std::max({worstDeep, e1, e2});
                }
                if (!ok1 || !ok2)
                    check("fixture", std::string(fx.name) + " mag", false,
                          fmt("f=%g err %.3e", ms.f, std::max(e1, e2)));
                ++nMag;
            }
        } else {
            const svfcoeffs::CascadePlan plan = svfcoeffs::planLowHighPassCascade(fx.slope, qi);
            const double lastQ = plan.sectionQ[static_cast<std::size_t>(plan.numSections - 1)];
            worstLastQ = std::max(worstLastQ, relErr(lastQ, fx.lastSectionQ));
            for (int m = 0; m < fx.nMag; ++m) {
                const auto& ms = fx.mag[static_cast<std::size_t>(m)];
                const double got = matched::bandMagnitudeDb(type, fx.fRequested, qi, 0.0, fx.slope,
                                                            fx.fs, ms.f);
                const double e = std::fabs(got - ms.magDb);
                const double tol = std::fabs(ms.magDb) > 100.0 ? 1e-9 * std::fabs(ms.magDb) : 1e-9;
                worstCasc = std::max(worstCasc, std::fabs(ms.magDb) > 100.0 ? e / std::fabs(ms.magDb) : e);
                if (e > tol)
                    check("fixture", std::string(fx.name) + " cascade mag", false,
                          fmt("f=%g err %.3e", ms.f, e));
                ++nMag;
            }
        }
    }
    check("fixture", "internal Q = Q_ui*sqrt(0.5) (all 26)", worstQ < 1e-15, fmt("worst rel %.3e", worstQ));
    check("fixture", "f_eff = min(f, 0.49 fs) exact", fEffOk && nClamped >= 5,
          fmt("%g fixtures clamped", nClamped));
    check("fixture", "matched coeffs from REQUESTED f0 (clamp inside)", worstC < kCoeffTol,
          fmt("worst rel %.3e (gate 1e-9)", worstC));
    check("fixture", "notch coeffs (zero-at-y=0 sqrt conditioning)", worstNotchC < kNotchCoeffTol,
          fmt("worst rel %.3e (gate 1e-6)", worstNotchC));
    check("fixture", "matched magnitudes (kernel coeffs)", worstMag < kMagTolDb,
          fmt("worst %.3e dB (gate 1e-8)", worstMag));
    check("fixture", "matched magnitudes (UI prepareBandEval)", worstUi < kMagTolDb,
          fmt("worst %.3e dB (gate 1e-8)", worstUi));
    check("fixture", "deep (< -60 dB) samples, linear |H|", worstDeep < kDeepLinTol,
          fmt("worst %.3e (gate 1e-9)", worstDeep));
    check("fixture", "LP/HP last-section Q (sqrt(0.5) reference)", worstLastQ < 1e-12,
          fmt("worst rel %.3e", worstLastQ));
    check("fixture", "LP/HP cascade magnitudes (UI evaluator)", worstCasc < 1e-9,
          fmt("worst %.3e (dB or rel beyond 100 dB)", worstCasc));
    std::printf("         (%d magnitude samples compared)\n", nMag);
}

// ============================================================ 3
std::vector<float> impulseResponse(const SvfBandNode::BandParams& p, double fs, int n) {
    SvfBandNode node;
    node.prepare(fs, n, 1);
    node.setParams(p);
    std::vector<float> buf(static_cast<std::size_t>(n), 0.0f);
    buf[0] = 1.0f;
    float* ch[1] = {buf.data()};
    node.process(ch, 1, n);
    return buf;
}

double dftDb(const std::vector<float>& ir, double fs, double f) {
    std::complex<double> acc(0.0, 0.0);
    const double w = 2.0 * kPi * f / fs;
    for (std::size_t k = 0; k < ir.size(); ++k) {
        const double ph = -w * static_cast<double>(k);
        acc += static_cast<double>(ir[k]) * std::complex<double>(std::cos(ph), std::sin(ph));
    }
    const double m = std::abs(acc);
    return 20.0 * std::log10(m > 1e-300 ? m : 1e-300);
}

void testKernel() {
    constexpr int kN = 1 << 17;
    bool allFinite = true;
    double worst = 0.0;
    int nCmp = 0, nFx = 0;
    for (const auto& fx : proqfix::kFixtures) {
        SvfBandNode::BandParams p;
        p.type = static_cast<Type>(fx.typeOrdinal);
        p.f0 = fx.fRequested;  // unclamped on purpose
        p.q = proqunits::qInternal(fx.qUi);
        p.gainDb = fx.gainDb;
        p.slope = fx.slope > 0.0 ? fx.slope : 12.0;
        const auto ir = impulseResponse(p, fx.fs, kN);
        float peak = 0.0f, tail = 0.0f;
        bool fin = true;
        for (std::size_t k = 0; k < ir.size(); ++k) {
            fin &= std::isfinite(ir[k]);
            peak = std::max(peak, std::fabs(ir[k]));
            if (k + 4096 >= ir.size()) tail = std::max(tail, std::fabs(ir[k]));
        }
        allFinite &= fin && peak < 1e3f;
        if (!fin || peak >= 1e3f)
            check("kernel", std::string(fx.name) + " stable", false, fmt("peak %g", peak));
        if (tail > 1e-9f) continue;  // not decayed within kN: truncated DFT meaningless
        ++nFx;
        for (int m = 0; m < fx.nMag; ++m) {
            const auto& ms = fx.mag[static_cast<std::size_t>(m)];
            if (ms.magDb < -100.0) continue;  // float-output noise floor
            const double e = std::fabs(dftDb(ir, fx.fs, ms.f) - ms.magDb);
            worst = std::max(worst, e);
            ++nCmp;
        }
    }
    check("kernel", "every fixture finite + bounded at the REQUESTED f0", allFinite, "SvfBandNode IR");
    check("kernel", "IR DFT == fixture magnitude", worst < 0.01 && nCmp > 100,
          fmt("worst %.3e dB over %g samples (gate 0.01 dB, float output)", worst, nCmp));
    std::printf("         (%d decayed fixtures compared)\n", nFx);

    // f0 above the clamp must run sample-identical to f0 = 0.49*fs.
    bool same = true;
    for (const Type t : {Type::Lowpass, Type::Highpass, Type::Bell, Type::HighShelf, Type::Notch}) {
        for (const double slope : {12.0, 18.0, 96.0}) {
            SvfBandNode::BandParams a;
            a.type = t; a.q = proqunits::qInternal(2.0); a.gainDb = 9.0; a.slope = slope;
            SvfBandNode::BandParams b = a;
            a.f0 = 30000.0;
            b.f0 = proqunits::kNyquistFrac * 44100.0;
            same &= impulseResponse(a, 44100.0, 4096) == impulseResponse(b, 44100.0, 4096);
        }
    }
    check("kernel", "f0=30k @44.1k runs identical to f0=0.49*fs (incl. one-pole)", same, "");

    // Dynamic detector bandpass is designed through computeBiquad -> clamped too.
    SvfBandNode::BandParams d;
    d.type = Type::Bell; d.f0 = 30000.0; d.q = proqunits::qInternal(1.0); d.gainDb = -6.0;
    d.dynEnabled = true; d.dynRangeDb = -12.0; d.dynThresholdDb = -40.0;
    std::vector<float> noise(1 << 15);
    unsigned s = 12345u;
    for (auto& v : noise) { s = s * 1664525u + 1013904223u; v = static_cast<float>(s >> 8) / 16777216.0f - 0.5f; }
    SvfBandNode node;
    node.prepare(44100.0, static_cast<int>(noise.size()), 1);
    node.setParams(d);
    float* ch[1] = {noise.data()};
    node.process(ch, 1, static_cast<int>(noise.size()));
    bool dfin = true;
    for (float v : noise) dfin &= std::isfinite(v) && std::fabs(v) < 100.0f;
    check("kernel", "dynamic band at f0=30k @44.1k finite/bounded", dfin && std::isfinite(node.getOffsetDb()),
          fmt("final offset %.3f dB", node.getOffsetDb()));
}

// ============================================================ 4
void testKnobMap() {
    check("knob", "normalised 0 / 0.5 / 1 -> 0.025 / 1.0 / 40",
          std::fabs(proqunits::qUiFromNormalised(0.0) - 0.025) < 1e-15 &&
              std::fabs(proqunits::qUiFromNormalised(0.5) - 1.0) < 1e-14 &&
              std::fabs(proqunits::qUiFromNormalised(1.0) - 40.0) < 1e-12,
          "");
    double worst = 0.0;
    for (int i = 0; i <= 1000; ++i) {
        const double x = i / 1000.0;
        worst = std::max(worst, std::fabs(proqunits::qUiToNormalised(proqunits::qUiFromNormalised(x)) - x));
    }
    check("knob", "round trip", worst < 1e-13, fmt("worst %.3e", worst));
    const double oct = proqunits::qUiToNormalised(2.0) - proqunits::qUiToNormalised(1.0);
    const double oct2 = proqunits::qUiToNormalised(32.0) - proqunits::qUiToNormalised(16.0);
    check("knob", "octave of Q is constant knob distance", std::fabs(oct - oct2) < 1e-12,
          fmt("%.6f per octave", oct));
    check("knob", "formatQ", proqunits::formatQ(1.0) == "1.00" && proqunits::formatQ(0.025) == "0.025" &&
                                 proqunits::formatQ(40.0) == "40.00" && proqunits::formatQ(0.7071) == "0.707",
          proqunits::formatQ(1.0) + " " + proqunits::formatQ(0.025) + " " + proqunits::formatQ(40.0));
}

// ============================================================ 5
// Minimal stand-in for the APVTS XML (<PARAMETERS><PARAM id=".." value=".."/>).
// Parsed from a literal so the test exercises "legacy XML -> migrated values".
struct MiniXmlState {
    std::map<std::string, std::string> rootAttrs;
    std::map<std::string, double> params;

    static MiniXmlState parse(const std::string& xml) {
        MiniXmlState st;
        auto attr = [](const std::string& tag, const std::string& name, std::string& out) {
            const auto p = tag.find(" " + name + "=\"");
            if (p == std::string::npos) return false;
            const auto b = p + name.size() + 3;
            out = tag.substr(b, tag.find('"', b) - b);
            return true;
        };
        const auto rootEnd = xml.find('>');
        const std::string root = xml.substr(0, rootEnd);
        std::string v;
        if (attr(root, proqunits::kStateVersionProperty, v)) st.rootAttrs[proqunits::kStateVersionProperty] = v;
        for (auto p = xml.find("<PARAM "); p != std::string::npos; p = xml.find("<PARAM ", p + 1)) {
            const std::string tag = xml.substr(p, xml.find("/>", p) - p);
            std::string id, val;
            if (attr(tag, "id", id) && attr(tag, "value", val)) st.params[id] = std::stod(val);
        }
        return st;
    }

    bool hasVersion() const { return rootAttrs.count(proqunits::kStateVersionProperty) != 0; }
    void setVersion(int ver) { rootAttrs[proqunits::kStateVersionProperty] = std::to_string(ver); }
    bool get(const std::string& id, double& out) const {
        const auto it = params.find(id);
        if (it == params.end()) return false;
        out = it->second;
        return true;
    }
    void set(const std::string& id, double value) { params[id] = value; }
};

const char* kLegacyXml =
    "<PARAMETERS>"
    "<PARAM id=\"gain\" value=\"0.0\"/>"
    "<PARAM id=\"band1Type\" value=\"0.0\"/><PARAM id=\"band1Q\" value=\"0.7071\"/>"
    "<PARAM id=\"band1Gain\" value=\"-24.0\"/><PARAM id=\"band1Freq\" value=\"20.0\"/>"
    "<PARAM id=\"band2Type\" value=\"6.0\"/><PARAM id=\"band2Q\" value=\"2.0\"/>"
    "<PARAM id=\"band3Type\" value=\"7.0\"/><PARAM id=\"band3Q\" value=\"0.7070999741554260\"/>"
    "<PARAM id=\"band4Type\" value=\"1.0\"/><PARAM id=\"band4Q\" value=\"1.5\"/>"
    "<PARAM id=\"band4Gain\" value=\"24.0\"/><PARAM id=\"band4Freq\" value=\"20000.0\"/>"
    "<PARAM id=\"band5Type\" value=\"4.0\"/><PARAM id=\"band5Q\" value=\"18.0\"/>"
    "<PARAM id=\"band6Q\" value=\"0.3\"/>"  // no Type -> Bell default
    "<PARAM id=\"band7Type\" value=\"6.0\"/><PARAM id=\"band7Q\" value=\"0.1\"/>"
    "<PARAM id=\"band8Type\" value=\"3.0\"/><PARAM id=\"band8Q\" value=\"0.70707\"/>"
    "</PARAMETERS>";

// Legacy planLowHighPassCascade (literal 0.7071 reference), for the null check.
std::vector<double> legacyCascadeQs(double slope, double q) {
    int N = static_cast<int>(std::lround(slope / 6.0));
    N = std::clamp(N, 1, 16);
    std::vector<double> qs;
    for (int i = 1; i <= N / 2; ++i) {
        const double kB = 2.0 * std::sin((2.0 * i - 1.0) * kPi / (2.0 * N));
        qs.push_back(i == N / 2 ? 1.0 / (kB * (0.7071 / q)) : 1.0 / kB);
    }
    return qs;
}

double cascadeDb(Type t, double f0, const std::vector<double>& qs, double fs, double f) {
    std::complex<double> H(1.0, 0.0);
    for (double q : qs) H *= svfcoeffs::evalSection(svfcoeffs::computeSectionRecipe(t, f0, 0.0, q, fs), fs, f);
    return 20.0 * std::log10(std::abs(H));
}

void testMigration() {
    MiniXmlState st = MiniXmlState::parse(kLegacyXml);
    const MiniXmlState before = st;
    check("migrate", "legacy XML has no eqStateVersion", !st.hasVersion(), "");
    const bool did = proqunits::migrateLegacyEqState(st, 16);
    check("migrate", "legacy state migrated + version written",
          did && st.hasVersion() && st.rootAttrs[proqunits::kStateVersionProperty] == "2", "");

    const double s = proqunits::kSqrtHalf;
    struct Exp { const char* id; double v; };
    const Exp exp[] = {
        {"band1Q", 1.0},            // Bell, old default -> snapped 1.00
        {"band2Q", 2.0 / 0.7071},   // LP: /0.7071
        {"band3Q", 1.0},            // HP, float-stored old default -> snapped
        {"band4Q", 1.5 / s},        // LowShelf: /sqrt(0.5)
        {"band5Q", 18.0 / s},       // Notch at old max -> 25.456 (inside 0.025..40)
        {"band6Q", 0.3 / s},        // missing Type -> Bell rule
        {"band7Q", 0.1 / 0.7071},   // LP at old min
        {"band8Q", 0.70707 / s},    // Tilt, 3e-5 from default -> |d|<5e-5 -> snapped? see below
    };
    bool ok = true;
    std::string detail;
    for (const auto& e : exp) {
        double got = 0.0;
        st.get(e.id, got);
        double want = e.v;
        if (std::string(e.id) == "band8Q") want = 1.0;  // |0.70707-0.7071| = 3e-5 < 5e-5 -> snap
        const bool m = got == want;
        ok &= m;
        if (!m) detail += std::string(e.id) + "=" + fmt("%.17g ", got);
    }
    check("migrate", "per-band Q rules (exact)", ok, detail.empty() ? "8 bands" : detail);

    bool untouched = true;
    for (const auto& [id, v] : before.params)
        if (id.find('Q') == std::string::npos || id.back() != 'Q')
            untouched &= st.params.at(id) == v;
    check("migrate", "gain/freq/type/output params untouched", untouched, "");
    bool inRange = true;
    for (const auto& [id, v] : st.params)
        if (id.back() == 'Q') inRange &= v >= proqunits::kQUiMin && v <= proqunits::kQUiMax;
    check("migrate", "every migrated Q inside 0.025..40", inRange, "");

    // Idempotent.
    const MiniXmlState once = st;
    const bool again = proqunits::migrateLegacyEqState(st, 16);
    check("migrate", "idempotent (second call is a no-op)", !again && st.params == once.params, "");

    // Version-2 state untouched.
    MiniXmlState v2 = MiniXmlState::parse(
        "<PARAMETERS eqStateVersion=\"2\"><PARAM id=\"band1Type\" value=\"6.0\"/>"
        "<PARAM id=\"band1Q\" value=\"0.7071\"/><PARAM id=\"band2Q\" value=\"3.5\"/></PARAMETERS>");
    const auto v2before = v2.params;
    const bool did2 = proqunits::migrateLegacyEqState(v2, 16);
    check("migrate", "version-2 state untouched", !did2 && v2.params == v2before, "");

    // LP/HP legacy null: new cascade at the migrated Q == legacy cascade at Q_old.
    double worstQ = 0.0, worstDb = 0.0;
    for (const double qOld : {0.1, 0.3, 0.5, 1.5, 2.0, 6.0, 18.0}) {
        for (const double slope : {12.0, 18.0, 24.0, 48.0, 96.0}) {
            const auto legacy = legacyCascadeQs(slope, qOld);
            const auto plan = svfcoeffs::planLowHighPassCascade(
                slope, proqunits::qInternal(proqunits::migrateLegacyQ(6, qOld)));
            for (std::size_t i = 0; i < legacy.size(); ++i)
                worstQ = std::max(worstQ, relErr(plan.sectionQ[i], legacy[i]));
            // Also through the APVTS float storage of Q_ui.
            const double qUiF = static_cast<double>(static_cast<float>(proqunits::migrateLegacyQ(6, qOld)));
            const auto planF = svfcoeffs::planLowHighPassCascade(slope, proqunits::qInternal(qUiF));
            std::vector<double> qsF(planF.sectionQ.begin(), planF.sectionQ.begin() + planF.numSections);
            for (const double f : {100.0, 1000.0, 3000.0, 10000.0})
                worstDb = std::max(worstDb, std::fabs(cascadeDb(Type::Lowpass, 2000.0, qsF, 48000.0, f) -
                                                      cascadeDb(Type::Lowpass, 2000.0, legacy, 48000.0, f)));
        }
    }
    check("migrate", "LP/HP legacy cascade null (section Qs)", worstQ < 1e-14, fmt("worst rel %.3e", worstQ));
    check("migrate", "LP/HP legacy null through float Q_ui storage", worstDb < 1e-4,
          fmt("worst %.3e dB", worstDb));

    // Non-LP/HP: unsnapped values are exact; the default snap costs <= ~1e-4 dB.
    double worstSnap = 0.0, worstExact = 0.0;
    for (const Type t : {Type::Bell, Type::LowShelf, Type::HighShelf, Type::Tilt, Type::Notch, Type::Bandpass}) {
        for (const double g : {-24.0, -6.0, 6.0, 24.0}) {
            for (const double f0 : {100.0, 1000.0, 10000.0}) {
                const auto a = matched::computeBiquad(t, 48000.0, f0, 0.7071, g);
                const auto b = matched::computeBiquad(
                    t, 48000.0, f0, proqunits::qInternal(proqunits::migrateLegacyQ(static_cast<int>(t), 0.7071)), g);
                const auto c = matched::computeBiquad(t, 48000.0, f0, 1.5, g);
                const auto d = matched::computeBiquad(
                    t, 48000.0, f0, proqunits::qInternal(proqunits::migrateLegacyQ(static_cast<int>(t), 1.5)), g);
                for (double f = 20.0; f < 20000.0; f *= 1.1) {
                    worstSnap = std::max(worstSnap, std::fabs(matched::biquadMagnitudeDb(a, 48000.0, f) -
                                                              matched::biquadMagnitudeDb(b, 48000.0, f)));
                    worstExact = std::max(worstExact, std::fabs(matched::biquadMagnitudeDb(c, 48000.0, f) -
                                                                matched::biquadMagnitudeDb(d, 48000.0, f)));
                }
            }
        }
    }
    check("migrate", "matched types, unsnapped Q (1.5): null", worstExact < 1e-9, fmt("worst %.3e dB", worstExact));
    check("migrate", "matched types, default snap 0.7071 -> 1.00", worstSnap < 2e-4,
          fmt("worst %.3e dB (spec ~1e-4)", worstSnap));
}

}  // namespace

int main() {
    testConstants();
    testFixtures();
    testKernel();
    testKnobMap();
    testMigration();
    std::printf(gAllPass ? "\nALL PASS\n" : "\nSOME CHECKS FAILED\n");
    return gAllPass ? 0 : 1;
}
