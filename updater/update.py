"""NU Planner updater: Registrar PDF -> current semester data -> Cloudflare Worker (KV).
Run by GitHub Actions (.github/workflows/update.yml), started by the Cloudflare Worker every 20 minutes from 08:00 to 18:00.

Steps:
 1. download the Registrar's "schedule by term" PDF (TERM_ID)
 2. read its table rows (pdfplumber) and check every row has the expected shape
 3. build the semester in the site's layout {p, s} (same rules as the site's db/ files)
 4. compare with the live data: stop if nothing changed, refuse if it looks broken
 5. upload to the Worker

Settings come from environment variables (the workflow passes the repo's Actions variables and secret):
  TERM_NAME="Spring 2027" TERM_ID=826 API_URL=https://... UPDATE_KEY=... python updater/update.py
  add PDF_FILE=<saved.pdf> to read a saved PDF, DRY_RUN=1 to upload nothing,
  and SINCE=<address or file of a db/ copy, e.g. https://.../db/spring2027.js> to also list for students, once,
  what changed since that copy (the workflow's "since" box when it is run by hand)

Section layout (the site's db/ files):
 [school, level, code, section, title, US credits, ECTS, start date, end date, enrolled, capacity,
  [professor indexes into p], [[days], start, end, room] meetings..., note]
 - a section listed on several rows (same code, section and dates) is one section with all its meetings;
   a continuation row (only days and time) belongs to the row above, in its room
 - days M T W R F S -> 0..5; times in minutes from midnight; room without its " - cap:N"
 - meetings sorted by first day, then start time; no meeting at all -> note "Online/Distant"
"""
import io, os, re, json, hashlib, datetime, urllib.request, urllib.error
import pdfplumber

PDF_URL = 'https://registrar.nu.edu.kz/registrar_downloads/json?method=printDocument&name=school_schedule_by_term&termid={}'
DAY = {'M': 0, 'T': 1, 'W': 2, 'R': 3, 'F': 4, 'S': 5}
SCHOOLS = {'SSH', 'SoE', 'SCAI', 'GSB', 'GSE', 'GSPP', 'SoM', 'CPS'}   # any other school code becomes "Other"
MAX_BAD_ROWS = 0.02    # refuse when more than 2% of course rows are unreadable
MIN_KEEP = 0.8         # refuse when fewer than 80% of the live sections would remain
KEEP_DAYS = 7          # schedule changes stay in the "What changed" list this long (a week)
MAX_CHANGES = 300      # and the list holds at most this many
MAX_RUN_CHANGES = 200  # more changed sections than this in one run is a change in how the PDF is written, not news
UA = 'nu-planner-updater'


class UpdateError(Exception):
    """the data was not updated, and why"""


def log(*a):
    print(*a, flush=True)


def http(url, data=None, headers=None, timeout=90):
    req = urllib.request.Request(url, data=data, headers={'User-Agent': UA, **(headers or {})}, method='POST' if data is not None else 'GET')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.read()


# ---------- 1. the PDF ----------
# The download link answers browsers, not scripts: act like one. Visit the site first (for its cookies),
# then ask for the PDF with browser headers and the site as the referring page.
SITE = 'https://registrar.nu.edu.kz/'
BROWSER = {
    'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36',
    'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,application/pdf,*/*;q=0.8',
    'Accept-Language': 'en-US,en;q=0.9,ru;q=0.8',
}


def get_pdf(term_id, pdf_file=None):
    """the PDF as a file-like object"""
    if pdf_file:
        return open(pdf_file, 'rb')
    import http.cookiejar
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    last = None
    for attempt in range(3):
        try:
            try:
                with opener.open(urllib.request.Request(SITE, headers=BROWSER), timeout=60) as r:
                    r.read()
            except Exception as e:
                log(f'Visiting the site first failed: {e}')
            req = urllib.request.Request(PDF_URL.format(term_id), headers={**BROWSER, 'Referer': SITE})
            with opener.open(req, timeout=120) as r:
                body = r.read()
            if body[:5] == b'%PDF-':
                log(f'PDF downloaded: {len(body) // 1024} KB')
                return io.BytesIO(body)
            last = f'not a PDF: {body[:300]!r}'
        except urllib.error.HTTPError as e:
            # show what the server said: it tells whether this is a block, a missing session or an outage
            msg = e.read()[:500].decode('utf-8', 'replace').replace('\n', ' ')
            last = f'HTTP {e.code}: {msg}'
        except Exception as e:
            last = e
        log(f'Download attempt {attempt + 1} failed: {last}')
        if attempt < 2:
            import time
            time.sleep(10)
    raise UpdateError(f'Could not download the schedule PDF ({last})')


# ---------- 2. table rows ----------
def read_rows(pdf_file):
    rows, title = [], ''
    with pdfplumber.open(pdf_file) as pdf:
        title = ((pdf.pages[0].extract_text() or '').split('\n') or [''])[0].strip()
        for page in pdf.pages:
            for t in page.extract_tables():
                for r in t:
                    r = [(c or '') for c in r]
                    if len(r) != 15 or r[0].strip() == 'School':
                        continue
                    rows.append(r)
    return title, rows


def row_ok(c):
    cs = [x.strip() for x in c]
    online = 'Online' in cs[10] or 'Online' in cs[9]
    if not cs[0]:   # continuation row: days and time only
        return online or (re.fullmatch(r'([MTWRFS]\s*)+', cs[9]) and re.fullmatch(r'\d\d:\d\d [AP]M-\d\d:\d\d [AP]M', cs[10]))
    return (re.fullmatch(r'\d+', cs[11]) and re.fullmatch(r'\d+', cs[12]) and re.fullmatch(r'\d+\.\d', cs[5])
            and re.fullmatch(r'\d+', cs[6]) and re.fullmatch(r'\d\d-[A-Z]{3}-\d\d', cs[7]) and re.fullmatch(r'\d\d-[A-Z]{3}-\d\d', cs[8])
            and (online or (re.fullmatch(r'([MTWRFS]\s*)+', cs[9]) and re.fullmatch(r'\d\d:\d\d [AP]M-\d\d:\d\d [AP]M', cs[10]))))


# ---------- 3. the semester ----------
class Builder:
    def __init__(self, known_names, known_titles):
        self.names = set(known_names)
        self.lower = {n.lower(): n for n in known_names}
        self.titles = known_titles
        self.lex = set()

    @staticmethod
    def join_lines(text):
        """wrapped lines joined with spaces; a line ending in letter + '-' continues without one"""
        out = ''
        for l in [l.strip() for l in text.split('\n') if l.strip()]:
            out = l if not out else (out + l if re.search(r'\w-$', out) else out + ' ' + l)
        return re.sub(r'\s+', ' ', out).strip()

    @staticmethod
    def code(text):
        return re.sub(r'\s+', ' ', text.replace('\n', ' ')).strip()

    def title(self, code, text):
        t = self.join_lines(text)
        k = self.titles.get(code)
        if k and k != t and not re.search(r'\w- \w', k) and re.sub(r'[\s-]', '', k).lower() == re.sub(r'[\s-]', '', t).lower():
            return k
        return t

    # The Registrar writes professors in three ways, and a cell can hold several people:
    #   "First Last"                         one person, no comma
    #   "Last, First" on each person's line  "Bigozhin, Ulan" / "Ghosh, Anjan\nBakytzhanova,\nAziza"
    #   "First Last, First Last"             a list wrapped at the column edge: "Tom Vinaimont,\nAziza\nBakytzhanova"
    # Every name comes out as "First Last". TBA is written "TBA TBA" or "TBA, TBA": both become "TBA TBA".
    PARTICLES = {'den', 'van', 'von', 'de', 'da', 'di', 'del', 'der', 'du', 'le', 'la', 'dos', 'das'}

    @staticmethod
    def name_lines(text):
        """the cell's lines with wraps undone: ", Aliya" under "Nurmukhanbetova", "Campbell-" + "Thomson",
        and a short lower-case piece that ends the word above it ("Nurmukhanbeto" + "va")"""
        L = []
        for l in [x.strip() for x in text.split('\n') if x.strip()]:
            if L and l.startswith(','):
                rest = l[1:].strip()
                L[-1] = L[-1] + ',' + (' ' + rest if rest else '')
            elif L and re.search(r'\w-$', L[-1]):
                L[-1] += l
            elif L and l[0].islower() and not L[-1].endswith(',') and len(l.split()[0]) <= 3:
                L[-1] += l
            else:
                L.append(l)
        return L

    @staticmethod
    def last_first(L):
        """read as "Last, First": a person starts on each line with a comma; lines without one continue it"""
        out, cur, carry = [], None, ''
        for l in L:
            if ',' in l:
                if cur is not None:
                    out.append(cur)
                cur, carry = (carry + ' ' + l).strip(), ''
            elif cur is None:
                carry = (carry + ' ' + l).strip()
            else:
                cur += ' ' + l
        if cur is not None:
            out.append(cur)
        names = []
        for g in out:
            last, first = g.split(',', 1)
            names.append(re.sub(r'\s+', ' ', (first.strip() + ' ' + last.strip()).strip()))
        if carry:
            names.append(carry)
        return names

    @staticmethod
    def comma_list(L):
        """read as "First Last, First Last" """
        return [re.sub(r'\s+', ' ', p).strip() for p in ' '.join(L).split(',') if p.strip()]

    def read_names(self, text):
        L = self.name_lines(text)
        whole = re.sub(r'\s+', ' ', ' '.join(L)).strip()
        if not whole:
            return []
        if re.fullmatch(r'TBA,? ?TBA|TBA', whole):
            return ['TBA TBA']
        if ',' not in whole:
            return [whole]
        listed, lf = self.comma_list(L), self.last_first(L)
        # a piece of one word can't be a whole name, and "Den Brok" is a surname: then it is "Last, First"
        if any(len(p.split()) < 2 or p.split()[0].lower() in self.PARTICLES for p in listed):
            return lf
        # both readings are possible: take the one whose names this PDF writes elsewhere in a way that can be
        # read only one way, then the one the live data knows; else the list (the usual case)
        for known in (lambda n: n in self.lex, lambda n: n in self.names or n.lower() in self.lower):
            a, b = sum(map(known, lf)), sum(map(known, listed))
            if a != b:
                return lf if a > b else listed
        return listed

    def learn(self, rows):
        """names that can be read only one way, to decide the cells that can be read two ways"""
        self.lex = set()
        for c in rows:
            if len(c) < 14 or not c[0].strip():
                continue
            L = self.name_lines(c[13])
            whole = re.sub(r'\s+', ' ', ' '.join(L)).strip()
            if whole and ',' not in whole:
                self.lex.add(whole)
            elif whole and any(len(p.split()) < 2 for p in self.comma_list(L)):
                self.lex.update(self.last_first(L))

    def profs(self, text):
        """the professors of one cell, as "First Last", spelled as the live data has them when it knows them;
        a name the PDF writes in lower case gets capitals ("yingqiu Xie" -> "Yingqiu Xie")"""
        cap = lambda n: ' '.join(w[:1].upper() + w[1:] if w.islower() and w not in self.PARTICLES else w for w in n.split())
        return [n if n in self.names else self.lower.get(n.lower(), cap(n)) for n in self.read_names(text)]

    @staticmethod
    def room(text):
        r = re.sub(r'\s+', ' ', text.replace('\n', ' ')).strip()
        r = re.sub(r'\s*-\s*cap:\s*\d+\s*$', '', r).strip()
        return '' if r.lower() in ('online', 'tba') else r   # no room

    @staticmethod
    def minutes(t):
        h, m, ap = re.fullmatch(r'(\d\d):(\d\d) ([AP]M)', t).groups()
        return (int(h) % 12 + (12 if ap == 'PM' else 0)) * 60 + int(m)

    def meeting(self, days, time, room):
        a, b = time.split('-')
        # each day once (the PDF sometimes repeats them: "T T T T")
        return [sorted({DAY[d] for d in days.split()}), self.minutes(a.strip()), self.minutes(b.strip()), room]

    def build(self, rows):
        P, PI, S, by, last = [], {}, [], {}, None
        self.learn(rows)
        for c in rows:
            cs = [x.strip() for x in c]
            online = 'Online' in cs[10] or 'Online' in cs[9]
            if not cs[0]:
                # a continuation row adds a meeting in the same room as the row above it
                if last is not None and not online:
                    last[12].append(self.meeting(cs[9], cs[10], last[12][-1][3] if last[12] else ''))
                continue
            code = self.code(c[2])
            key = (code, cs[3], cs[7], cs[8])
            s = by.get(key)
            if s is None:
                s = [cs[0] if cs[0] in SCHOOLS else 'Other', self.code(c[1]), code, cs[3], self.title(code, c[4]), cs[5], cs[6], cs[7], cs[8],
                     int(cs[11]), int(cs[12]), [], [], '']
                by[key] = s
                S.append(s)
            for n in self.profs(c[13]):
                if n not in PI:
                    PI[n] = len(P)
                    P.append(n)
                if PI[n] not in s[11]:
                    s[11].append(PI[n])
            if not online:
                s[12].append(self.meeting(cs[9], cs[10], self.room(c[14])))
            last = s
        for s in S:
            # the same meeting listed twice (on two rows) is kept once, with its room when one row has it
            M = {}
            for m in s[12]:
                k = (tuple(m[0]), m[1], m[2])
                if k not in M or not M[k][3]:
                    M[k] = m
            s[12] = list(M.values())
            s[12].sort(key=lambda m: (m[0][0], m[1]))
            s[13] = '' if s[12] else 'Online/Distant'
        return {'p': P, 's': S}


def same_people(a, b):
    """the same professors, however the names are written ("Bigozhin, Ulan" = "Ulan Bigozhin"): the same words"""
    words = lambda L: {w for n in L or [] for w in re.split(r'[\s,]+', str(n).lower()) if w}
    return words(a) == words(b)


def changes(live, data, at):
    """What changed for students since the live data, merged into the live list ("ch"), newest first.
    One entry: [time, code, section, kind, before, after], kind one of
      time  the days or times changed (before/after: meetings [[days], start, end, room])
      room  same times, another room (before/after: room names)
      prof  other professors (before/after: names)
      new   a new section (after: its meetings)
      gone  the section is no longer in the schedule (before: its meetings)
    Seat numbers are not listed: they change all the time. A change that is undone drops out of the list."""
    if not live:
        return []
    def view(s, P):
        # read the same way however an older updater wrote it: days once, each meeting once, "online" = no room
        return {'t': sorted({(tuple(sorted(set(m[0]))), m[1], m[2]) for m in s[12]}),
                'r': sorted({m[3] for m in s[12] if m[3] and m[3].lower() not in ('online', 'tba')}),
                'p': sorted(P[i] for i in s[11]), 'm': s[12]}
    key = lambda s: (s[2], s[3], s[7], s[8])
    old = {key(s): view(s, live['p']) for s in live['s']}
    new = {key(s): view(s, data['p']) for s in data['s']}
    found = []
    for k in new.keys() - old.keys():
        found.append([k[0], k[1], 'new', None, new[k]['m']])
    for k in old.keys() - new.keys():
        found.append([k[0], k[1], 'gone', old[k]['m'], None])
    for k in new.keys() & old.keys():
        a, b = old[k], new[k]
        if a['t'] != b['t']:
            found.append([k[0], k[1], 'time', a['m'], b['m']])
        elif a['r'] != b['r']:
            found.append([k[0], k[1], 'room', ', '.join(a['r']), ', '.join(b['r'])])
        if not same_people(a['p'], b['p']):
            found.append([k[0], k[1], 'prof', a['p'], b['p']])
    cutoff = datetime.datetime.fromisoformat(at.replace('Z', '+00:00')) - datetime.timedelta(days=KEEP_DAYS)
    keep = [c for c in live.get('ch') or []
            if isinstance(c, list) and len(c) == 6 and datetime.datetime.fromisoformat(c[0].replace('Z', '+00:00')) >= cutoff
            and not (c[3] == 'prof' and same_people(c[4], c[5]))]
    if len({(c[0], c[1]) for c in found}) > MAX_RUN_CHANGES:
        log(f'{len(found)} changes at once: the PDF is probably written differently now, so they are not listed for students')
        found = []
    out = []
    for code, sec, kind, before, after in sorted(found, key=lambda c: (c[0], c[1], c[2])):
        # the same thing changed again: one entry from the first "before" to the latest "after"
        prev = next((c for c in keep if c[1] == code and c[2] == sec and c[3] == kind), None)
        if prev:
            keep.remove(prev)
            if kind not in ('new', 'gone'):
                before = prev[4]
            if before == after:
                continue
        # a section that came back (or one that was added and is gone again): both entries drop out
        undo = {'new': 'gone', 'gone': 'new'}.get(kind)
        back = next((c for c in keep if c[1] == code and c[2] == sec and c[3] == undo), None) if undo else None
        if back:
            keep.remove(back)
            if (back[4] if undo == 'gone' else back[5]) == (after if kind == 'new' else before):
                continue
        out.append([at, code, sec, kind, before, after])
    return (out + keep)[:MAX_CHANGES]


def read_copy(where):
    """a semester saved as a site db/ file (TERMS["..."]={...};), from an address or a file"""
    if re.match(r'https?://', where):
        text = http(where, timeout=30)[1].decode('utf-8')
    else:
        text = open(where, encoding='utf-8').read()
    start = text.index('=', text.index('TERMS[')) + 1
    data = json.loads(text[start:text.rindex(';')].strip())
    if not isinstance(data.get('p'), list) or not isinstance(data.get('s'), list):
        raise ValueError('not a semester file')
    return data


def run(term, term_id, api, key, pdf_file=None, dry=False, since=None):
    """one update; returns a short summary, raises UpdateError when nothing was uploaded because of a problem"""
    term, term_id, api = term.strip(), str(term_id).strip(), api.strip().rstrip('/')
    if not term or not term_id or not api or (not key and not dry):
        raise UpdateError('Set TERM_NAME, TERM_ID, API_URL and UPDATE_KEY')

    # the live data: what we compare with, and the spelling of names and titles to keep
    live = None
    try:
        status, body = http(api + '/api/courses', timeout=30)
        live = json.loads(body)
    except urllib.error.HTTPError as e:
        if e.code != 404:
            raise UpdateError(f'Could not read the live data: {e}')
        log('No live data yet: this will be the first upload')
    except Exception as e:
        raise UpdateError(f'Could not read the live data: {e}')
    if live and live.get('term') != term:
        log(f'Live data is for {live.get("term")}; starting {term} fresh')
        live = None

    title, rows = read_rows(get_pdf(term_id, pdf_file))
    if title != term:
        raise UpdateError(f'The PDF is for "{title}", not "{term}": check TERM_ID and TERM_NAME')
    bad = [r for r in rows if not row_ok(r)]
    course_rows = sum(1 for r in rows if r[0].strip())
    log(f'{len(rows)} rows ({course_rows} course rows), {len(bad)} unreadable')
    for r in bad[:10]:
        log('  unreadable:', [x.replace('\n', ' ') for x in r])
    if course_rows < 100:
        raise UpdateError('Too few rows: the PDF looks empty or cut off')
    if len(bad) > MAX_BAD_ROWS * course_rows:
        raise UpdateError('Too many unreadable rows: not updating')
    rows = [r for r in rows if row_ok(r)]

    known_names = live['p'] if live else []
    known_titles = {s[2]: s[4] for s in live['s']} if live else {}
    data = Builder(known_names, known_titles).build(rows)
    log(f'{term}: {len(data["s"])} sections, {len(data["p"])} professors, {len({s[2] for s in data["s"]})} courses')
    if live and len(data['s']) < MIN_KEEP * len(live['s']):
        raise UpdateError(f'Only {len(data["s"])} sections against {len(live["s"])} live: looks broken, not updating')

    core = json.dumps(data, ensure_ascii=False, separators=(',', ':'))
    digest = hashlib.sha256(core.encode()).hexdigest()
    base = None
    if since:
        try:
            base = read_copy(since)
            log(f'Also listing what changed since {since} ({len(base["s"])} sections)')
        except Exception as e:
            raise UpdateError(f'Could not read the copy to compare with ({since}): {e}')
    if live and live.get('hash') == digest and base is None:
        log('No change')
        return 'no change'
    at = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0).isoformat().replace('+00:00', 'Z')
    if base is None:
        ch = changes(live, data, at)
    else:
        # compared with the older copy instead (it includes what changed since the live data), keeping the list
        ch = changes({'p': base['p'], 's': base['s'], 'ch': (live or {}).get('ch') or []}, data, at)
    # term, at and hash first: the Worker reads them from the start of the text; the changes list last
    body = ('{"term":' + json.dumps(term) + ',"at":"' + at + '","hash":"' + digest + '",' + core[1:-1] +
            ',"ch":' + json.dumps(ch, ensure_ascii=False, separators=(',', ':')) + '}')
    summary = 'first upload'
    if live:
        old = {(s[2], s[3]): s for s in live['s']}
        new = {(s[2], s[3]): s for s in data['s']}
        seats = sum(1 for k in new if k in old and new[k][9:11] != old[k][9:11])
        other = sum(1 for k in new if k in old and new[k][:9] + new[k][11:] != old[k][:9] + old[k][11:])
        summary = (f'{len(new.keys() - old.keys())} new sections, {len(old.keys() - new.keys())} removed, '
                   f'{seats} with new seat numbers, {other} with other changes')
        log('Changes:', summary)
        log(f'{sum(1 for c in ch if c[0] == at)} schedule changes listed for students, {len(ch)} in the list')
    if dry:
        log(f'Dry run: {len(body) // 1024} KB, nothing uploaded')
        return 'dry run: ' + summary
    try:
        status, resp = http(api + '/api/update', data=body.encode(), timeout=60,
                            headers={'Authorization': 'Bearer ' + key, 'X-Hash': digest, 'Content-Type': 'application/json'})
    except urllib.error.HTTPError as e:
        raise UpdateError(f'The Worker refused the upload: {e.code} {e.read()[:200]!r}')
    log('Uploaded:', resp.decode()[:200])
    return 'uploaded: ' + summary


if __name__ == '__main__':
    import sys
    try:
        run(os.environ.get('TERM_NAME', ''), os.environ.get('TERM_ID', ''), os.environ.get('API_URL', ''),
            os.environ.get('UPDATE_KEY', ''), os.environ.get('PDF_FILE') or None, os.environ.get('DRY_RUN') == '1',
            os.environ.get('SINCE', '').strip() or None)
    except UpdateError as e:
        sys.exit(str(e))
