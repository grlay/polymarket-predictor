"""Collector watchdog: cheap checks, and a push message only when something needs attention (R24).

    python -m scripts.notify_status                 # dry run: prints what it found and what it WOULD send; changes nothing
    python -m scripts.notify_status --send          # same, and pushes to ntfy.sh (topic read from a file kept off the repo)

Why a second tool next to collector_status: collector_status scans the whole price table and walks every file under
data/, which now takes minutes. This one reads collector_history.jsonl plus indexed per-market lookups (seconds), so it
can run every few hours from cron. It watches the failure modes that actually happened: a profile that stopped
(STALE/NEVER), a profile failing repeatedly while still "running" (discovery HTTP 406 for 18 days, resolutions
KeyError), no new market for days, outcomes missing long after a deadline, and the disk filling.

Messages: NEW problem -> sent at once; unchanged problem -> repeated every REMIND_HOURS; cleared -> one RECOVERED line;
all OK -> one short heartbeat every --heartbeat-hours (silence from the VM then means the VM or cron itself is down).
State lives in <artifact_dir>/notify_state.json; a dry run never touches it. Exit code 0 = nothing wrong, 2 = problems,
3 = a push failed (it is retried at the next run).
"""
import argparse
import json
import re
import shutil
import sqlite3
import urllib.request
from pathlib import Path

from scripts.collector_status import profile_report, read_history
from scripts.run_collect import unhealthy
from src.common import load_config, utcnow

WATCHED = ('quotes', 'rss', 'discovery', 'resolutions')  # gdelt is defined but not scheduled: never alert on it
BAD_STREAK = 3          # this many consecutive unhealthy runs of one profile
NEW_MARKET_DAYS = 3     # no market first seen for this long
LABEL_LAG_HOURS = 48    # a market this long past its deadline with no final outcome
MIN_FREE_GB = 3.0
MIN_DAYS_LEFT = 14
REMIND_HOURS = 24
SAMPLE_EVERY_SECONDS = 6 * 3600
SAMPLE_KEEP_DAYS = 30
DEFAULT_TOPIC_FILE = '~/.config/hx2605_ntfy_topic'


ROUTINE = re.compile(r'^ValueError: \d+ stored; (\d+) problem\(s\)')


def quarantined_count(run):
    """Markets the resolutions job quarantined in this run, but only if EVERY failure is the routine
    'N stored; K problem(s)' kind (non-binary markets, unusable records). Anything else, or a truncated
    sample, returns None: it is not routine and is never silenced."""
    failures = run.get('sample_failures') or []
    if not failures or len(failures) < sum(run.get('failed', {}).values()):
        return None
    total = 0
    for failure in failures:
        match = ROUTINE.match(failure.get('error', ''))
        if not match:
            return None
        total += int(match.group(1))
    return total


def profile_problems(runs, now, ack=None):
    """ack: {'resolution_problems': N} = the number of quarantined markets already reviewed and accepted."""
    ack = ack or {}
    accepted = ack.get('resolution_problems') or 0
    found = []
    for profile in WATCHED:
        report = profile_report(profile, runs, now)
        if report['status'] != 'OK':
            age = '' if report['age_minutes'] is None else f", last run {report['age_minutes']} min ago"
            found.append((f'profile:{profile}', f"{profile} is {report['status']}{age}"))
        mine = sorted((r for r in runs if r.get('profile') == profile), key=lambda r: r['started_at'])[-BAD_STREAK:]

        def bad(run_):
            if not unhealthy(run_, profile):
                return False
            if profile == 'resolutions':
                count = quarantined_count(run_)
                return count is None or count > accepted
            return True

        if len(mine) == BAD_STREAK and all(bad(r) for r in mine):
            count = quarantined_count(mine[-1]) if profile == 'resolutions' else None
            if count is not None:
                found.append(('streak:resolutions', f'resolutions: {count} markets quarantined each run, {accepted} accepted '
                                                    f'(review, then --ack-resolution-problems {count})'))
            else:
                sample = (mine[-1].get('sample_failures') or [{}])[0].get('error', '')[:70]
                found.append((f'streak:{profile}', f"{profile}: last {BAD_STREAK} runs all failed" + (f" ({sample})" if sample else '')))
    return found


def db_problems(db_path, now, new_market_days=NEW_MARKET_DAYS, label_lag_hours=LABEL_LAG_HOURS, ack=None):
    """Only indexed per-market lookups (market_versions is indexed on market_id, available_at); never touches prices."""
    path = Path(db_path)
    if not path.exists():
        return [('db', f'database not found: {path}')]
    con = sqlite3.connect(f'file:{path.as_posix()}?mode=ro', uri=True, timeout=30)
    try:
        ids = [r[0] for r in con.execute("SELECT market_id FROM markets WHERE source_kind='real'")]
        resolved = {r[0] for r in con.execute('SELECT market_id FROM resolutions')}
        newest_first_seen, late = 0, 0
        for market_id in ids:
            first = con.execute('SELECT MIN(available_at) FROM market_versions WHERE market_id=?', (market_id,)).fetchone()[0]
            newest_first_seen = max(newest_first_seen, first or 0)
            if market_id in resolved:
                continue
            end = con.execute('SELECT scheduled_end FROM market_versions WHERE market_id=? ORDER BY available_at DESC LIMIT 1',
                              (market_id,)).fetchone()
            if end and end[0] < now - label_lag_hours * 3600:
                late += 1
    finally:
        con.close()
    found = []
    if ids and newest_first_seen < now - new_market_days * 86400:
        found.append(('new_markets', f'no new market seen for {(now - newest_first_seen) / 86400:.1f} days '
                                     '(discovery may be failing silently)'))
    accepted = (ack or {}).get('late_labels') or 0
    if late > accepted:
        found.append(('late_labels', f'{late} markets are over {label_lag_hours} h past their deadline with no final outcome '
                                     f'({accepted} accepted; --ack-late-labels {late} after review)'))
    return found


def disk_problems(data_dir, state, now):
    """Free space now, plus a days-left estimate from our own samples (no file walk). Returns (problems, samples)."""
    target = Path(data_dir)
    free = shutil.disk_usage(target if target.exists() else (target.anchor or '.')).free
    samples = [s for s in state.get('disk_samples', []) if s[0] > now - SAMPLE_KEEP_DAYS * 86400]
    if not samples or now - samples[-1][0] >= SAMPLE_EVERY_SECONDS:
        samples.append([now, free])
    found = []
    if free / 1e9 < MIN_FREE_GB:
        found.append(('disk_free', f'only {free / 1e9:.1f} GB free'))
    old = [s for s in samples if now - s[0] >= 86400]
    if old:
        t0, free0 = old[0] if len(old) == 1 else min(old, key=lambda s: abs((now - s[0]) - 7 * 86400))
        per_day = (free0 - free) / ((now - t0) / 86400)
        if per_day > 0 and free / per_day < MIN_DAYS_LEFT:
            found.append(('disk_days', f'disk full in about {int(free / per_day)} days at the recent rate'))
    return found, samples


def decide(problems, state, now, heartbeat_hours=24, remind_hours=REMIND_HOURS):
    """problems: [(key, text)]. Returns (message or None, new_state). A message is {title, body, priority, tags}."""
    current = dict(problems)
    previous = state.get('open', {})
    lines, urgent = [], False
    opened = {}
    for key, text in current.items():
        if key not in previous:
            lines.append(f'NEW: {text}')
            urgent = True
            opened[key] = {'text': text, 'first': now, 'last_sent': now}
        else:
            entry = dict(previous[key], text=text)
            if now - entry['last_sent'] >= remind_hours * 3600:
                lines.append(f'STILL: {text}')
                urgent = True
                entry['last_sent'] = now
            opened[key] = entry
    for key, entry in previous.items():
        if key not in current:
            lines.append(f"RECOVERED: {entry['text']}")
    new_state = dict(state, open=opened)
    if lines:
        title = f'Collector: {len(current)} problem(s)' if current else 'Collector: recovered'
        return {'title': title, 'body': '\n'.join(lines), 'priority': 'high' if urgent else 'default',
                'tags': 'warning' if current else 'white_check_mark'}, new_state
    if not current and heartbeat_hours and now - state.get('last_heartbeat', 0) >= heartbeat_hours * 3600:
        new_state['last_heartbeat'] = now
        return {'title': 'Collector OK', 'body': 'All watched jobs running; no problems found.', 'priority': 'low',
                'tags': 'white_check_mark'}, new_state
    return None, new_state


def push(topic, message):
    request = urllib.request.Request(
        f'https://ntfy.sh/{topic}', data=message['body'].encode('utf-8'), method='POST',
        headers={'Title': message['title'], 'Priority': message['priority'], 'Tags': message['tags']})
    with urllib.request.urlopen(request, timeout=20) as response:
        return 200 <= response.status < 300


def load_state(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def check(cfg, now, state, ack=None):
    runs = read_history(Path(cfg['artifact_dir']) / 'collector_history.jsonl')
    problems = profile_problems(runs, now, ack)
    try:
        problems += db_problems(cfg['database'], now, ack=ack)
    except sqlite3.Error as exc:
        problems.append(('db', f'database unreadable: {type(exc).__name__}'))
    disk, samples = disk_problems(cfg['data_dir'], state, now)
    return problems + disk, dict(state, disk_samples=samples)


def main(argv=None, now=None, pusher=push):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--config', default='configs/collect.yaml')
    parser.add_argument('--send', action='store_true', help='really push to ntfy.sh and save state (default: dry run)')
    parser.add_argument('--topic-file', default=DEFAULT_TOPIC_FILE)
    parser.add_argument('--heartbeat-hours', type=float, default=24, help='0 turns the all-OK message off')
    parser.add_argument('--ack-resolution-problems', type=int, help='accept this many quarantined markets per resolutions run (saved with --send)')
    parser.add_argument('--ack-late-labels', type=int, help='accept this many markets past deadline with no outcome (saved with --send)')
    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    now = utcnow() if now is None else now
    state_path = Path(cfg['artifact_dir']) / 'notify_state.json'
    state = load_state(state_path)
    ack = dict(state.get('ack', {}))
    if args.ack_resolution_problems is not None:
        ack['resolution_problems'] = args.ack_resolution_problems
    if args.ack_late_labels is not None:
        ack['late_labels'] = args.ack_late_labels
    problems, state = check(cfg, now, state, ack)
    state['ack'] = ack
    message, new_state = decide(problems, state, now, args.heartbeat_hours)
    print('problems found:', len(problems))
    for _, text in problems:
        print('  -', text)
    if not message:
        print('nothing to send')
        status = 2 if problems else 0
    else:
        print(f"{'SENDING' if args.send else 'would send (dry run)'}: [{message['priority']}] {message['title']}\n{message['body']}")
        status = 2 if problems else 0
    if not args.send:
        return status
    if message:
        topic_path = Path(args.topic_file).expanduser()
        if not topic_path.exists():
            print(f'no topic file at {topic_path}: nothing sent, state not saved')
            return 3
        try:
            pusher(topic_path.read_text(encoding='utf-8').strip(), message)
        except Exception as exc:  # network down: keep the old state so the same message is retried next run
            print(f'push failed: {type(exc).__name__}')
            return 3
        with (Path(cfg['artifact_dir']) / 'alerts.log').open('a', encoding='utf-8') as log:
            log.write(json.dumps({'at': now, **message}) + '\n')
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(new_state), encoding='utf-8')
    return status


if __name__ == '__main__':
    raise SystemExit(main())
