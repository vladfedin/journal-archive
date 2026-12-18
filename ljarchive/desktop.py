"""Double-click launcher; frozen bundles include Python and all static assets."""
import os
import sys
import webbrowser

from . import IS_BETA


def main():
    diagnostic_log = os.environ.get("LJARCHIVE_DIAGNOSTIC_LOG")
    if diagnostic_log:
        import faulthandler
        sys.stderr = open(diagnostic_log, "a", encoding="utf-8", buffering=1)
        faulthandler.enable(file=sys.stderr)
        faulthandler.dump_traceback_later(60, file=sys.stderr)
    # Windows --windowed builds do not provide stdout/stderr.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    # A parent process can supply console handles even to a windowed executable.
    # Their legacy Windows encoding must not prevent startup or error reporting.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if len(sys.argv) == 3 and sys.argv[1] == '--verify-update-version':
        from . import __version__
        from .render import ENV
        if sys.argv[2] != __version__:
            raise SystemExit(1)
        ENV.get_template('app.html').render(desktop_updates=True)
        return
    if len(sys.argv) == 3 and sys.argv[1] == '--self-test-video-tools':
        import json
        import subprocess
        from pathlib import Path
        import imageio_ffmpeg
        import yt_dlp
        import yt_dlp_ejs
        root = Path(getattr(sys, '_MEIPASS', Path(__file__).parent.parent / 'build'))
        deno = root / 'video-runtime' / ('deno.exe' if os.name == 'nt' else 'deno')
        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
        flags = subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0
        def run(*command):
            return subprocess.run(command, check=True, timeout=30, stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT, text=True, encoding='utf-8', creationflags=flags).stdout.splitlines()[0]
        assert (Path(yt_dlp_ejs.__file__).parent / 'yt/solver/core.min.js').is_file()
        from yt_dlp.extractor import YoutubeIE, VKIE, VimeoIE
        Path(sys.argv[2]).write_text(json.dumps({'deno': run(str(deno), '--version'),
            'ffmpeg': run(ffmpeg, '-version'), 'extractors': [cls.IE_NAME for cls in (YoutubeIE, VKIE, VimeoIE)]}), encoding='utf-8')
        return
    if len(sys.argv) == 3 and sys.argv[1] == '--installer-stop':
        # The installer is about to replace the program at this path.
        from .launcher import stop_for_installer
        from .paths import desktop_output
        raise SystemExit(0 if stop_for_installer(desktop_output(), sys.argv[2]) else 2)
    if len(sys.argv) > 1:
        from .__main__ import main as cli
        return cli()
    from .paths import desktop_output
    try:
        launch(desktop_output())
    except Exception as exc:
        show_startup_error(str(exc))
        raise SystemExit(1) from exc


def launch(output, port=None, open_browser=True):
    from .launcher import prepare_server
    from .server import run_server
    from .update import DesktopUpdate, native_package
    if port is None:
        port = 0 if IS_BETA else 8787
    package = None if IS_BETA else native_package()
    updater = DesktopUpdate(package) if package else None
    def cold_start():
        return updater and updater.start_installed(output, port, open_browser)
    server, url = prepare_server(output, port, cold_start=cold_start)
    if server is None:
        if url and open_browser:
            webbrowser.open(url)
        return
    server.updater = updater
    if updater:
        updater.snapshot()
    run_server(server, open_browser)


def show_startup_error(message):
    """Windowed executables need a visible error, not an invisible stderr traceback."""
    if sys.platform == 'win32':
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, message, 'Архив ЖЖ', 0x10)
        return
    # A local static page also works in frozen macOS/Linux builds without Tk.
    import html
    import tempfile
    from pathlib import Path
    path = Path(tempfile.mkdtemp(prefix='journal-archive-')) / 'startup.html'
    path.write_text('<!doctype html><html lang="ru"><meta charset="utf-8">'
                    '<title>Архив ЖЖ</title><h1>Не удалось запустить приложение</h1><p>'
                    + html.escape(message) + '</p>', encoding='utf-8')
    webbrowser.open(path.as_uri())
