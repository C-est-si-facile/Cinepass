#!/usr/bin/env python3
"""Refresh data/seances.json and data/affiches.json from AlloCiné's public cinema pages.

Only the /seance/ pages are read: robots.txt forbids the /_/ addresses to programs.
Each page gives one day, so this runs daily. Days that are over are dropped.
"""
import base64, datetime, html, json, pathlib, re, sys, time, urllib.request
from zoneinfo import ZoneInfo

DATA = pathlib.Path(__file__).resolve().parent.parent / 'data'
PREFIX = 'https://www.allocine.fr/seance/'
TITLE = re.compile(r'class="meta-title-link"[^>]*>([^<]+)<')
TIME = re.compile(r'data-showtime-time="(\d{4}-\d\d-\d\d)T(\d\d:\d\d)')
SELECTED = re.compile(r'data-selected-date="(\d{4}-\d\d-\d\d)"')
POSTER = re.compile(r'(?:data-src|src)="(https://[a-z0-9.]+\.acsta\.net/[^"]+\.(?:jpe?g|png|webp))"')


def read(name):
    try:
        return json.loads((DATA / name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def write(name, value):
    (DATA / name).write_text(json.dumps(value, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


def booking_url(tag):
    """The Pathé booking address of one showtime, which AlloCiné writes in base64 in the class."""
    found = re.search(r'class="ACr([A-Za-z0-9+/=]+)', tag)
    if not found:
        return None
    try:
        code = found.group(1).replace('ACr', '')
        url = base64.b64decode(code + '=' * (-len(code) % 4)).decode('ascii')
    except (ValueError, UnicodeDecodeError):
        return None
    # Only Pathé's own booking addresses, without AlloCiné's tracking parameters.
    return url.split('?')[0] if url.startswith('https://s.pathe.fr/') else None


def parse(page):
    """Return (date shown, films, posters) for one cinema page."""
    selected = SELECTED.search(page)
    if not selected:
        raise ValueError('no date on the page')
    day = selected.group(1)
    films, links = {}, {}
    titles = list(TITLE.finditer(page))
    for i, match in enumerate(titles):
        end = titles[i + 1].start() if i + 1 < len(titles) else len(page)
        times = {t for d, t in TIME.findall(page[match.end():end]) if d == day}
        if times:
            title = html.unescape(match.group(1)).strip()
            films.setdefault(title, set()).update(times)
            for tag in re.findall(r'<[a-z]+ [^>]*data-showtime-time="[^>]*>', page[match.end():end]):
                when, url = TIME.search(tag), booking_url(tag)
                if url and when and when.group(1) == day:
                    links.setdefault(title, {}).setdefault(when.group(2), url)
    posters = {}
    for tag in re.findall(r'<img[^>]+>', page):
        alt = re.search(r'alt="poster du film ([^"]*)"', tag)
        url = POSTER.search(tag)
        if alt and url:
            posters[html.unescape(alt.group(1)).strip()] = url.group(1)
    programme = [{'title': t, 'showtimes': sorted(s), **({'booking': links[t]} if t in links else {})} for t, s in films.items()]
    return day, programme, posters


def main():
    now = datetime.datetime.now(ZoneInfo('Europe/Paris'))
    today = now.date().isoformat()
    cinemas = [c for c in read('cinemas.json') if (c.get('allocine_url') or '').startswith(PREFIX)]
    # Past days are removed, whatever happens with the downloads below.
    seances = {k: v for k, v in read('seances.json').items() if v.get('date', '') >= today}
    posters = read('affiches.json')
    failed = []
    for cinema in cinemas:
        try:
            request = urllib.request.Request(cinema['allocine_url'], headers={'User-Agent': 'CinePassMap/1.0'})
            with urllib.request.urlopen(request, timeout=30) as response:
                day, films, found = parse(response.read().decode('utf-8', 'replace'))
            posters.update(found)
            if day >= today:
                seances[cinema['id']] = {'date': day, 'updated_at': now.isoformat(timespec='seconds'), 'films': films}
        except Exception as error:
            failed.append(cinema['id'])
            print(f"{cinema['id']}: {error}", file=sys.stderr)
        time.sleep(2)
    shown = {f['title'] for v in seances.values() for f in v['films']}
    write('seances.json', seances)
    write('affiches.json', {t: u for t, u in sorted(posters.items()) if t in shown})
    print(f'{today}: {len(seances)} cinémas à jour, {len(shown)} films, {len(failed)} échecs sur {len(cinemas)}')
    # A red run warns that AlloCiné blocked the robot or changed its pages.
    if len(failed) > len(cinemas) / 2 or not shown:
        sys.exit(1)


if __name__ == '__main__':
    main()
