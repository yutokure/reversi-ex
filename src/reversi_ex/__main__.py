import argparse
from multiprocessing import freeze_support
from pathlib import Path


def main() -> int:
    from reversi_ex.ai.worker import PROBE_KINDS

    parser = argparse.ArgumentParser(description="Reversi EX")
    parser.add_argument("--probe", choices=PROBE_KINDS, help="Open a runtime probe instead of the game")
    parser.add_argument("--probe-report", type=Path, help="Write the current probe state as JSON")
    parser.add_argument("--verify-ex", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()

    if args.verify_ex is not None:
        from reversi_ex.ai.verification import write_ex_verification

        write_ex_verification(args.verify_ex)
        return 0

    if args.probe is not None or args.probe_report is not None:
        from reversi_ex.presentation.startup import run_startup

        return run_startup(args.probe or "spawn", args.probe_report)

    from reversi_ex.presentation.game import run_game

    return run_game()


if __name__ == "__main__":
    freeze_support()
    raise SystemExit(main())
