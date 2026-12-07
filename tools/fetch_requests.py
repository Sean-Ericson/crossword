#!/usr/bin/env python3
"""fetch_requests.py - serve on-demand puzzle requests.

Browsers can't download from NYT themselves (no CORS, and the session
cookies are same-site), so the site queues requests as
`requests/<puzzle-id>.json` in the private data repo. This script - run
every minute or so on the machine that has the NYT login - picks them up,
downloads the puzzles, commits them to the site repo, and marks each
request done / missing / error so the waiting browser can react.

Usage:
    python tools/fetch_requests.py [browser] [options]

    browser        Cookie source, default "Firefox".
    --data-repo    owner/name of the private data repo. Defaults to what
                   js/config.js has.
    --limit N      Most requests to serve per run (default 25), so a stuck
                   page or an impatient clicker can't turn into a scrape.
    --nytxw PATH   Path to the nytxw_puz checkout (default: ../nytxw_puz)
    --no-git       Download and update requests, but don't commit or push.
    --once         Alias for the default behaviour; kept for clarity.
    --mirror DIR   Also copy in any puzzle that DIR (another checkout's
                   puzzles/ folder) has and this one doesn't, then commit
                   and push them. While this site stands in for the
                   self-hosted one, that picks up its server's nightly
                   downloads. When watching, it runs every --mirror-every
                   seconds (default 600).
    --new          Also download the last week's daily/mini/midi puzzles
                   the archive lacks (and tomorrow's after 6 p.m. Eastern),
                   then commit and push them. When watching this happens
                   every --new-every seconds (default 1800, 0 = never), so
                   the archive stays current with no server running.

Needs the `gh` CLI authenticated (it is what talks to the private repo).
"""
import argparse
import base64
import calendar
import datetime
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import time

from nyt_clues import attach_formatted_clues

HERE = os.path.dirname(os.path.abspath(__file__))
SITE = os.path.dirname(HERE)
PUZZLES_DIR = os.path.join(SITE, 'puzzles')
IMAGES_DIR = os.path.join(PUZZLES_DIR, 'images')

# Mirrors js/util.js parsePuzzleId and js/config.js ARCHIVE_START.
TYPED_RE = re.compile(r'^(mini|midi|bonus)-(\d{4}-\d{2}-\d{2})$')
DATE_RE = re.compile(r'^\d{4}-\d{2}-\d{2}$')
PREFIX = {'daily': '', 'mini': 'mini-', 'midi': 'midi-', 'bonus': 'bonus-'}

# Only used to search a month for a bonus puzzle; see find_puzzle_id.
CALENDAR_API = (
    'https://www.nytimes.com/svc/crosswords/v3/puzzles.json'
    '?publish_type={ptype}&sort_order=asc&sort_by=print_date'
    '&date_start={start}&date_end={end}'
)
V6_DATE_API = 'https://www.nytimes.com/svc/crosswords/v6/puzzle/{ptype}/{date}.json'


def classify(puzzle_id):
    if DATE_RE.match(puzzle_id):
        return 'daily', puzzle_id
    m = TYPED_RE.match(puzzle_id)
    return (m.group(1), m.group(2)) if m else (None, None)


def now_iso():
    return (
        datetime.datetime.now(datetime.timezone.utc)
        .isoformat(timespec='milliseconds')
        .replace('+00:00', 'Z')
    )


# Scheduled tasks don't necessarily inherit the interactive PATH - gh in
# particular is often only on the user's. Resolve the executables once, by
# hand, so a missing PATH entry is a clear message instead of a
# FileNotFoundError on every poll.
EXE_CANDIDATES = {
    'gh': [
        r'C:\Program Files\GitHub CLI\gh.exe',
        r'C:\Program Files (x86)\GitHub CLI\gh.exe',
        os.path.expandvars(r'%LOCALAPPDATA%\Microsoft\WinGet\Links\gh.exe'),
        os.path.expandvars(r'%LOCALAPPDATA%\GitHubCLI\gh.exe'),
    ],
    'git': [
        r'C:\Program Files\Git\cmd\git.exe',
        r'C:\Program Files (x86)\Git\cmd\git.exe',
    ],
}
TOOLS = {}


def find_exe(name):
    """-> absolute path to `name`, or None. Env override: XWORD_GH / XWORD_GIT."""
    override = os.environ.get(f'XWORD_{name.upper()}')
    if override and os.path.isfile(override):
        return override
    found = shutil.which(name)
    if found:
        return found
    for candidate in EXE_CANDIDATES.get(name, []):
        if os.path.isfile(candidate):
            return candidate
    return None


def resolve_tools(need_git=True):
    """Work out how to reach the GitHub API, and find git for the archive."""
    TOOLS['token'] = find_token()
    if not TOOLS['token']:
        gh = find_exe('gh')
        if not gh:
            suggested = (
                TOKEN_FILES[0] if TOKEN_FILES else os.path.join(SITE, '.github_token')
            )
            sys.exit(
                "Can't reach GitHub: no token and no gh.exe.\n"
                'Fix either way:\n'
                '  (a) Give it a token - the same fine-grained token the site\n'
                '      uses for the data repo works. Save it as\n'
                f'      {suggested}\n'
                '      (that path is gitignored), or set XWORD_GITHUB_TOKEN.\n'
                '  (b) Install the GitHub CLI and sign in:\n'
                '      winget install GitHub.cli  &&  gh auth login\n'
                '      If it is installed but not on this process\'s PATH,\n'
                '      set XWORD_GH to the full path of gh.exe.'
            )
        TOOLS['gh'] = gh

    if need_git:
        git = find_exe('git')
        if not git:
            sys.exit(
                "Can't find git.exe - needed to commit fetched puzzles. "
                'Install Git, or set XWORD_GIT to its full path '
                r'(e.g. setx XWORD_GIT "C:\Program Files\Git\cmd\git.exe").'
            )
        TOOLS['git'] = git


TOKEN_FILES = [
    os.path.join(SITE, '.github_token'),
    os.path.expanduser('~/.crossword_github_token'),
]


def find_token():
    """A GitHub token for the data repo: env var, then file, then gh."""
    env = os.environ.get('XWORD_GITHUB_TOKEN')
    if env and env.strip():
        return env.strip()
    for path in TOKEN_FILES:
        try:
            with open(path, encoding='utf-8') as f:
                token = f.read().strip()
            if token:
                return token
        except OSError:
            continue
    gh = find_exe('gh')
    if gh:
        result = subprocess.run(
            [gh, 'auth', 'token'], capture_output=True, text=True, encoding='utf-8'
        )
        if result.returncode == 0 and result.stdout.strip():
            return result.stdout.strip()
    return None


def ssl_context():
    """
    certifi's CA bundle when it's installed. Python only sees the root
    certificates Windows has already downloaded, which can leave out
    GitHub's, and then every call fails certificate verification.
    """
    try:
        import certifi  # noqa: PLC0415 - optional
    except ImportError:
        return None
    return ssl.create_default_context(cafile=certifi.where())


# GETs are conditional: a 304 doesn't count against the API rate limit
# (shared with everyone using the site's token), and the watcher re-reads
# the queue every few seconds. url -> (ETag, parsed body)
_ETAGS = {}


def gh_api(path, method='GET', payload=None, repo=None):
    """
    Call the GitHub contents API. Uses a token directly when one is
    configured (no external tools needed); otherwise shells out to gh.
    """
    token = TOOLS.get('token')
    if token:
        import urllib.error  # noqa: PLC0415 - only needed on this path
        import urllib.request

        url = f'https://api.github.com/repos/{repo}/{path}'
        headers = {
            'Authorization': f'Bearer {token}',
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': '2022-11-28',
            'Content-Type': 'application/json',
            'User-Agent': 'crossword-site-fetcher',
        }
        cached = _ETAGS.get(url) if method == 'GET' else None
        if cached:
            headers['If-None-Match'] = cached[0]
        request = urllib.request.Request(
            url,
            method=method,
            data=json.dumps(payload).encode('utf-8') if payload is not None else None,
            headers=headers,
        )
        if 'ssl' not in TOOLS:
            TOOLS['ssl'] = ssl_context()
        try:
            with urllib.request.urlopen(request, timeout=30, context=TOOLS['ssl']) as response:
                body = response.read().decode('utf-8')
                etag = response.headers.get('ETag')
            result = json.loads(body) if body.strip() else None
            if method == 'GET' and etag:
                _ETAGS[url] = (etag, result)
            return result
        except urllib.error.HTTPError as exc:
            if exc.code == 304 and cached:
                return cached[1]
            if exc.code == 404:
                return None
            detail = exc.read().decode('utf-8', 'replace')[:200]
            raise RuntimeError(f'GitHub {method} {path} -> {exc.code}: {detail}') from exc

    cmd = [TOOLS.get('gh', 'gh'), 'api', f'repos/{repo}/{path}', '-X', method]
    if payload is not None:
        cmd += ['--input', '-']
    result = subprocess.run(
        cmd,
        input=json.dumps(payload) if payload is not None else None,
        capture_output=True,
        text=True,
        encoding='utf-8',
    )
    if result.returncode != 0:
        stderr = result.stderr or ''
        if '404' in stderr or 'Not Found' in stderr:
            return None
        raise RuntimeError(f'gh api {path} failed: {stderr.strip()[:200]}')
    return json.loads(result.stdout) if result.stdout.strip() else None


def default_data_repo():
    """Read the data repo out of js/config.js so there's one source."""
    try:
        with open(os.path.join(SITE, 'js', 'config.js'), encoding='utf-8') as f:
            text = f.read()
        owner = re.search(r"owner:\s*'([^']*)'", text)
        repo = re.search(r"repo:\s*'([^']*)'", text)
        if owner and repo and owner.group(1):
            return f'{owner.group(1)}/{repo.group(1)}'
    except OSError:
        pass
    return None


def run(cmd, **kwargs):
    if cmd and cmd[0] == 'git':
        cmd = [TOOLS.get('git', 'git'), *cmd[1:]]
    print('+ ' + ' '.join(cmd))
    return subprocess.run(cmd, cwd=SITE, check=True, **kwargs)


def with_retries(fetch, tries=4):
    """
    Call fetch() until it stops failing to parse. Since December 2026 some
    of NYT's servers answer a plain-text "404 page not found" where JSON
    belongs (nearly always on the v3 calendar, now and then elsewhere), and
    json.loads chokes on it.
    """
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
    -> (NYT's internal puzzle id, its actual print date), or (None, None).

    Asks the v6 per-date endpoint, which answers reliably for every type
    (a JSON 404 when there's no puzzle that day). Bonus puzzles are monthly
    and normally dated the 1st; failing that, search the month through the
    v3 calendar, which mostly 404s now.
    """
    data = get_json(nyt, cookies, V6_DATE_API.format(ptype=ptype, date=date))
    if data.get('body'):
        return data.get('id'), data.get('publicationDate') or date
    if ptype != 'bonus':
        return None, None

    year, month = int(date[:4]), int(date[5:7])
    last_day = calendar.monthrange(year, month)[1]
    start = f'{year:04d}-{month:02d}-01'
    end = f'{year:04d}-{month:02d}-{last_day:02d}'
    listing = get_json(
        nyt, cookies, CALENDAR_API.format(ptype=ptype, start=start, end=end)
    )
    for entry in listing.get('results') or []:
        if entry.get('format_type') != 'Normal':
            continue
        if ptype == 'bonus' or entry.get('print_date') == date:
            return entry.get('puzzle_id'), entry.get('print_date')
    return None, None


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument('browser', nargs='?', default='Firefox')
    parser.add_argument('--data-repo', default=default_data_repo())
    parser.add_argument('--limit', type=int, default=25)
    parser.add_argument(
        '--nytxw', default=os.path.join(os.path.dirname(SITE), 'nytxw_puz')
    )
    parser.add_argument('--no-git', action='store_true')
    parser.add_argument('--once', action='store_true')
    parser.add_argument(
        '--keep-days',
        type=int,
        default=3,
        help='delete served requests older than this many days (0 = never)',
    )
    parser.add_argument(
        '--watch',
        action='store_true',
        help='keep running, polling every --interval seconds',
    )
    parser.add_argument('--interval', type=float, default=5.0)
    parser.add_argument('--mirror', metavar='DIR')
    parser.add_argument('--mirror-every', type=float, default=600.0)
    parser.add_argument(
        '--new-every',
        type=float,
        default=1800.0,
        help='when watching, download new daily/mini/midi puzzles this often '
        '(seconds; 0 = never)',
    )
    parser.add_argument(
        '--new', action='store_true', help='download new puzzles once, then exit'
    )
    args = parser.parse_args()

    if not args.data_repo:
        sys.exit('No data repo configured - pass --data-repo owner/name')
    if args.mirror and not os.path.isdir(args.mirror):
        sys.exit(f'--mirror: no such folder {args.mirror}')

    resolve_tools(need_git=not args.no_git)

    if not args.watch:
        rc = serve_once(args, quiet=False)
        if args.mirror:
            mirror_once(args)
        if args.new:
            print(f'Downloaded {fetch_new(args)} new puzzle(s).')
        return rc

    print(
        f'Watching {args.data_repo} for puzzle requests '
        f'(every {args.interval:g}s). Ctrl+C to stop.'
    )
    if args.mirror:
        print(
            f'Mirroring puzzles from {os.path.abspath(args.mirror)} '
            f'(every {args.mirror_every:g}s).'
        )
    if args.new_every:
        print(f'Downloading new puzzles every {args.new_every:g}s.')
    last_heartbeat = 0.0
    last_mirror = 0.0
    last_new = 0.0
    last_error, repeats = None, 0
    while True:
        if args.new_every and time.time() - last_new >= args.new_every:
            last_new = time.time()
            try:
                fetch_new(args)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - retried next time round
                print(
                    f'new-puzzle check failed: {type(exc).__name__}: {exc}'[:200],
                    file=sys.stderr,
                    flush=True,
                )
        if args.mirror and time.time() - last_mirror >= args.mirror_every:
            last_mirror = time.time()
            try:
                mirror_once(args)
            except KeyboardInterrupt:
                raise
            except Exception as exc:  # noqa: BLE001 - retried next time round
                print(
                    f'mirror failed: {type(exc).__name__}: {exc}'[:200],
                    file=sys.stderr,
                    flush=True,
                )
        try:
            serve_once(args, quiet=True)
            last_error, repeats = None, 0
        except KeyboardInterrupt:
            raise
        except Exception as exc:  # noqa: BLE001 - a bad poll shouldn't stop the loop
            detail = f'{type(exc).__name__}: {exc}'[:200]
            # Don't fill the log with the same failure every few seconds.
            if detail == last_error:
                repeats += 1
                if repeats in (10, 100) or repeats % 1000 == 0:
                    print(f'  (still failing, {repeats} times)', file=sys.stderr, flush=True)
            else:
                print(f'poll failed: {detail}', file=sys.stderr, flush=True)
                last_error, repeats = detail, 1
        # Occasional proof of life, so a silent log doesn't look like a crash.
        if time.time() - last_heartbeat > 3600:
            print(f'[{now_iso()}] watching...', flush=True)
            last_heartbeat = time.time()
        try:
            time.sleep(args.interval)
        except KeyboardInterrupt:
            raise


# Loaded once and reused across watch passes.
_NYT = {'module': None, 'cookies': None, 'loaded_at': 0.0}
COOKIE_TTL = 30 * 60  # re-read the browser's cookies this often


def load_nyt(args):
    if _NYT['module'] is None:
        nytxw = os.path.abspath(args.nytxw)
        if not os.path.isfile(os.path.join(nytxw, 'nyt.py')):
            sys.exit(f"Can't find nytxw_puz at {nytxw} - pass --nytxw PATH")
        sys.path.insert(0, nytxw)
        import nyt  # noqa: PLC0415 - deliberately late, needs sys.path first

        _NYT['module'] = nyt
    if time.time() - _NYT['loaded_at'] > COOKIE_TTL:
        # Picks up a fresh NYT login without restarting the watcher.
        _NYT['cookies'] = _NYT['module'].load_cookies(args.browser)
        _NYT['loaded_at'] = time.time()
    return _NYT['module'], _NYT['cookies']


def serve_once(args, quiet=False):
    """One pass over the request queue. -> exit code."""
    listing = gh_api('contents/requests', repo=args.data_repo)
    if not listing:
        if not quiet:
            print('No pending requests.')
        return 0

    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(days=args.keep_days)
    ).isoformat()

    pending, stale = [], []
    for entry in listing:
        if entry.get('type') != 'file' or not entry['name'].endswith('.json'):
            continue
        record = gh_api(f'contents/requests/{entry["name"]}', repo=args.data_repo)
        if not record:
            continue
        body = json.loads(base64.b64decode(record['content']).decode('utf-8'))
        if body.get('status') == 'pending':
            pending.append((entry['name'], record['sha'], body))
        elif args.keep_days and (body.get('updated_at') or '') < cutoff:
            stale.append((entry['name'], record['sha']))

    # Served requests are only a mailbox between the browser and here;
    # sweep them once nobody could still be waiting on the answer.
    for name, sha in stale:
        gh_api(
            f'contents/requests/{name}',
            method='DELETE',
            payload={'message': f'clean up served request {name}', 'sha': sha},
            repo=args.data_repo,
        )
    if stale:
        print(f'Cleaned up {len(stale)} served request(s).')

    if not pending:
        if not quiet:
            print(f'{len(listing)} request file(s), none pending.')
        return 0

    pending.sort(key=lambda item: item[2].get('requested_at') or '')
    if len(pending) > args.limit:
        print(f'{len(pending)} pending; serving the oldest {args.limit} this run.')
        pending = pending[: args.limit]

    nyt, cookies = load_nyt(args)

    downloaded, outcomes = [], []
    for name, sha, body in pending:
        puzzle_id = body.get('id') or name[:-5]
        ptype, date = classify(puzzle_id)
        status, message, blob = 'error', None, None

        path = None
        if not ptype:
            message = f'"{puzzle_id}" is not a puzzle id this can fetch.'
        else:
            try:
                status, message, path, new = download(nyt, cookies, ptype, date)
                if new:
                    downloaded.append(os.path.basename(path))
            except Exception as exc:  # noqa: BLE001 - report, don't crash
                message = f'{type(exc).__name__}: {exc}'[:200]
                print(f'  ERROR {puzzle_id}: {message}', file=sys.stderr)
            # Hand the bytes back through the request itself so the browser
            # can start playing immediately, instead of waiting ~40s for
            # GitHub Pages to publish the committed copy.
            if status == 'done' and path and os.path.isfile(path):
                try:
                    with open(path, 'rb') as f:
                        blob = base64.b64encode(f.read()).decode('ascii')
                except OSError:
                    blob = None

        outcomes.append((name, sha, body, status, message, blob))

    # Answer the waiting browsers first - delivery no longer depends on the
    # commit, so there's no reason to make anyone wait for git.
    for name, sha, body, status, message, blob in outcomes:
        body.update(status=status, message=message, updated_at=now_iso())
        if blob:
            body['content'] = blob
        gh_api(
            f'contents/requests/{name}',
            method='PUT',
            payload={
                'message': f'fetch {body.get("id", name)}: {status}',
                'content': base64.b64encode(
                    json.dumps(body, indent=1).encode('utf-8')
                ).decode('ascii'),
                'sha': sha,
            },
            repo=args.data_repo,
        )

    # Then archive them properly, so they're served from the site from now on.
    if downloaded and not args.no_git:
        label = downloaded[0] if len(downloaded) == 1 else f'{len(downloaded)} puzzles'
        commit_puzzles(f'Fetch on demand: {label}')

    served = ', '.join(f'{s}={sum(1 for o in outcomes if o[3] == s)}' for s in
                       ('done', 'missing', 'error'))
    print(f'Served {len(outcomes)} request(s): {served}')
    return 0


def download(nyt, cookies, ptype, date):
    """
    Put one puzzle in the archive.
    -> (status 'done'/'missing', message, path or None, newly downloaded?)
    """
    path = os.path.join(PUZZLES_DIR, f'{PREFIX[ptype]}{date}.puz')
    if os.path.isfile(path):
        return 'done', 'Already in the archive.', path, False
    nyt_id, actual_date = find_puzzle_id(nyt, cookies, ptype, date)
    if nyt_id is None:
        when = date[:7] if ptype == 'bonus' else date
        return 'missing', f'NYT has no {ptype} puzzle for {when}.', None, False
    # A monthly bonus may not fall on the 1st; archive it under the date it
    # actually ran.
    if actual_date and actual_date != date:
        path = os.path.join(PUZZLES_DIR, f'{PREFIX[ptype]}{actual_date}.puz')
        if os.path.isfile(path):
            return 'done', 'Already in the archive.', path, False
    data = with_retries(lambda: nyt.get_puzzle_from_id(cookies, nyt_id))
    built = nyt.data_to_puz(data)
    attach_formatted_clues(
        built,
        data,
        puzzle_id=os.path.splitext(os.path.basename(path))[0],
        images_dir=IMAGES_DIR,
    )
    built.save(path)
    print(f'  downloaded {os.path.basename(path)}', flush=True)
    time.sleep(1.0)  # be gentle with the website
    return 'done', None, path, True


def eastern_now():
    """New York wall-clock time (US DST rules), without needing tzdata."""
    utc = datetime.datetime.now(datetime.timezone.utc)

    def sunday(month, nth):
        first = datetime.date(utc.year, month, 1)
        return first + datetime.timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))

    utc_at = lambda day, hour: datetime.datetime.combine(  # noqa: E731
        day, datetime.time(hour), datetime.timezone.utc
    )
    # 2 a.m. local: 07:00 UTC on the second Sunday of March, 06:00 UTC on
    # the first Sunday of November
    summer = utc_at(sunday(3, 2), 7) <= utc < utc_at(sunday(11, 1), 6)
    return utc + datetime.timedelta(hours=-4 if summer else -5)


NEW_TYPES = ('daily', 'mini', 'midi')
_NOT_FOUND = set()  # (type, date) of past days NYT had nothing for


def fetch_new(args, days_back=7):
    """
    Download any recent daily/mini/midi the archive lacks: the last week,
    and tomorrow's once NYT may have published it (from 6 p.m. Eastern;
    weekdays it's 10 p.m., and until then it's a cheap JSON 404). This is
    what keeps the archive current when no server is running the nightly
    update. -> puzzles downloaded.
    """
    now = eastern_now()
    today = now.date()
    dates = [today - datetime.timedelta(days=n) for n in range(days_back, -1, -1)]
    if now.hour >= 18:
        dates.append(today + datetime.timedelta(days=1))
    wanted = [
        (ptype, day.isoformat())
        for day in dates
        for ptype in NEW_TYPES
        if not os.path.isfile(
            os.path.join(PUZZLES_DIR, f'{PREFIX[ptype]}{day.isoformat()}.puz')
        )
        and (ptype, day.isoformat()) not in _NOT_FOUND
    ]
    if not wanted:
        return 0

    nyt, cookies = load_nyt(args)
    downloaded = []
    for ptype, date in wanted:
        status, _, path, new = download(nyt, cookies, ptype, date)
        if new:
            downloaded.append(os.path.basename(path))
        elif status == 'missing' and date < today.isoformat():
            _NOT_FOUND.add((ptype, date))
    if downloaded and not args.no_git:
        label = downloaded[0] if len(downloaded) == 1 else f'{len(downloaded)} puzzles'
        commit_puzzles(f'New puzzles: {label}')
    return len(downloaded)


def commit_puzzles(message):
    """Rebuild the index, then commit puzzles/ and push it."""
    try:
        run(['git', 'pull', '--rebase', '--autostash'])
    except subprocess.CalledProcessError:
        print('WARNING: git pull failed - the push may be rejected')
    run([sys.executable, os.path.join(HERE, 'build_index.py')])
    run(['git', 'add', 'puzzles'])
    run(['git', 'commit', '-m', message])
    run(['git', 'push'])


def mirror_once(args):
    """
    Copy in the puzzles (and their clue images) that args.mirror has and
    this archive lacks, then commit and push them. -> puzzles copied.
    """
    source = os.path.abspath(args.mirror)
    settled = time.time() - 60  # leave files that may still be being written
    copied, images = [], 0
    for name in sorted(os.listdir(source)):
        src = os.path.join(source, name)
        if (
            name.endswith('.puz')
            and not os.path.exists(os.path.join(PUZZLES_DIR, name))
            and os.path.getmtime(src) < settled
        ):
            shutil.copy2(src, PUZZLES_DIR)
            copied.append(name)
    source_images = os.path.join(source, 'images')
    if os.path.isdir(source_images):
        for name in sorted(os.listdir(source_images)):
            src = os.path.join(source_images, name)
            if os.path.isdir(src) and not os.path.exists(os.path.join(IMAGES_DIR, name)):
                shutil.copytree(src, os.path.join(IMAGES_DIR, name))
                images += 1

    if copied or images:
        print(
            f'[{now_iso()}] mirrored {len(copied)} puzzle(s) and {images} '
            f'image folder(s) from {source}',
            flush=True,
        )
        if not args.no_git:
            label = (
                copied[0] if len(copied) == 1
                else f'{len(copied)} puzzles' if copied
                else 'clue images'
            )
            commit_puzzles(f'Mirror from the server: {label}')
    elif not args.no_git:
        # A push that failed (say the network was down) goes out next time.
        # (Not through run(), which would log this check every few minutes.)
        ahead = subprocess.run(
            [TOOLS.get('git', 'git'), 'rev-list', '--count', '@{upstream}..HEAD'],
            cwd=SITE,
            capture_output=True,
            text=True,
        ).stdout.strip()
        if ahead not in ('', '0'):
            run(['git', 'push'])
    return len(copied)


if __name__ == '__main__':
    sys.exit(main())
