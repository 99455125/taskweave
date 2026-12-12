"""Frozen Windows desktop entry point."""

if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()

    from taskweave.desktop.bundle import windows_main
    raise SystemExit(windows_main())
