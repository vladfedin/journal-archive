"""Install and exercise the real Windows package on a disposable CI runner."""
import hashlib
import json
import os
import subprocess
import sys
import time
import winreg
from pathlib import Path

import psutil
import requests

from ljarchive import IS_BETA, __version__
from ljarchive.paths import desktop_output

root = Path(__file__).resolve().parents[1]
setup = root / 'release' / f'JournalArchive-{__version__}-windows-x64-setup.exe'
app = Path(os.environ['LOCALAPPDATA']) / 'Programs' / 'JournalArchiveBeta'
exe = app / 'LiveJournalArchive.exe'
shortcut = (Path(os.environ['APPDATA']) / 'Microsoft/Windows/Start Menu/Programs'
            / 'Архив ЖЖ Бета/Архив ЖЖ Бета.lnk')
key = r'Software\Microsoft\Windows\CurrentVersion\Uninstall\JournalArchive.Beta_is1'
marker = desktop_output() / 'test-archive' / 'data' / 'archive.json'
if not (IS_BETA and os.getenv('GITHUB_ACTIONS') == 'true') or any(
        p.exists() for p in (app, shortcut, desktop_output())):
    raise RuntimeError('Installer smoke requires a clean Windows CI account')

def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def silent(program):
    subprocess.run([str(program), '/VERYSILENT', '/SUPPRESSMSGBOXES', '/NORESTART',
                    '/SP-', '/LOG=' + str(root / (program.stem + '.log'))], check=True, timeout=180)

def check_start_menu(previous):
    registry = desktop_output().parent / 'desktop-instance.json'
    os.startfile(str(shortcut))
    deadline = time.monotonic() + 90
    with requests.Session() as session:
        session.trust_env = False
        while time.monotonic() < deadline:
            if registry.exists():
                instance = json.loads(registry.read_text(encoding='utf-8'))
                base = f"http://127.0.0.1:{instance['port']}"
                try:
                    page = session.get(base + '/', timeout=4)
                    page.raise_for_status()
                    break
                except (requests.ConnectionError, requests.Timeout):
                    pass
            time.sleep(.25)
        else:
            raise TimeoutError('No local server after Start menu launch')
        info = session.get(base + '/api/app', timeout=5).json()
        assert info['instance_id'] == instance['instance_id']
        try:
            assert info['version'] == __version__
            assert Path(info['output']) == desktop_output().resolve()
            assert 'Бета обновляется вручную' in session.get(base + '/help', timeout=5).text
            offer = session.get(base + '/api/storage/discover', timeout=10).json()
            assert offer['count'] == 1 and Path(offer['path']) == previous.resolve(), offer
            response = session.post(base + '/api/storage/connect', headers={'Origin': base}, timeout=15,
                                    json={'action': 'attach', 'path': offer['path']})
            response.raise_for_status()
            library = session.get(base + '/api/archives', timeout=10).json()
            assert Path(library['output']) == previous.resolve() and len(library['archives']) == 1
        finally:
            session.post(base + '/api/quit', headers={'Origin': base}, timeout=5,
                         json={'expected_instance': info['instance_id']}).raise_for_status()
    processes = [proc for proc in psutil.process_iter(['exe']) if proc.info['exe']
                 and Path(proc.info['exe']) == exe]
    _, active = psutil.wait_procs(processes, timeout=30)
    assert not active, 'Installed application did not exit'


def check_upgrade_while_running():
    """Installing over the running app stops it as its quit button does, then replaces the program."""
    registry = desktop_output().parent / 'desktop-instance.json'
    # The starting app replaces this file once; an open read handle would make that replace fail,
    # so the file is read only after its time has changed.
    before = registry.stat().st_mtime_ns if registry.exists() else None
    os.startfile(str(shortcut))
    deadline = time.monotonic() + 90
    with requests.Session() as session:
        session.trust_env = False
        while time.monotonic() < deadline:
            try:
                if registry.stat().st_mtime_ns != before:
                    instance = json.loads(registry.read_text(encoding='utf-8'))
                    session.get(f"http://127.0.0.1:{instance['port']}/", timeout=4).raise_for_status()
                    break
            except (OSError, ValueError, KeyError, requests.RequestException):
                pass
            time.sleep(.25)
        else:
            raise TimeoutError('No local server before the upgrade')
    # Without the installer's stop step the locked program file aborts a silent install (exit code).
    silent(setup)
    left = [proc for proc in psutil.process_iter(['exe']) if proc.info['exe'] and Path(proc.info['exe']) == exe]
    assert not left, 'The installer left the previous instance running'


silent(setup)
try:
    assert shortcut.is_file()
    assert digest(exe) == digest(root / 'dist' / exe.name)
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key, 0,
                        winreg.KEY_READ | winreg.KEY_WOW64_32KEY) as reg:
        assert winreg.QueryValueEx(reg, 'DisplayVersion')[0] == __version__
    for source in (root / 'extension').iterdir():
        if source.is_file():
            assert digest(app / 'LJ-Reader-Chrome' / source.name) == digest(source)
    portable = setup.parent / 'LJArchives'
    assert not portable.exists()
    subprocess.run([str(exe), 'demo', '--output', str(portable / 'example_journal')], check=True, timeout=90)
    check_start_menu(portable)
    check_upgrade_while_running()
    subprocess.run([str(exe), 'demo', '--output', str(marker.parents[1])], check=True, timeout=90)
    assert marker.is_file() and (marker.parents[1] / 'archive.sqlite3').is_file()
    before = {path: digest(path) for path in marker.parents[1].rglob('*') if path.is_file()}
    subprocess.run([sys.executable, str(root / 'packaging/smoke.py'), str(exe)], check=True, timeout=480)
finally:
    silent(app / 'unins000.exe')
assert not exe.exists() and not shortcut.exists()
assert all(digest(path) == checksum for path, checksum in before.items())
print('Install, Start menu, Chrome files, launch, uninstall and archive retention passed.')
