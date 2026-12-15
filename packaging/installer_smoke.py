"""Install and exercise the real Windows package on a disposable CI runner."""
import hashlib
import os
import subprocess
import sys
import winreg
from pathlib import Path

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
    subprocess.run([str(exe), 'demo', '--output', str(marker.parents[1])], check=True, timeout=90)
    before = digest(marker)
    subprocess.run([sys.executable, str(root / 'packaging/smoke.py'), str(exe)], check=True, timeout=480)
finally:
    silent(app / 'unins000.exe')
assert not exe.exists() and not shortcut.exists()
assert digest(marker) == before
print('Install, Start menu, Chrome files, launch, uninstall and archive retention passed.')
