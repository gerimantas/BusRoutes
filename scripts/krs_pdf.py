"""
Reads the route 106 timetable PDFs that Kauno rajono savivaldybė publishes on krs.lt.

The municipality publishes one PDF per day type, each named with the date it takes
effect: internetas-106-dd-nuo-2026-10-01.pdf (workdays), -š- (Saturday), -s-
(Sunday), -šs- (both weekend days). Older PDFs stay on the page next to newer ones,
so the one in force on a date is the newest whose start date has passed.

The PDFs list local route 106 trips only; intercity trips are not in them.

Each PDF holds two tables, one per direction. Every table has a "Kauno autobusų
stotis" row and a "Juragiai" row with one time per trip. Column for column, the
stop with the earlier time is where that trip departs from. The weekend PDF prints
both tables side by side on one line, which the same rule handles.

krs.lt drops connections from outside Lithuania, so a GitHub runner cannot reach
it. fetch() then goes through the firecrawl API from a Lithuanian IP and takes the
original bytes (rawBase64), not firecrawl's own PDF parse, which shifts stop rows.
"""

import base64
import datetime as dt
import io
import json
import os
import re
import urllib.parse
import urllib.request

PAGE = 'https://www.krs.lt/gyventojams/viesasis-transportas/priemiestiniai-autobusu-marsrutai/'

# PDF day type -> the check labels it covers (WD, SAT, SUN as in check_schedule.py)
KINDS = {'dd': ('WD',), 'š': ('SAT',), 's': ('SUN',), 'šs': ('SAT', 'SUN')}

HREF = re.compile(r'href="([^"]*\.pdf)"', re.I)
# Any PDF whose file name carries the number 106 is taken to be about this route.
ROUTE = re.compile(r'(?<!\d)106(?!\d)')
# The prefix varies across the page (internetas-, intenetas-, internetas, none), so
# only "106-<day type>-nuo-<date>.pdf" is required. Season words (vasara, žiema),
# letter variants (106-a) and anything else do not match: see unrecognised().
NAME = re.compile(r'(?<!\d)106-(dd|šs|š|s)-nuo-(\d{4})-(\d{2})-(\d{2})\.pdf$', re.I)
# A road map of a detour, no times in it: 106-transporto-schema-nuo-2026-11-11.pdf
MAP = re.compile(r'(?<!\d)106-transporto-schema-nuo-', re.I)
CLOCK = re.compile(r'\b\d{2}:\d{2}\b')

KAUNAS_ROW = 'Kauno autobusų stotis'
JURAGIAI_ROW = 'Juragiai'


FIRECRAWL = 'https://api.firecrawl.dev/v2/scrape'

# Cleared after the first direct fetch fails: every later fetch in the run then
# goes through firecrawl instead of waiting out another timeout.
_direct = True


def quote_url(url):
    """Return url with non-ASCII characters in the path percent-encoded."""
    parts = urllib.parse.urlsplit(url)
    return parts._replace(path=urllib.parse.quote(urllib.parse.unquote(parts.path))).geturl()


def fetch_direct(url):
    """Return the bytes at url, fetched from this machine."""
    req = urllib.request.Request(quote_url(url),
                                 headers={'User-Agent': 'BusRoutes schedule watch'})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read()


def fetch_firecrawl(url):
    """Return the bytes at url, fetched by firecrawl from a Lithuanian IP.

    Raises RuntimeError, not OSError: krs.lt being out of reach from here is
    expected, but firecrawl failing too means the check did not run.
    """
    body = json.dumps({'url': quote_url(url), 'formats': ['rawBase64'], 'parsers': [],
                       'location': {'country': 'LT'}, 'timeout': 120000}).encode()
    req = urllib.request.Request(FIRECRAWL, data=body, headers={
        'Authorization': 'Bearer ' + os.environ['FIRECRAWL_API_KEY'],
        'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            data = json.load(resp).get('data') or {}
    except (OSError, ValueError) as exc:
        raise RuntimeError(f'firecrawl could not fetch {url}: {exc}') from exc
    status = (data.get('metadata') or {}).get('statusCode')
    if status != 200 or not data.get('rawBase64'):
        raise RuntimeError(f'firecrawl got HTTP {status} for {url}')
    return base64.b64decode(data['rawBase64'])


def fetch(url):
    """Return the bytes at url: directly, or through firecrawl once direct fails.

    Without FIRECRAWL_API_KEY the direct error is raised as it is.
    """
    global _direct
    if _direct:
        try:
            return fetch_direct(url)
        except OSError:
            if not os.environ.get('FIRECRAWL_API_KEY'):
                raise
            _direct = False
    return fetch_firecrawl(url)


def route_links(html):
    """Return the unquoted path of every route 106 PDF linked from the page, once each."""
    out = []
    for href in HREF.findall(html):
        path = urllib.parse.unquote(href)
        if ROUTE.search(path.rsplit('/', 1)[-1]) and path not in out:
            out.append(path)
    return out


def unrecognised(html):
    """Return the file names of route 106 PDFs whose name NAME cannot read.

    Such a PDF may be the new timetable under a new naming style; skipping it would
    keep comparing the app with the old PDF and report all-clear. Detour maps (MAP)
    are left out.
    """
    names = [path.rsplit('/', 1)[-1] for path in route_links(html)]
    return [n for n in names if not NAME.search(n) and not MAP.search(n)]


def list_pdfs(html):
    """Return [{kind, start, url}] for every route 106 PDF whose name NAME reads."""
    out = []
    for path in route_links(html):
        m = NAME.search(path.rsplit('/', 1)[-1])
        if not m:
            continue
        y, mo, d = (int(x) for x in m.group(2, 3, 4))
        out.append(dict(kind=m.group(1).lower(), start=dt.date(y, mo, d),
                        url=urllib.parse.urljoin(PAGE, path)))
    return out


def pdf_for(pdfs, label, date):
    """Return the PDF in force for a WD/SAT/SUN date, or None if none has started."""
    started = [p for p in pdfs if label in KINDS[p['kind']] and p['start'] <= date]
    return max(started, key=lambda p: p['start']) if started else None


def parse_text(text):
    """Return {'kaunas-juragiai': [departures], 'juragiai-kaunas': [departures]}.

    Raises ValueError when the two stop rows do not pair up — a layout this code
    does not understand must fail the check, not pass it with half the trips.
    """
    rows = {KAUNAS_ROW: [], JURAGIAI_ROW: []}
    for line in text.splitlines():
        times = CLOCK.findall(line)
        label = ' '.join(CLOCK.sub(' ', line).split())
        if times and label in rows:
            rows[label].append(times)

    kaunas, juragiai = rows[KAUNAS_ROW], rows[JURAGIAI_ROW]
    if not kaunas or len(kaunas) != len(juragiai):
        raise ValueError(f'expected paired stop rows, got {len(kaunas)} Kaunas '
                         f'and {len(juragiai)} Juragiai')

    out = {'kaunas-juragiai': [], 'juragiai-kaunas': []}
    for k_row, j_row in zip(kaunas, juragiai):
        if len(k_row) != len(j_row):
            raise ValueError(f'row lengths differ: {k_row} vs {j_row}')
        for k, j in zip(k_row, j_row):
            if k < j:
                out['kaunas-juragiai'].append(k)
            else:
                out['juragiai-kaunas'].append(j)
    return {direction: sorted(times) for direction, times in out.items()}


def read_pdf(data):
    """Return parse_text() of a PDF given as bytes."""
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    text = '\n'.join(p.extract_text(extraction_mode='layout') for p in reader.pages)
    return parse_text(text)
