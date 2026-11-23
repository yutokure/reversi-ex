"""Regenerate RX11 fixtures using exact source fragments from the pinned Git object."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory


PINNED = "0c1b84ef12829b68b6d178deb35e2630e7ab5a18"
GUI = "3b1c6ad380209162c2ad07aefe5c1fc6fd8072cb"
WRITER = "src/gui/game_editor_scene.hpp"
GUI_CONSTANTS = "src/gui/function/const/gui_common.hpp"
BOARD = "src/engine/board.hpp"
ENGINE_CONSTANTS = "src/engine/common.hpp"
TRANSCRIPT = "src/gui/function/input.hpp"
FIXTURES = ("forced-pass.json", "edited-start.json")
PUBLIC_GUI_FIXTURE = "gui-v7.8.4-game-files.json"
PUBLIC_GUI_SHA256 = "ad14141bccd7eeb4b5cbb2ee2fd3f99f75d9a0355fbef22a2650b5a790ad19b8"


def section(text, start, stop):
    index = text.index(start)
    return text[index:text.index(stop, index + len(start))].rstrip() + "\n"


def fragments(read):
    common = read(GUI_CONSTANTS)
    return {
        "writer": section(read(WRITER), "    inline void save_game_to_file(", "\n    // Update existing game"),
        "keys": section(common, "// game saving constants", "\n// book modification"),
        "history": section(common, "struct History_elem {", "\nstruct Colors {"),
        "ignore_value": re.search(r"^constexpr int GRAPH_IGNORE_VALUE = .+;$", common, re.M).group() + "\n",
        "board": read(BOARD),
        "board_constants": "\n".join(re.findall(
            r"^constexpr int (?:HW|HW_M1|HW2|HW2_M1|BLACK|WHITE|INF) = .+;$", read(ENGINE_CONSTANTS), re.M,
        )) + "\n",
        "transcript": section(read(TRANSCRIPT), "std::vector<History_elem> import_transcript_processing(",
                              "\nstd::pair<Board, int> import_board_processing"),
    }


def digest(blob):
    return sha256(blob if isinstance(blob, bytes) else blob.encode("utf-8")).hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reference", type=Path, help="Read-only Egaroucid checkout at the pinned SHA")
    parser.add_argument("--gui-source", type=Path, help=f"Source snapshot of public GUI commit {GUI} for comparison")
    parser.add_argument("--output", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--check", action="store_true", help="Compare fixture bytes without replacing them")
    args = parser.parse_args()
    root = args.reference.resolve()
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    if head != PINNED:
        raise SystemExit(f"Expected pinned source {PINNED}, found {head}")
    dirty = subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(root), "status", "--porcelain", "--untracked-files=all", "--", "src"],
    )
    if dirty:
        raise SystemExit("The reference source tree has worktree changes.")

    def read_pinned(path):
        return subprocess.check_output(["git", "-C", str(root), "show", f"{PINNED}:{path}"]).decode("utf-8")

    material = fragments(read_pinned)
    for label, text in material.items():
        print(f"{label} sha256 {digest(text)}", flush=True)
    if args.gui_source:
        gui = fragments(lambda path: (args.gui_source / path).read_text(encoding="utf-8"))
        for label in material:
            print(f"GUI {label}: {'identical' if gui[label] == material[label] else 'different'}", flush=True)
        if gui != material:
            raise SystemExit("The public GUI writer/replay source comparison did not match.")

    with TemporaryDirectory(prefix="rx11-egaroucid-") as directory:
        build = Path(directory)
        header = build / "fixture_upstream.hpp"
        header.write_text(
            material["keys"] + material["ignore_value"] + material["history"]
            + "namespace game_save_helper {\n" + material["writer"] + "}\n",
            encoding="utf-8",
        )
        driver = build / "write_game.exe"
        cpp = Path(__file__).with_name("write_game.cpp").resolve()
        subprocess.run(
            ["g++", "-std=c++20", "-O2", "-DHAS_NO_AVX2", "-pthread", "-I", str(root / "src"),
             "-I", str(build), str(cpp), "-o", str(driver)],
            check=True,
        )
        subprocess.run([str(driver)], cwd=build, check=True)
        public_fixture = Path(__file__).with_name(PUBLIC_GUI_FIXTURE)
        public_bytes = public_fixture.read_bytes()
        if digest(public_bytes) != PUBLIC_GUI_SHA256:
            raise SystemExit("The bytes of the official GUI fixture have changed.")
        actual = json.loads(public_bytes.decode("utf-8-sig"))
        mirror = json.loads((build / "gui-probe-mirror.json").read_text(encoding="utf-8"))
        if actual != mirror:
            raise SystemExit("Public GUI and fixed-source writer produced different JSON values for the probe.")
        print(f"{PUBLIC_GUI_FIXTURE} sha256 {PUBLIC_GUI_SHA256} and matches fixed-source JSON values", flush=True)
        for name in FIXTURES:
            data = (build / name).read_bytes()
            dest = args.output / name
            if args.check:
                if data != dest.read_bytes():
                    raise SystemExit(f"Fixture differs: {dest}")
            else:
                args.output.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            print(f"{name} sha256 {digest(data)}", flush=True)


if __name__ == "__main__":
    main()
