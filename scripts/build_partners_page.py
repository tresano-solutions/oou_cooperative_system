"""Build deploy/vps/landing/partners.html.

The public partner page is a static file, but its application questions come from
affiliate_application.py so the form, the server-side check and HQ's review screen always agree.
Edit the page text in scripts/partners_page/partners.src.html, edit the questions in
affiliate_application.py, then run:

    python scripts/build_partners_page.py

The icons and logo come from the homepage so the page matches it. A test fails if the committed
partners.html is out of date with its source.
"""
import html
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import affiliate_application as form  # noqa: E402

LANDING = ROOT / 'deploy' / 'vps' / 'landing'
SOURCE = ROOT / 'scripts' / 'partners_page' / 'partners.src.html'
OUTPUT = LANDING / 'partners.html'

# A chat-bubble icon of our own (the homepage set has none).
CHAT_SYMBOL = ('  <symbol id="i-chat" viewBox="0 0 24 24"><path d="M4 4.5h16A1.5 1.5 0 0 1 21.5 6v9.5a1.5 1.5 0 0 1-1.5 1.5h-9.2'
               'L6 20.8V17H4a1.5 1.5 0 0 1-1.5-1.5V6A1.5 1.5 0 0 1 4 4.5z" stroke-linejoin="round"/>'
               '<path d="M7.5 9.5h9M7.5 12.5h5.5"/></symbol>\n')


def _e(value):
    return html.escape(str(value), quote=True)


def _help(question):
    return f'<div class="q-help">{_e(question["help"])}</div>' if question.get('help') else ''


def _question_html(q):
    key, label = q['key'], q['label']
    required = q['required']
    if q['type'] == 'radio':
        choices = ''.join(
            f'<label class="choice"><input type="radio" name="{key}" value="{_e(o)}"{" required" if required else ""}>'
            f'<span>{_e(o)}</span></label>' for o in q['options'])
        return (f'<div class="q wide" role="radiogroup" aria-labelledby="q-{key}"><div class="q-label" id="q-{key}">{_e(label)}</div>'
                f'{_help(q)}<div class="choices">{choices}</div></div>')
    if q['type'] == 'checkbox':
        choices = ''.join(
            f'<label class="choice"><input type="checkbox" name="{key}" value="{_e(o)}"><span>{_e(o)}</span></label>'
            for o in q['options'])
        return (f'<div class="q wide" role="group" aria-labelledby="q-{key}" data-multi="{key}"{" data-required" if required else ""}>'
                f'<div class="q-label" id="q-{key}">{_e(label)}</div>{_help(q)}<div class="choices">{choices}</div></div>')
    note = f' <small>{_e(q["help"])}</small>' if q.get('help') else ''
    if q['type'] == 'select':
        options = '<option value="">Select one</option>' + ''.join(f'<option>{_e(o)}</option>' for o in q['options'])
        return f'<label class="q">{_e(label)}{note}<select name="{key}"{" required" if required else ""}>{options}</select></label>'
    autocomplete = ' autocomplete="address-level2"' if key == 'city' else ' autocomplete="off"'
    return (f'<label class="q">{_e(label)}{note}<input name="{key}" maxlength="{q["max"]}"'
            f'{" required" if required else ""}{autocomplete}></label>')


def questions_html():
    """The question groups, one fieldset per section, in the order of affiliate_application.QUESTIONS."""
    out = []
    for section_key, title in form.SECTIONS:
        items = [_question_html(q) for q in form.QUESTIONS if q['section'] == section_key]
        out.append(f'      <fieldset class="q-section">\n        <legend>{_e(title)}</legend>\n'
                   f'        <div class="q-list">\n          ' + '\n          '.join(items) + '\n        </div>\n      </fieldset>')
    return '\n'.join(out)


def build():
    home = (LANDING / 'index.html').read_text(encoding='utf-8').replace('\r\n', '\n')
    sprite = re.search(r'<svg width="0" height="0" style="position:absolute" aria-hidden="true"><defs>.*?</defs></svg>',
                       home, re.S).group(0)
    sprite = sprite.replace('</defs></svg>', CHAT_SYMBOL + '</defs></svg>')
    logos = re.findall(r'<svg class="logo-mark".*?</svg>', home, re.S)
    assert len(logos) >= 2, 'the homepage should have a header logo and a footer logo'

    page = SOURCE.read_text(encoding='utf-8').replace('\r\n', '\n')
    for marker, value in (('<!--SPRITE-->', sprite), ('<!--LOGO-->', logos[0]), ('<!--FOOTLOGO-->', logos[1]),
                          ('<!--APPLICATION_QUESTIONS-->', questions_html()),
                          ('<!--CONSENT_APPLICANT-->', _e(form.CONSENT_APPLICANT)),
                          ('<!--DECLARATION_APPLICANT-->', _e(form.DECLARATION_APPLICANT))):
        assert marker in page, marker
        page = page.replace(marker, value)

    # Keep only the icons the page uses, so the file stays light.
    used = set(re.findall(r'<use href="#(i-[a-z-]+)"', page))
    page = re.sub(r'  <symbol id="(i-[a-z-]+)".*?</symbol>\n',
                  lambda m: m.group(0) if m.group(1) in used else '', page, flags=re.S)
    return page


def main():
    page = build()
    OUTPUT.write_text(page, encoding='utf-8', newline='\n')
    print(f'wrote {OUTPUT.relative_to(ROOT)} ({len(page):,} bytes, {len(form.QUESTIONS)} questions)')


if __name__ == '__main__':
    main()
