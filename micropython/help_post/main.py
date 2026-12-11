# main.py - 社区无障碍求助按钮上电自启入口

import gc
import time

try:
    import boot
    if getattr(boot, "SAFE_MODE", False):
        raise SystemExit("SAFE_MODE")
except SystemExit:
    print("[HELP-POST] Safe mode active, staying in REPL.")
except Exception:
    pass


def _start():
    print("[HELP-POST] Starting Community Barrier-Free Help Post in 1.5s (Ctrl-C to abort)...")
    time.sleep(1.5)
    from hp_app import HelpPostApp

    app = HelpPostApp()
    try:
        app.boot()
        app.run_forever()
    except KeyboardInterrupt:
        print("[HELP-POST] Stopped by user KeyboardInterrupt.")
    except Exception as exc:
        print("[HELP-POST] Fatal error:", exc)
        try:
            import sys
            sys.print_exception(exc)
        except Exception:
            pass
    finally:
        try:
            app.deinit()
        except Exception:
            pass
        gc.collect()


if __name__ == "__main__":
    _start()
