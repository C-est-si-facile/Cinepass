#!/usr/bin/env python3
"""Refresh data/seances.json and data/affiches.json for today and the 7 days that follow.

Sources, merged cinema by cinema, day by day:
  - AlloCiné's public /seance/ pages (today only; robots.txt forbids the /_/ addresses);
  - paris-cine.info and filmorama.app, used with their authors' permission.
The full run is weekly. With --daily, only AlloCiné is read, to add today's showtimes where
they are missing (mostly outside Paris). Every run drops the days that are over.
The three sources are read in parallel, each at one request a second at most.
"""
import base64, datetime, gzip, html, json, pathlib, re, sys, threading, time, unicodedata
import urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

DATA = pathlib.Path(__file__).resolve().parent.parent / 'data'
AGENT = 'CinePassMap/1.0'
DAYS = 8
BATCH = 8        # cinemas asked to Filmorama in one request
GIVE_UP = 5      # failures in a row after which a source is left alone
PARIS_CINE = 'https://paris-cine.info/apis/'
FILMORAMA = 'https://www.filmorama.app/graphql'
ALLOCINE = 'https://www.allocine.fr/seance/'
TITLE = re.compile(r'class="meta-title-link"[^>]*>([^<]+)<')
TIME = re.compile(r'data-showtime-time="(\d{4}-\d\d-\d\d)T(\d\d:\d\d)')
POSTER = re.compile(r'(?:data-src|src)="(https://[a-z0-9.]+\.acsta\.net/[^"]+\.(?:jpe?g|png|webp))"')


def read(name):
    try:
        return json.loads((DATA / name).read_text(encoding='utf-8'))
    except FileNotFoundError:
        return {}


def write(name, value):
    (DATA / name).write_text(json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n', encoding='utf-8')


class Blocked(Exception):
    """The source refuses us (403, 429) or keeps failing: stop asking it."""


last_start = {}  # host -> when the last request to it started (one thread per host)
failures = {}    # host -> failures in a row


def fetch(url, body=None):
    host = urllib.parse.urlsplit(url).netloc
    headers = {'User-Agent': AGENT, 'Accept-Encoding': 'gzip'}
    if body:
        headers['Content-Type'] = 'application/json'
        body = json.dumps(body).encode()
    if failures.get(host, 0) >= GIVE_UP:
        raise Blocked(f'{host} : abandon')
    for attempt in (1, 2):
        time.sleep(max(0, last_start.get(host, -1) + 1 - time.monotonic()))  # one request a second at most
        last_start[host] = time.monotonic()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body, headers=headers), timeout=30) as response:
                raw = response.read()
                if response.headers.get('Content-Encoding') == 'gzip':
                    raw = gzip.decompress(raw)
            failures[host] = 0
            return raw.decode('utf-8', 'replace')
        except urllib.error.HTTPError as error:
            if error.code in (403, 429):
                failures[host] = GIVE_UP
                raise Blocked(f'{host} : refus {error.code}') from error
            if error.code < 500 or attempt == 2:
                failures[host] = failures.get(host, 0) + 1
                raise
        except Exception:  # timeout, connection cut: one more try
            if attempt == 2:
                failures[host] = failures.get(host, 0) + 1
                raise
        time.sleep(3)


def progress(source, done, total):
    print(f'[{time.monotonic() - started:5.0f} s] {source} {done}/{total}', flush=True)


started = time.monotonic()


def key(text):
    """A title or a name without accents, case or punctuation, to compare two sources."""
    plain = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    return re.sub(r'[^a-z0-9]+', '', plain.lower())


def booking_link(url):
    """A booking page: https only, without the source's tracking parameters."""
    if not url or not url.startswith('https://'):
        return None
    parts = urllib.parse.urlsplit(url)
    if parts.netloc == 's.pathe.fr':
        return 'https://s.pathe.fr' + parts.path.replace('/en/', '/fr/', 1)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not k.startswith(('utm_', 'mtm_')) and k != 'partenaire']
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


class Programme:
    def __init__(self, days):
        self.days = days
        self.shows = {}    # (cinema, day, title key) -> {'title', 'times': {time: set of sources}, 'booking'}
        self.posters = {}  # title key -> URL
        self.lost = []     # (cinema, day or None, title key or None) that a source failed to give
        self.reached = 0

    def merge(self, other):
        for where, film in other.shows.items():
            mine = self.shows.setdefault(where, {'title': film['title'], 'times': {}, 'booking': {}})
            for hour, sources in film['times'].items():
                mine['times'].setdefault(hour, set()).update(sources)
            for hour, link in film['booking'].items():
                mine['booking'].setdefault(hour, link)
        for name, url in other.posters.items():
            self.posters.setdefault(name, url)
        self.lost += other.lost

    def keep(self, old):
        """Take back the showtimes already known where a source failed this time."""
        for cinema, entry in old.items():
            for day, films in entry.get('days', {}).items():
                for film in films:
                    name = key(film['title']) or film['title']
                    if any(c == cinema and d in (None, day) and t in (None, name) for c, d, t in self.lost):
                        for hour in film['showtimes']:
                            self.add('avant', cinema, day, film['title'], hour, film.get('booking', {}).get(hour))

    def add(self, source, cinema, day, title, hour, booking=None):
        if day not in self.days or not title or not re.fullmatch(r'\d\d:\d\d', hour):
            return
        film = self.shows.setdefault((cinema, day, key(title) or title), {'title': title, 'times': {}, 'booking': {}})
        film['times'].setdefault(hour, set()).add(source)
        link = booking_link(booking)
        if link:
            film['booking'].setdefault(hour, link)


def booking_in_class(tag):
    """AlloCiné writes the booking address in base64 in the class of the showtime."""
    found = re.search(r'class="ACr([A-Za-z0-9+/=]+)', tag)
    if not found:
        return None
    try:
        code = found.group(1).replace('ACr', '')
        return base64.b64decode(code + '=' * (-len(code) % 4)).decode('ascii')
    except (ValueError, UnicodeDecodeError):
        return None


def from_allocine(programme, cinemas):
    for done, cinema in enumerate(cinemas, 1):
        url = cinema.get('allocine_url') or ''
        if done % 10 == 0 or done == len(cinemas):
            progress('AlloCiné', done, len(cinemas))
        if not url.startswith(ALLOCINE):
            continue
        try:
            page = fetch(url)
            day = re.search(r'data-selected-date="(\d{4}-\d\d-\d\d)"', page).group(1)
            titles = list(TITLE.finditer(page))
            for i, match in enumerate(titles):
                part = page[match.end():titles[i + 1].start() if i + 1 < len(titles) else len(page)]
                title = html.unescape(match.group(1)).strip()
                for tag in re.findall(r'<[a-z]+ [^>]*data-showtime-time="[^>]*>', part):
                    when = TIME.search(tag)
                    if when and when.group(1) == day:
                        programme.add('allocine', cinema['id'], day, title, when.group(2), booking_in_class(tag))
            for tag in re.findall(r'<img[^>]+>', page):
                alt, src = re.search(r'alt="poster du film ([^"]*)"', tag), POSTER.search(tag)
                if alt and src:
                    programme.posters[key(html.unescape(alt.group(1)))] = src.group(1)
            programme.reached += 1
        except Exception as error:
            programme.lost.append((cinema['id'], programme.days[0], None))
            print(f"AlloCiné {cinema['id']}: {error}", file=sys.stderr)


def from_paris_cine(programme, cinemas):
    """paris-cine.info names cinemas by their AlloCiné code."""
    ours = {c['allocine_theater_id']: c['id'] for c in cinemas if c.get('allocine_theater_id')}
    films = {}
    for day in programme.days:
        try:
            for film in json.loads(fetch(f'{PARIS_CINE}get_movies.php?day={day}'))['data']:
                if int(film['id']) > 0:  # there is no answer for film 0
                    films[int(film['id'])] = film['ti']
        except Exception as error:
            programme.lost += [(cinema, day, None) for cinema in ours.values()]
            print(f'paris-cine {day}: {error}', file=sys.stderr)
    # One request per film gives its showtimes for all the days to come.
    for done, (number, title) in enumerate(films.items(), 1):
        try:
            shows = json.loads(fetch(f'{PARIS_CINE}get_showtimes.php?mov_id={number}&day={programme.days[0]}'))['showtimes']
            for show in shows:
                if show['tid'] in ours:
                    start = show['start']
                    programme.add('paris-cine', ours[show['tid']], start[:10], title, start[11:16], show.get('book'))
                    programme.posters.setdefault(key(title), f'{PARIS_CINE}get_poster.php?id={number}')
            programme.reached += 1
        except Exception as error:
            programme.lost += [(cinema, None, key(title) or title) for cinema in ours.values()]
            if not isinstance(error, Blocked):
                print(f'paris-cine film {number}: {error}', file=sys.stderr)
        if done % 50 == 0 or done == len(films):
            progress('paris-cine', done, len(films))


def graphql(query):
    answer = json.loads(fetch(FILMORAMA, {'query': query}))
    if answer.get('errors'):
        raise ValueError(answer['errors'][0].get('message'))
    return answer['data']


def batched(parts):
    """Send several GraphQL fields in one request. A refused batch is asked again one by one.

    parts: {name: field}. Returns {name: answer}, without the names that failed.
    """
    answers, names = {}, list(parts)
    groups = [names[i:i + BATCH] for i in range(0, len(names), BATCH)]
    for group in groups:  # grows when a batch is split
        try:
            answers.update(graphql('query { %s }' % ' '.join(f'{n}: {parts[n]}' for n in group)))
        except Exception as error:
            if len(group) > 1 and not isinstance(error, Blocked):
                groups += [[n] for n in group]
            else:
                print(f"filmorama {', '.join(group)}: {error}", file=sys.stderr)
        progress('filmorama', len(answers), len(parts))
    return answers


def matching(cinema, found):
    """Among Filmorama's cinemas, the one with our postal code and a matching name."""
    words = [w for w in re.split(r'\W+', cinema['name']) if len(w) > 2 and key(w) not in ('cinema', 'pathe', 'les')]
    wanted = key(cinema['name'])
    for c in found:
        name = key(c['name'])
        if c['postalCode'] == cinema['postal_code'] and (
                name in wanted or wanted in name or sum(key(w) in name for w in words) >= max(1, len(words) - 1)):
            return c['id']
    return None


def filmorama_ids(programme, cinemas):
    """{our id: Filmorama id}, remembered in data/ so that each cinema is only searched once."""
    known = read('filmorama_ids.json')
    queries = {c['id']: [c['name']] + [w for w in re.split(r'\W+', c['name'])
                                       if len(w) > 2 and key(w) not in ('cinema', 'pathe', 'les')]
               for c in cinemas if c['id'] not in known}
    attempt = 0
    while True:
        asked = [c for c in cinemas if c['id'] not in known and attempt < len(queries.get(c['id'], []))]
        if not asked:
            return known
        answers = batched({f's{i}': 'searchResults(query: %s, maxNumberOfResults: 20) { cinemas { id name postalCode } }'
                                    % json.dumps(queries[c['id']][attempt]) for i, c in enumerate(asked)})
        for i, cinema in enumerate(asked):
            if f's{i}' not in answers:
                programme.lost += [(cinema['id'], day, None) for day in programme.days]
                del queries[cinema['id']]
                continue
            number = matching(cinema, answers[f's{i}']['cinemas'])
            if number:
                known[cinema['id']] = number
        attempt += 1


def from_filmorama(programme, cinemas):
    fields = ' '.join(f'd{i}: filmsWithScreenings(day: "{day}") {{ title screenings {{ day localTime }} }}'
                      for i, day in enumerate(programme.days))
    paris = [c for c in cinemas if c.get('department') == '75']
    known = filmorama_ids(programme, paris)
    asked = [c for c in paris if c['id'] in known]
    answers = batched({f'c{i}': f"cinema(id: {json.dumps(known[c['id']])}) {{ {fields} }}" for i, c in enumerate(asked)})
    for i, cinema in enumerate(asked):
        try:
            films = answers[f'c{i}']
            if films is None:  # the remembered id is no longer good: search again next time
                del known[cinema['id']]
                raise ValueError('cinéma inconnu')
            for j, day in enumerate(programme.days):
                for film in films[f'd{j}']:
                    for show in film['screenings']:
                        programme.add('filmorama', cinema['id'], day, film['title'], show['localTime'][:5].replace('h', ':'))
            programme.reached += 1
        except Exception as error:
            programme.lost += [(cinema['id'], day, None) for day in programme.days]
            if not isinstance(error, KeyError):
                print(f"filmorama {cinema['id']}: {error}", file=sys.stderr)
    if known:
        write('filmorama_ids.json', dict(sorted(known.items())))


def daily():
    """Add today's showtimes from AlloCiné to the cinemas that lack them, and drop past days."""
    now = datetime.datetime.now(ZoneInfo('Europe/Paris'))
    today = now.date().isoformat()
    programme = Programme([today])
    from_allocine(programme, read('cinemas.json'))
    result = {}
    for cinema, old in read('seances.json').items():
        kept = {d: films for d, films in old.get('days', {}).items() if d >= today}
        if kept:
            result[cinema] = {'updated_at': old.get('updated_at'), 'days': kept}
    new = {}
    for (cinema, day, film_key), film in sorted(programme.shows.items()):
        entry = {'title': film['title'], 'showtimes': sorted(film['times'])}
        if film['booking']:
            entry['booking'] = film['booking']
        new.setdefault(cinema, []).append(entry)
    for cinema, films in new.items():
        days = result.setdefault(cinema, {'updated_at': None, 'days': {}})
        if today not in days['days']:
            days['days'][today] = films
            days['updated_at'] = now.isoformat(timespec='seconds')
    titles = {f['title'] for c in result.values() for films in c['days'].values() for f in films}
    old_posters = read('affiches.json')
    posters = {t: old_posters.get(t) or programme.posters.get(key(t)) for t in sorted(titles)}
    write('seances.json', result)
    write('affiches.json', {t: u for t, u in posters.items() if u})
    print(f"{today} : {len(new)} cinémas relevés sur AlloCiné, {len(result)} avec des séances")
    if not new:
        sys.exit(1)


def main():
    now = datetime.datetime.now(ZoneInfo('Europe/Paris'))
    days = [(now.date() + datetime.timedelta(i)).isoformat() for i in range(DAYS)]
    cinemas = read('cinemas.json')
    sources = {'AlloCiné': from_allocine, 'paris-cine': from_paris_cine, 'filmorama': from_filmorama}
    parts = {name: Programme(days) for name in sources}

    def run(name):
        try:
            sources[name](parts[name], cinemas)
        except Exception as error:  # the source is lost as a whole: keep what we had from it
            parts[name].reached = 0
            parts[name].lost += [(c['id'], day, None) for c in cinemas for day in days]
            print(f'{name}: {error}', file=sys.stderr)

    threads = [threading.Thread(target=run, args=(name,)) for name in sources]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    programme = Programme(days)
    for part in parts.values():  # always in the same order, whichever finished first
        programme.merge(part)
    reached = {name: part.reached for name, part in parts.items()}
    old_shows = read('seances.json')
    programme.keep(old_shows)

    result, titles = {}, {}
    for (cinema, day, film_key), film in sorted(programme.shows.items()):
        entry = {'title': film['title'], 'showtimes': sorted(film['times'])}
        if film['booking']:
            entry['booking'] = film['booking']
        result.setdefault(cinema, {'updated_at': now.isoformat(timespec='seconds'), 'days': {}})['days'].setdefault(day, []).append(entry)
        titles[film['title']] = film_key
    # A cinema that no source gave this time keeps the days it had that are not over.
    for cinema, old in old_shows.items():
        kept = {d: films for d, films in old.get('days', {}).items() if d in days}
        if cinema not in result and kept:
            result[cinema] = {'updated_at': old.get('updated_at'), 'days': kept}
            titles.update({f['title']: key(f['title']) for films in kept.values() for f in films})

    times = [s - {'avant'} for f in programme.shows.values() for s in f['times'].values()]
    print(f"{now:%F %H:%M} sources jointes : {reached}, en {time.monotonic() - started:.0f} s")
    print(f"{len(result)} cinémas, {len(titles)} films, {len(times)} séances dont {sum(len(s) > 1 for s in times)} confirmées par au moins deux sources")
    if not result or not all(reached.values()):
        print('Une source ne répond plus.', file=sys.stderr)
    if result:
        old_posters = read('affiches.json')
        write('seances.json', result)
        write('affiches.json', {t: programme.posters.get(k) or old_posters.get(t) for t, k in sorted(titles.items())
                                if programme.posters.get(k) or old_posters.get(t)})
    if not result or not all(reached.values()):
        sys.exit(1)


if __name__ == '__main__':
    daily() if '--daily' in sys.argv else main()
