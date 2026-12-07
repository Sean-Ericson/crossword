"""nyt_lookup.py - find NYT's id for a puzzle, coping with flaky replies.

Shared by update_puzzles.py and fetch_one.py.

Since December 2026 the v3 calendar endpoint answers a plain-text
"404 page not found" most of the time, and other endpoints now and then do
the same, so json.loads fails on them. The v6 per-date endpoint answers
reliably for every type (daily, mini, midi, bonus), with a JSON 404 when
there's no puzzle that day, so lookups go through it, and any reply that
isn't JSON is retried.
"""
import calendar
import json
import time

CALENDAR_API = (
    'https://www.nytimes.com/svc/crosswords/v3/puzzles.json'
    '?publish_type={ptype}&sort_order=asc&sort_by=print_date'
    '&date_start={start}&date_end={end}'
)
V6_DATE_API = 'https://www.nytimes.com/svc/crosswords/v6/puzzle/{ptype}/{date}.json'


def with_retries(fetch, tries=4):
    """Call fetch() again (after 2, 4, 6 s) while NYT's reply isn't JSON."""
    for attempt in range(tries):
        try:
            return fetch()
        except json.JSONDecodeError:
            if attempt == tries - 1:
                raise
            time.sleep(2 * (attempt + 1))


def get_json(nyt, cookies, url):
    return with_retries(lambda: json.loads(nyt.get_url(cookies, url)))


def find_puzzle_id(nyt, cookies, ptype, date):
    """
    -> (NYT's internal puzzle id, its print date), or (None, None).

    Bonus puzzles are monthly and normally dated the 1st. If there's
    nothing on the day asked for, the whole month is searched through the
    v3 calendar (which may still fail, after retries).
    """
    data = get_json(nyt, cookies, V6_DATE_API.format(ptype=ptype, date=date))
    if data.get('body') and data.get('id'):
        return data['id'], data.get('publicationDate') or date
    if ptype != 'bonus':
        return None, None

    year, month = int(date[:4]), int(date[5:7])
    last_day = calendar.monthrange(year, month)[1]
    listing = get_json(
        nyt,
        cookies,
        CALENDAR_API.format(
            ptype=ptype,
            start=f'{year:04d}-{month:02d}-01',
            end=f'{year:04d}-{month:02d}-{last_day:02d}',
        ),
    )
    for entry in listing.get('results') or []:
        if entry.get('format_type') == 'Normal':  # skip PDF-only specials
            return entry.get('puzzle_id'), entry.get('print_date')
    return None, None


def get_puzzle(nyt, cookies, puzzle_id):
    """nytxw_puz's get_puzzle_from_id, retried when the reply isn't JSON."""
    return with_retries(lambda: nyt.get_puzzle_from_id(cookies, puzzle_id))
