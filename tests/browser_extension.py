"""Load the unpacked extension in Chromium. All documents are local fixtures."""
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright, expect


def main():
    extension = Path(__file__).resolve().parents[1] / 'extension'
    digest = sha256(str(extension).encode()).hexdigest()[:32]
    identifier = ''.join(chr(ord('a') + int(n, 16)) for n in digest)
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(folder, channel='chromium', headless=True,
                args=[f'--disable-extensions-except={extension}', f'--load-extension={extension}'])
        body = """<html><body style="background:#aaa">
          <div class="layout__content"><aside class="rb-sidebar">Меню <div class="rb-streams">Все потоки</div></aside>
          <div class="aentry-wrapper"><article class="aentry-post"><div class="aentry-post__text"><p>Текст</p></div></article>
          <div class="mdspost-comment__body">Комментарий</div></div>
          <aside class="layout__rail">Справа</aside></div>
          <div class="rb-post-news">Рекомендации</div>
          <section data-device-type="desktop"><div class="abc_layout"><aside><nav><a class="profile" href="/profile/">Профиль</a><a href="/potok/x">Лента</a></nav></aside>
          <main><section class="abc_feed"></section></main></div></section>
          </body></html>"""
        ctx.route('https://**/*', lambda route: route.fulfill(body=body, content_type='text/html;charset=utf-8'))
        tabs = [ctx.pages[0], ctx.new_page(), ctx.new_page()]
        for t, url in zip(tabs, ['journal.livejournal.com', 'www.livejournal.com', 'example.org']):
            t.goto('https://' + url + '/')
        assert tabs[2].locator('html').get_attribute('data-lj-reading') is None
        popup = ctx.new_page()
        popup.goto(f'chrome-extension://{identifier}/popup.html')
        expect(popup.locator('#enabled')).to_be_checked()
        assert popup.evaluate('document.body.offsetHeight') <= 600
        for t in tabs[:2]:
            expect(t.locator('.rb-sidebar')).to_be_hidden()
            expect(t.locator('.layout__rail')).to_be_hidden()
            expect(t.locator('body')).to_have_css('background-color', 'rgb(255, 255, 255)')
            expect(t.locator('p')).to_have_css('font-size', '19px')
            assert 'Georgia' in t.locator('p').evaluate('e=>getComputedStyle(e).fontFamily')
            t.evaluate("""document.querySelector('.abc_feed').innerHTML =
                '<article class="abc_feedItem"><div class="abc_text">Динамический пост</div></article>'""")
            expect(t.locator('.abc_text')).to_have_css('font-size', '19px')
        popup.select_option('#sidebar', 'links')
        popup.select_option('#paper', 'warm')
        popup.select_option('#font', 'sans')
        popup.locator('#size').press('End')
        popup.locator('#width').press('Home')
        popup.locator('#rail').click()
        for t in tabs[:2]:
            expect(t.locator('.rb-sidebar')).to_be_visible()
            expect(t.locator('.rb-streams')).to_be_hidden()
            expect(t.locator('.profile')).to_be_visible()
            expect(t.locator('a[href="/potok/x"]')).to_be_hidden()
            expect(t.locator('.layout__rail')).to_be_visible()
            expect(t.locator('.aentry-wrapper')).to_have_css('width', '540px')
            expect(t.locator('.abc_text')).to_have_css('font-size', '30px')
            expect(t.locator('body')).to_have_css('background-color', 'rgb(251, 247, 238)')
        tabs[1].reload()
        expect(tabs[1].locator('p')).to_have_css('font-size', '30px')
        popup.locator('#enabled').click()
        expect(tabs[0].locator('body')).to_have_css('background-color', 'rgb(170, 170, 170)')
        expect(tabs[0].locator('.rb-streams')).to_be_visible()
        popup.locator('#reset').click()
        expect(tabs[0].locator('p')).to_have_css('font-size', '19px')
        tabs[0].set_viewport_size({'width': 390, 'height': 820})
        assert tabs[0].evaluate('document.documentElement.scrollWidth') == 390
        page = tabs[0]
        page.evaluate("""() => {
          document.body.style.margin = '0';
          document.body.innerHTML = '<div data-device-type="desktop"><div class="q_container"><div class="q_layout"><aside class="q_left">Меню</aside><main><div style="width:960px;display:flex"><section class="q_feed" style="max-width:640px"><article class="q_feedItem"><div class="q_text"><p>Текст</p><p>Строка</p></div></article></section><aside class="q_rail">Фильтры</aside></div></main></div></div></div>';
        }""")
        for width in (320,390,840,1024,1520,1920):
            page.set_viewport_size({'width':width,'height':820})
            box=page.locator('.q_feed').bounding_box()
            assert box['width']==min(width,840) and box['x']*2+box['width']==width
            assert page.evaluate('document.documentElement.scrollWidth') == width
            expect(page.locator('.q_left')).to_be_hidden()
            expect(page.locator('.q_rail')).to_be_hidden()
        popup.locator('#agent').click()
        popup.locator('#copy-guide').click()
        expect(popup.locator('#status')).to_have_text('Скопировано')
        assert 'paragraphs' in popup.evaluate('agentGuide(settings)')
        for invalid in ['bad', '{"width":-10}', '{"font":"unknown"}', '{"rail":0}', '{"__proto__":{}}']:
            popup.locator('#json').fill(invalid)
            popup.locator('#preview-json').click()
            expect(popup.locator('#status')).to_have_class('error')
            expect(page.locator('.q_feed')).to_have_css('width','840px')
        popup.locator('#json').fill('{"width":960,"inset":16,"paragraphs":1.3}')
        popup.locator('#preview-json').click()
        expect(page.locator('.q_feed')).to_have_css('width','960px')
        page.set_viewport_size({'width':600,'height':800})
        expect(page.locator('.q_feed')).to_have_css('width','568px')
        popup.reload()
        popup.locator('#reject').click()
        expect(page.locator('.q_feed')).to_have_css('width','600px')
        popup.locator('#agent').click()
        popup.locator('#json').fill('{"size":24}')
        popup.locator('#preview-json').click()
        popup.locator('#accept').click()
        page.reload()
        expect(page.locator('p')).to_have_css('font-size','24px')
        ctx.close()
        print('Extension browser checks passed')


if __name__ == '__main__':
    main()
