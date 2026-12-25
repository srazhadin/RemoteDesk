"""RemoteDesk entry point."""
import sys
import traceback


def main():
    from remotedesk import updater, winapi
    winapi.set_dpi_aware()
    winapi.enable_high_res_timer()
    updater.cleanup_old_exe()
    from remotedesk.app import App
    try:
        App().run()
    except Exception:
        err = traceback.format_exc()
        try:
            import tkinter.messagebox as mb
            mb.showerror("RemoteDesk — ошибка", err)
        except Exception:
            print(err, file=sys.stderr)


if __name__ == "__main__":
    main()
