"""Load the unpacked extension in Chromium. All documents are local fixtures."""
from hashlib import sha256
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from playwright.sync_api import sync_playwright, expect


def main():
    extension = Path(__file__).resolve().parents[1] / 'extension'
    digest = sha256(str(extension).encode()).hexdigest()[:32]
    identifier = ''.join(chr(ord('a') + int(n, 16)) for n in digest)
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(folder, channel='chromium', headless=True,
                args=[f'--disable-extensions-except={extension}', f'--load-extension={extension}'])
        body = """<html><head><style>
          :root { --color-Pastel-Blue: #4b7dff; --color-Deep-Blue: #3c64cd; --color-Pastel-Blue-10: rgba(75,125,255,.1);
            --style-Gradient-Button: linear-gradient(93deg, #0091ff 0%, #315efb 50%, #0091ff 100%);
            --rc-button-secondaryBlue-bg: var(--color-Pastel-Blue-10); --rc-button-secondaryBlue-color: var(--color-Deep-Blue) }
          .rblogs-button { --color: #fff; --bg: var(--style-Gradient-Button); background: var(--bg); color: var(--color) }
          .rblogs-button--secondary-blue { --color: var(--color-Deep-Blue); --bg: var(--color-Pastel-Blue-10) }
          .rblogs-button--accent { --bg: linear-gradient(93deg, #0091ff 0%, #315efb 50%, #0091ff 100%) }
          .rb-header__search-submit { background: linear-gradient(93deg, #0091ff 0, #315efb 50%, #0091ff 100%) }
          .j-button--secondaryBlue { color: var(--rc-button-secondaryBlue-color); background: var(--rc-button-secondaryBlue-bg) }
          .aentry-post__text a { color: var(--color-Pastel-Blue) }
          </style></head><body style="background:#aaa">
          <header class="rb-header"><form class="rb-header__search"><input type="search">
            <button class="rb-header__search-submit" type="submit">Поиск</button></form>
            <div class="rb-header__actions"><a class="rb-header__user" href="/profile/">reader</a></div></header>
          <div class="layout__content"><aside class="rb-sidebar">
            <a class="rblogs-button rblogs-button--accent rb-sidebar__new-post" href="https://www.livejournal.com/post/"> Новый пост </a>
            Меню <div class="rb-streams">Все потоки</div></aside>
          <div class="aentry-wrapper"><article class="aentry-post"><div class="aentry-post__text"><p>Текст <a href="/x">ссылка</a></p></div>
            <button class="rblogs-button rblogs-button--secondary-blue like">Нравится</button>
            <a class="j-button j-button--secondaryBlue subscribe" href="/s">Подписаться</a></article>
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
            # The left menu keeps "New post" and the main sections; only the streams are hidden.
            expect(t.locator('.rb-sidebar')).to_be_visible()
            expect(t.locator('.rb-streams')).to_be_hidden()
            expect(t.locator('.rb-sidebar__new-post')).to_be_visible()
            expect(t.locator('.rb-sidebar__new-post')).to_have_css('background-color', 'rgb(36, 37, 39)')
            expect(t.locator('.ljr-new-post')).to_be_hidden()
            expect(t.locator('.layout__rail')).to_be_hidden()
            expect(t.locator('body')).to_have_css('background-color', 'rgb(255, 255, 255)')
            expect(t.locator('p')).to_have_css('font-size', '19px')
            assert 'Georgia' in t.locator('p').evaluate('e=>getComputedStyle(e).fontFamily')
            t.evaluate("""document.querySelector('.abc_feed').innerHTML =
                '<article class="abc_feedItem"><div class="abc_text">Динамический пост</div></article>'""")
            expect(t.locator('.abc_text')).to_have_css('font-size', '19px')
        popup.select_option('#sidebar', 'hidden')
        for t in tabs[:2]:
            expect(t.locator('.rb-sidebar')).to_be_hidden()
            new_post = t.locator('.rb-header__actions .ljr-new-post')
            expect(new_post).to_be_visible()
            expect(new_post).to_have_attribute('href', 'https://www.livejournal.com/post/')
            expect(new_post).to_have_text('Новый пост')
            expect(new_post).to_have_css('background-color', 'rgb(36, 37, 39)')
            for selector in ('.rb-header__search-submit', '.rb-sidebar__new-post'):
                expect(t.locator(selector)).to_have_css('background-image', 'none')
                expect(t.locator(selector)).to_have_css('background-color', 'rgb(36, 37, 39)')
            for selector in ('.like', '.subscribe'):
                expect(t.locator(selector)).to_have_css('color', 'rgb(36, 37, 39)')
                expect(t.locator(selector)).to_have_css('background-color', 'rgba(36, 37, 39, 0.06)')
            expect(t.locator('.aentry-post__text a')).to_have_css('color', 'rgb(75, 125, 255)')
        popup.select_option('#buttons', 'native')
        for t in tabs[:2]:
            assert 'linear-gradient' in t.locator('.rb-header__search-submit').evaluate('e=>getComputedStyle(e).backgroundImage')
            expect(t.locator('.like')).to_have_css('color', 'rgb(60, 100, 205)')
            expect(t.locator('.ljr-new-post')).to_be_visible()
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
            expect(t.locator('.ljr-new-post')).to_be_hidden()
            expect(t.locator('.rb-sidebar__new-post')).to_be_visible()
            expect(t.locator('.layout__rail')).to_be_visible()
            expect(t.locator('.aentry-wrapper')).to_have_css('width', '540px')
            expect(t.locator('.abc_text')).to_have_css('font-size', '30px')
            expect(t.locator('body')).to_have_css('background-color', 'rgb(251, 247, 238)')
        tabs[1].reload()
        expect(tabs[1].locator('p')).to_have_css('font-size', '30px')
        popup.locator('#enabled').click()
        expect(tabs[0].locator('body')).to_have_css('background-color', 'rgb(170, 170, 170)')
        expect(tabs[0].locator('.rb-streams')).to_be_visible()
        expect(tabs[0].locator('.ljr-new-post')).to_be_hidden()
        popup.locator('#reset').click()
        expect(tabs[0].locator('p')).to_have_css('font-size', '19px')
        expect(popup.locator('#sidebar')).to_have_value('links')
        popup.select_option('#sidebar', 'hidden')
        expect(tabs[0].locator('.rb-header__search-submit')).to_have_css('background-color', 'rgb(36, 37, 39)')
        tabs[0].set_viewport_size({'width': 390, 'height': 820})
        assert tabs[0].evaluate('document.documentElement.scrollWidth') == 390
        expect(tabs[0].locator('.ljr-new-post')).to_be_visible()
        expect(tabs[0].locator('.ljr-new-post span')).to_be_hidden()
        expect(tabs[0].locator('.ljr-new-post')).to_have_attribute('aria-label', 'Новый пост')
        page = tabs[0]
        page.evaluate("""() => {
          document.body.style.margin = '0';
          document.body.innerHTML = `
            <div data-device-type="desktop">
              <div class="q_container"><div class="q_layout">
                <aside class="q_left">Меню</aside>
                <main>
                  <div style="width:960px;display:grid;grid-template-columns:640px 300px">
                    <section class="q_feed active" style="max-width:640px">
                      <article class="q_feedItem">
                        <div class="q_text"><p>Текст</p><p>Строка</p></div>
                      </article>
                    </section>
                    <div class="q_filters active">Фильтры</div>
                  </div>
                </main>
              </div></div>
            </div>`;
        }""")
        friends = tabs[1]
        friends.evaluate("""() => {
          document.body.className = 's-rblogs';
          document.body.style.cssText = 'margin:0;min-width:360px';
          document.body.innerHTML = `
            <div class="layout__content">
              <aside class="rb-sidebar">Меню</aside>
              <main class="layout__body" style="padding:0 20px">
                <div class="rb-feed rb-feed--feed" style="max-width:640px">
                  <div class="rb-feed__layout" style="display:grid;grid-template-columns:minmax(0,640px) 300px;gap:30px">
                    <div class="rb-feed__main">
                      <nav class="rb-feed__tabs"><a href="#saved">Избранное</a></nav>
                      <div class="rb-feed__list"></div>
                    </div>
                    <aside class="rb-feed__aside">
                      <div class="rb-feed__aside-content">Все друзья</div>
                      <div class="rb-feed__rail">Справа</div>
                    </aside>
                  </div>
                </div>
              </main>
            </div>`;
          const article = '<article class="entryunit"><div class="entryunit__text"><p>' +
            'Длинная запись. '.repeat(60) + '</p></div></article>';
          document.querySelector('.rb-feed__list').innerHTML = article.repeat(100);
        }""")
        for width in (320, 390, 760, 840, 1024, 1520, 1920):
            if width == 1520:
                friends.locator('.rb-feed__layout').evaluate("""e => {
                  e.style.gridTemplateColumns = 'minmax(0,640px) 30px 300px minmax(30px,1fr) 300px';
                }""")
            for tab, selector in [(page, '.q_feed'), (friends, '.rb-feed__main')]:
                tab.set_viewport_size({'width': width, 'height': 820})
                box = tab.locator(selector).bounding_box()
                assert box['width'] == min(width, 840) and box['x'] * 2 + box['width'] == width
                assert tab.evaluate('document.documentElement.scrollWidth') == width
            expect(page.locator('.q_left')).to_be_hidden()
            expect(page.locator('.q_filters')).to_be_hidden()
            expect(friends.locator('.rb-sidebar')).to_be_hidden()
            expect(friends.locator('.rb-feed__aside-content')).to_be_hidden()
            expect(friends.locator('.rb-feed__rail')).to_be_hidden()
            expect(friends.locator('.rb-feed__tabs a')).to_be_visible()
            expect(friends.locator('.entryunit').last).to_have_css('width', f'{min(width, 840)}px')
        popup.locator('#rail').click()
        expect(friends.locator('.rb-feed__aside-content')).to_be_visible()
        popup.locator('#rail').click()
        expect(friends.locator('.rb-feed__aside-content')).to_be_hidden()
        popup.locator('#agent').click()
        popup.locator('#copy-guide').click()
        expect(popup.locator('#status')).to_have_text('Скопировано')
        assert popup.evaluate('document.body.offsetHeight') <= 600
        # A browser action popup is destroyed when the reader switches to the agent.
        popup.reload()
        expect(popup.locator('#json')).to_be_focused()
        popup.keyboard.press('Control+v')
        assert popup.locator('#json').input_value() == popup.evaluate('agentRequest(guide, settings)')
        assert popup.evaluate('guide').startswith('# Настройка «ЖЖ · Чтение» агентом')
        for invalid in ['bad', '{"width":-10}', '{"font":"unknown"}', '{"rail":0}', '{"__proto__":{}}',
                        '{"css":"p{background:url(https://example.org/x)}"}', '{"css":"@import \'x.css\';"}',
                        '{"css":"p{background:\\\\75 rl(x)}"}', '{"css":5}']:
            popup.locator('#json').fill(invalid)
            popup.locator('#preview-json').click()
            expect(popup.locator('#status')).to_have_class('error')
            expect(page.locator('.q_feed')).to_have_css('width','840px')
        popup.locator('#json').fill('{"width":960,"inset":16,"paragraphs":1.3}')
        popup.locator('#preview-json').click()
        expect(page.locator('.q_feed')).to_have_css('width','960px')
        expect(friends.locator('.rb-feed__main')).to_have_css('width', '960px')
        page.set_viewport_size({'width':600,'height':800})
        expect(page.locator('.q_feed')).to_have_css('width','568px')
        popup.reload()
        popup.locator('#reject').click()
        expect(page.locator('.q_feed')).to_have_css('width','600px')
        popup.reload()
        expect(popup.locator('#controls')).to_be_visible()
        popup.locator('#agent').click()
        popup.locator('#json').fill('{"enabled":false}')
        popup.locator('#preview-json').click()
        expect(page.locator('html[data-lj-reading]')).to_have_count(0)
        expect(popup.locator('#enabled')).not_to_be_checked()
        popup.reload()
        expect(popup.locator('#trial')).to_be_visible()
        expect(popup.locator('#enabled')).not_to_be_checked()
        popup.locator('#reject').click()
        expect(popup.locator('#enabled')).to_be_checked()
        popup.locator('#agent').click()
        popup.locator('#json').fill('{"css":"html[data-lj-reading] p { color: rgb(1, 2, 3) !important }"}')
        popup.locator('#preview-json').click()
        expect(page.locator('p').first).to_have_css('color', 'rgb(1, 2, 3)')
        popup.locator('#reject').click()
        expect(page.locator('#ljr-own-style')).to_have_count(0)
        popup.locator('#agent').click()
        popup.locator('#json').fill('{"size":24,"css":"html[data-lj-reading] p { letter-spacing: 2px !important }"}')
        popup.locator('#preview-json').click()
        popup.locator('#accept').click()
        page.reload()
        expect(page.locator('p')).to_have_css('font-size','24px')
        expect(page.locator('p')).to_have_css('letter-spacing','2px')
        popup.locator('#enabled').click()
        expect(page.locator('#ljr-own-style')).to_have_count(0)
        ctx.close()
        print('Extension browser checks passed')


def agent_file():
    """An agent edits settings.json in an unpacked copy. Chromium applies it on load and when the popup opens."""
    source = Path(__file__).resolve().parents[1] / 'extension'
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        extension = Path(folder) / 'extension'
        shutil.copytree(source, extension)
        settings = extension / 'settings.json'
        settings.write_text('{"size": 22, "buttons": "native", "css": "html[data-lj-reading] p { word-spacing: 3px !important }"}')
        digest = sha256(str(extension).encode()).hexdigest()[:32]
        identifier = ''.join(chr(ord('a') + int(n, 16)) for n in digest)
        ctx = pw.chromium.launch_persistent_context(Path(folder) / 'profile', channel='chromium', headless=True,
                args=[f'--disable-extensions-except={extension}', f'--load-extension={extension}'])
        ctx.route('https://**/*', lambda route: route.fulfill(
            body='<html><body><div class="aentry-post__text"><p>Текст</p></div></body></html>',
            content_type='text/html;charset=utf-8'))
        page = ctx.pages[0]
        page.goto('https://journal.livejournal.com/')
        expect(page.locator('p')).to_have_css('font-size', '22px')
        expect(page.locator('p')).to_have_css('word-spacing', '3px')
        popup = ctx.new_page()
        popup.goto(f'chrome-extension://{identifier}/popup.html')
        expect(popup.locator('#buttons')).to_have_value('native')
        expect(popup.locator('#file-note')).to_be_hidden()
        popup.locator('#size').press('ArrowRight')
        expect(page.locator('p')).to_have_css('font-size', '23px')
        popup.reload()
        expect(popup.locator('#size')).to_have_value('23')
        for invalid, reason in [('{"size": 99}', 'size'), ('{"css": "p { background: url(x) }"}', 'javascript:'), ('{', 'JSON')]:
            settings.write_text(invalid)
            popup.reload()
            expect(popup.locator('#file-note')).to_be_visible()
            expect(popup.locator('#file-note')).to_contain_text(reason)
            expect(page.locator('p')).to_have_css('font-size', '23px')
            # Chrome caps a popup at 600px; the actions must stay in view.
            assert popup.evaluate('document.body.offsetHeight') <= 600
            assert popup.locator('#reset').bounding_box()['y'] + 20 <= 600
            # A status line makes the list longer than the popup: it scrolls instead of covering the actions.
            popup.evaluate("message('Не удалось сохранить настройки.', true)")
            assert popup.evaluate('document.body.offsetHeight') <= 600
            footer = popup.locator('#controls footer').bounding_box()['y']
            assert popup.locator('#scroll').bounding_box()['y'] + popup.locator('#scroll').bounding_box()['height'] <= footer
            popup.locator('#ads').scroll_into_view_if_needed()
            box = popup.locator('#ads').bounding_box()
            assert box['y'] + box['height'] <= footer
        settings.unlink()
        popup.reload()
        expect(popup.locator('#file-note')).to_be_hidden()
        settings.write_text('{"size": 99}')
        popup.locator('#agent').click()
        popup.locator('#copy-guide').click()
        popup.reload()
        expect(popup.locator('#editor')).to_be_visible()
        expect(popup.locator('#file-note')).to_contain_text('size')
        assert popup.evaluate('document.body.offsetHeight') <= 600
        popup.locator('#back').click()
        settings.write_text('{"size": 20}')
        popup.reload()
        expect(popup.locator('#file-note')).to_be_hidden()
        expect(page.locator('p')).to_have_css('font-size', '20px')
        expect(page.locator('p')).to_have_css('word-spacing', '3px')
        settings.write_text('{}')
        popup.reload()
        expect(page.locator('p')).to_have_css('font-size', '20px')
        # The same values are applied again when the agent updates "note".
        popup.locator('#size').press('ArrowRight')
        settings.write_text('{"note": "1", "size": 20}')
        popup.reload()
        expect(page.locator('p')).to_have_css('font-size', '20px')
        popup.locator('#size').press('ArrowRight')
        settings.write_text('{"note": "2", "size": 20}')
        popup.reload()
        expect(page.locator('p')).to_have_css('font-size', '20px')
        # A file written during a preview waits for the reader's decision.
        popup.locator('#agent').click()
        popup.locator('#json').fill('{"size":27}')
        popup.locator('#preview-json').click()
        settings.write_text('{"paper": "warm"}')
        popup.reload()
        expect(popup.locator('#trial')).to_be_visible()
        expect(popup.locator('#file-note')).to_contain_text('примерку')
        expect(page.locator('p')).to_have_css('font-size', '27px')
        popup.locator('#accept').click()
        expect(popup.locator('#file-note')).to_be_hidden()
        expect(popup.locator('#paper')).to_have_value('warm')
        expect(page.locator('p')).to_have_css('font-size', '27px')
        expect(page.locator('body')).to_have_css('background-color', 'rgb(251, 247, 238)')
        # Reset stores nothing, so later defaults reach the reader.
        popup.locator('#reset').click()
        assert popup.evaluate("chrome.storage.local.get(['size', 'sidebar', 'paper'])") == {}
        ctx.close()
        print('Extension settings file checks passed')


def upgrade():
    """A reader of 1.1 has the old default, the hidden left menu, stored by «Сбросить». 1.2 shows the menu block again."""
    extension = Path(__file__).resolve().parents[1] / 'extension'
    digest = sha256(str(extension).encode()).hexdigest()[:32]
    identifier = ''.join(chr(ord('a') + int(n, 16)) for n in digest)
    with TemporaryDirectory() as folder, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(folder, channel='chromium', headless=True,
                args=[f'--disable-extensions-except={extension}', f'--load-extension={extension}'])
        ctx.route('https://**/*', lambda route: route.fulfill(
            body='<html><body><aside class="rb-sidebar">Меню</aside><div class="rb-streams">Потоки</div></body></html>',
            content_type='text/html;charset=utf-8'))
        popup = ctx.new_page()
        popup.goto(f'chrome-extension://{identifier}/popup.html')
        expect(popup.locator('#sidebar')).to_have_value('links')
        old = {'enabled': True, 'font': 'serif', 'paper': 'white', 'size': 20, 'leading': 1.55, 'width': 840,
               'inset': 0, 'paragraphs': 0.6, 'sidebar': 'hidden', 'rail': True, 'streams': True, 'ads': True, 'comments': True}
        popup.evaluate('values => chrome.storage.local.clear().then(() => chrome.storage.local.set(values))', old)
        page = ctx.pages[0]
        page.goto('https://journal.livejournal.com/')
        expect(page.locator('.rb-sidebar')).to_be_visible()
        expect(page.locator('.rb-streams')).to_be_hidden()
        popup.reload()
        expect(popup.locator('#sidebar')).to_have_value('links')
        expect(popup.locator('#size')).to_have_value('20')
        # A choice made in 1.2 stays.
        popup.select_option('#sidebar', 'hidden')
        popup.reload()
        page.reload()
        expect(popup.locator('#sidebar')).to_have_value('hidden')
        expect(page.locator('.rb-sidebar')).to_be_hidden()
        ctx.close()
        print('Extension upgrade checks passed')


if __name__ == '__main__':
    main()
    agent_file()
    upgrade()
