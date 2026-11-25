"""Build a research-only v6 DLL with a configurable residual and incremental five-cell lines."""

import argparse
from hashlib import sha256
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
BASE = "4fa622f766c8e8a77585b919b7f6b0b61cdea87e"
# The query sets these thread-local weights before entering a single-threaded
# native search. No product source, asset loader or ABI is changed.
EVALUATOR = r"""
thread_local std::array<double, 8> exf_global{};
thread_local std::vector<PatternWeight> exf_lines;

template<std::size_t Words>
class ExfEvaluation : public EvaluationV3<Words> {
    using Base = EvaluationV3<Words>;
    using Set = Bits<Words>;
    std::unique_ptr<LocalPatterns> patterns;
public:
    ExfEvaluation(Board<Words>& board, int width, int height, const Byte* walls,
                  Set combined, bool least, MidgameControl& control)
        : Base(board, width, height, walls, combined, least, control.token) {
        if (!exf_lines.empty() && width * height <= 256) {
            std::vector<Byte> stones(width * height);
            for (int i = 0; i < width * height; ++i) {
                stones[i] = board.discs[0].has(i) ? 1 : 2 * board.discs[1].has(i);
            }
            patterns = std::make_unique<LocalPatterns>(width, height, walls, stones.data(),
                exf_lines.data(), static_cast<int>(exf_lines.size()), control);
        }
    }
    void changed(int side, int square, const Set& flips, bool undo) noexcept {
        if (patterns) patterns->changed(side, square, flips, undo);
    }
    int score(int side, const Set& moves, const Set& replies, const std::atomic_bool* token) noexcept {
        const int base = Base::score(side, moves, replies, token);
        const auto& board = this->board;
        const double phase = 1.0 - double((board.empty & this->active()).count()) / std::max(1, this->capacity);
        const int mine = moves.count(), theirs = replies.count();
        const auto anchors = this->anchors();
        const int a = (board.discs[side] & anchors).count(), b = (board.discs[side ^ 1] & anchors).count();
        const int discs = board.counts[side] - board.counts[side ^ 1];
        const double mob = double(mine - theirs) / (4 + mine + theirs);
        // Isolate late forced turns from mobility; the global parity feature
        // that inverted forced passes in the previous experiment is absent.
        const double f[] = {mob, phase * mob, double(a-b)/(2+a+b),
            phase * phase * discs / (8 + std::abs(discs)),
            double((moves & anchors).count() - (replies & anchors).count()) / (1 + anchors.count()),
            double(mine == 1) - double(theirs == 1),
            phase * (double(mine == 0) - double(theirs == 0)),
            double(base) / 1024.0 * phase};
        double delta = 0;
        for (int i=0; i<8; ++i) delta += exf_global[i] * f[i];
        if (patterns) {
            const auto sums = patterns->totals();
            const auto counts = patterns->denominators();
            delta += (side == 0 ? 1 : -1) * double(sums[1]) / (16 * std::max(1, counts[1]));
        }
        return std::clamp(int(std::nearbyint(base + std::clamp(delta, -384., 384.))), -8191, 8191);
    }
};
"""
SETTER = r"""
REX_EXPORT int rex_exf_set_head(const double* weights, const PatternWeight* lines, int count) noexcept {
    if (!weights || count < 0 || count > 128 || (count && !lines)) return 0;
    for (int i=0; i<8; ++i) if (!std::isfinite(weights[i]) || std::abs(weights[i]) > 8192) return 0;
    for (int i=0; i<count; ++i) {
        if (lines[i].key >> 18 != 7 || (lines[i].key & ((1<<18)-1)) >= 1024 ||
            std::abs(static_cast<long long>(lines[i].weight)) > 131072) return 0;
    }
    try {
        if (count) exf_lines.assign(lines, lines + count);
        else exf_lines.clear();
        std::copy_n(weights, 8, exf_global.begin());
        return 1;
    } catch (...) { return 0; }
}
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    parser.add_argument(
        "--cost-control",
        action="store_true",
        help="Build the paired full-cost lambda=0/1 control",
    )
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("Use a new output path.")
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        names = (
            "ex_core.cpp",
            "evaluation_v3.inl",
            "midgame.inl",
            "pattern_search.inl",
        )
        sources = {
            n: subprocess.check_output(
                ["git", "-C", ROOT, "show", f"{BASE}:native/ex_core/{n}"], text=True
            )
            for n in names
        }
        prefix, old_pattern = sources["pattern_search.inl"].split(
            "template <std::size_t Words>\nclass PatternEvaluation", 1
        )
        # Reuse the actual delta evaluator (including make/unmake), without
        # duplicating it or introducing a product-time conditional entry point.
        structs = prefix.split("namespace {\n", 1)[1]
        sources["pattern_search.inl"] = (
            "namespace {\ntemplate <std::size_t Words>\nclass PatternEvaluation"
            + old_pattern
        )
        mid = sources["midgame.inl"]
        marker = "template <std::size_t Words, class Evaluator = EvaluationV3<Words>>"
        evaluator = EVALUATOR
        setter = SETTER
        if args.cost_control:
            # Both arms execute the same tables, features and reductions. The
            # external TLS factor is read at the final floating-point multiply.
            evaluator = (
                "thread_local double exf_output_mix = 1.;\n"
                + evaluator.replace(
                    "base + std::clamp(delta",
                    "base + exf_output_mix * std::clamp(delta",
                )
            )
            setter += """
REX_EXPORT void rex_exf_output_mix(int active) noexcept {
    exf_output_mix = active ? 1. : 0.;
}
"""
        mid = mid.replace(marker, structs + evaluator + "\n" + marker)
        old = "EvaluationV3<Words> evaluation(board, width, height, walls, combined, least, control.token);"
        if old not in mid:
            raise ValueError("Unknown frozen evaluation call site.")
        mid = mid.replace(
            old,
            "ExfEvaluation<Words> evaluation(board, width, height, walls, combined, least, control);",
        )
        mid = mid.replace(
            "MidgameSearch<Words> search(board, evaluation, control, least, policies);",
            "MidgameSearch<Words, ExfEvaluation<Words>> search(board, evaluation, control, least, policies);",
        )
        mid = mid.replace("[&](MidgameSearch<Words>& engine,", "[&](auto& engine,")
        sources["midgame.inl"] = mid
        sources["ex_core.cpp"] += setter
        for name, source in sources.items():
            (directory / name).write_text(source)
        subprocess.run(
            [
                "g++",
                "-std=c++20",
                "-O3",
                "-ffp-contract=off",
                "-shared",
                "-fPIC",
                "-fvisibility=hidden",
                str(directory / "ex_core.cpp"),
                "-o",
                str(output),
            ],
            check=True,
        )
    print(sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    main()
