import os
import sys
from pathlib import Path

from . import IS_BETA


def app_data():
    if sys.platform == "win32":
        root = Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData" / "Local")))
    elif sys.platform == "darwin":
        root = Path.home() / "Library" / "Application Support"
    else:
        root = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local" / "share")))
    return root / ("LiveJournalArchiveBeta" if IS_BETA else "LiveJournalArchive")


def desktop_output():
    return app_data() / "archives"


def browser_profiles():
    return app_data() / "browser-profiles"
