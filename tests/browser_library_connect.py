"""Desktop and mobile library onboarding with temporary offline journal data."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from playwright.sync_api import sync_playwright, expect
from ljarchive.demo import create_demo
from ljarchive.launcher import prepare_server
from test_desktop_launcher import running


def check(browser, root, width, action):
    source = root / 'папка с длинным именем' / 'LJArchives'
    output = root / 'beta' / 'archives'
    create_demo(source / 'example_journal')
    with patch('ljarchive.paths.desktop_output', return_value=output), \
            patch('ljarchive.library.candidates', return_value=[source]):
        server, url = prepare_server(output, 0)
        with running(server):
            page = browser.new_page(viewport={'width': width, 'height': 780}, has_touch=width < 700)
            errors = []
            page.on('pageerror', lambda exc: errors.append(str(exc)))
            page.goto(url)
            dialog = page.locator('#connect-dialog')
            expect(dialog).to_be_visible()
            expect(page.locator('#connect-source')).to_have_value(str(source))
            assert dialog.evaluate('(d) => d.scrollWidth <= d.clientWidth')
            if os.environ.get('LJ_TEST_SCREENSHOTS'):
                page.screenshot(path=str(root.parent / f'connect-{width}.png'))
            if action == 'skip':
                page.get_by_role('button', name='Начать с чистого листа').click()
                expect(dialog).to_be_hidden()
                page.reload()
                expect(page.locator('#output-path')).to_have_text(str(output))
                expect(dialog).to_be_hidden()
                page.locator('#connect-storage').click()
                page.locator('#connect-source').fill(str(source))
            if action == 'copy':
                page.locator('#connect-copy').click()
                expect(page.locator('#copy-target')).to_be_visible()
                assert dialog.evaluate('(d) => d.scrollWidth <= d.clientWidth')
            page.locator('#connect-submit').click()
            destination = str(output) + '-copy' if action == 'copy' else str(source)
            expect(page.locator('#output-path')).to_have_text(destination, timeout=15000)
            expect(page.locator('#library-count')).to_have_text('1 журнал')
            expect(dialog).to_be_hidden()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors, errors
            page.close()


if __name__ == '__main__':
    with sync_playwright() as pw, TemporaryDirectory() as folder:
        browser = pw.chromium.launch()
        for size, action in [(1280, 'attach'), (390, 'skip'), (320, 'copy')]:
            check(browser, Path(folder) / action, size, action)
        browser.close()
        if os.environ.get('LJ_TEST_SCREENSHOTS'):
            import shutil
            for file in Path(folder).glob('*.png'):
                shutil.copy(file, os.environ['LJ_TEST_SCREENSHOTS'])
        print('PASS: attach, empty start, manual connect, verified copy on desktop and mobile')
