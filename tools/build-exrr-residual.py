"""Build a research-only frozen v6 library with the seven-feature residual at the leaf."""

import argparse
from hashlib import sha256
import json
from math import isfinite
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
ENGINE = "a574304de64a9eaeb782c378c0ba7f6ad6aee361"
ASSET = ROOT / "assets/experiments/exrr-residual-screen.json"
RETURN = "        return value < -point_limit ? -point_limit : value > point_limit ? point_limit : value;"
LEAF = """
        static constexpr double weights[2][7] = {MOST, LEAST};
        const auto& w = weights[least ? 1 : 0];
        const int empty_count = capacity - occupied;
        const double progress = 1.0 - double(empty_count) / std::max(1, capacity);
        const int a = (own & anchor_cells).count();
        const int b = (other & anchor_cells).count();
        const double f[] = {
            double(mobility) / total_mobility,
            double(a - b) / (2 + a + b),
            progress * (empty_count % 2 ? 1 : -1),
            other_mobility == 0 ? 1.0 : 0.0,
            1.0 / (1 + other_mobility) - 1.0 / (1 + own_mobility),
            progress * progress * discs / (8 + std::abs(discs)),
            double((own_moves & anchor_cells).count() - (other_moves & anchor_cells).count())
                / (1 + anchor_cells.count())
        };
        double correction = 0;
        for (int i = 0; i < 7; ++i) correction += w[i] * f[i];
        const double base = std::clamp(value, -point_limit, point_limit);
        return std::clamp(static_cast<int>(std::nearbyint(base + correction)), -point_limit, point_limit);
"""


def coefficients(asset, rule):
    head = asset["rules"][rule]
    name, mix = head["cheap_shortlist"].split("@")
    if name != "cheap" or not 0 <= float(mix) <= 1:
        raise ValueError("Expected a frozen cheap shortlist.")
    weights = [float(mix) * head["corrections"]["cheap"][str(i)] for i in range(7)]
    if not all(map(isfinite, weights)):
        raise ValueError("Invalid residual parameters.")
    return "{" + ", ".join(repr(v) for v in weights) + "}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", action="store_true", help="Compile the unmodified frozen engine.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists():
        parser.error("Use a new output filename to preserve existing builds.")
    asset = json.loads(ASSET.read_bytes())
    with TemporaryDirectory() as temporary:
        directory = Path(temporary)
        for name in ("ex_core.cpp", "evaluation_v3.inl", "midgame.inl", "pattern_search.inl"):
            data = subprocess.check_output(["git", "-C", ROOT, "show", f"{ENGINE}:native/ex_core/{name}"])
            if not args.baseline and name == "evaluation_v3.inl":
                source = data.decode()
                if source.count(RETURN) != 1:
                    raise ValueError("The frozen leaf did not match.")
                replacement = LEAF.replace("MOST", coefficients(asset, "most")).replace("LEAST", coefficients(asset, "least"))
                data = source.replace(RETURN, replacement).encode()
            if name == "ex_core.cpp":
                data = b"#include <cmath>\n" + data
            (directory / name).write_bytes(data)
        subprocess.run(["g++", "-std=c++20", "-O3", "-ffp-contract=off", "-shared", "-fPIC",
                        "-fvisibility=hidden", directory / "ex_core.cpp", "-o", output], check=True)
    print(json.dumps({"engine": ENGINE, "baseline": args.baseline,
                      "asset": None if args.baseline else sha256(ASSET.read_bytes()).hexdigest(),
                      "library": sha256(output.read_bytes()).hexdigest()}))


if __name__ == "__main__":
    main()
