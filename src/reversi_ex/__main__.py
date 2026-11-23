from multiprocessing import freeze_support


if __name__ == "__main__":
    freeze_support()

    from reversi_ex.presentation.startup import main

    raise SystemExit(main())
