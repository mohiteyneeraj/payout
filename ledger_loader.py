"""Reads the "Payout Ledger" sheet (built by payouts_automation/ledger_sync.py in app_vault)
for the admin "All Payouts" view: every payout stream (interviews, second opinions, demo
evaluations, first-class reviews, training mocks) in one standard row format.

Ledger tab: item_id | stream | month | payee_id | payee_name | candidate | candidate_ref |
            session_date | detail | amount | status | source | first_seen | status_changed | note
Payees tab: payee_id | name | emails | phones | dbids | aliases | streams | internal | ...
Rows with status 'removed from source' are left out.
"""
import os
import re
import time
import threading

import payouts_loader as pl

LEDGER_SHEET_ID = os.environ.get('PAYOUT_LEDGER_SHEET_ID', '1-6qiALCOqpo03EY756Uu4_UupEbYzqlXPK-Mj0JOgyw')
CACHE_TTL = 1800
# Display order for the category chips; streams not listed here go last.
STREAM_ORDER = ['Interview', 'Interview review', 'Second opinion', 'Demo evaluation',
                'First-class review', 'Training mock']

_cache = {'ts': 0.0, 'rows': None, 'payees': None, 'error': ''}
_lock = threading.Lock()


def _num(v) -> float:
    try:
        return float(str(v).replace(',', '').strip() or 0)
    except ValueError:
        return 0.0


def _month_label(key: str) -> str:
    try:
        y, m = key.split('-')
        return f"{pl._MONTH_LABEL[int(m)]} {y}"
    except (ValueError, KeyError):
        return key


def _units(r) -> int:
    """How many interviews / reviews / demos / mocks a ledger row stands for. Usually 1; review-buddy
    lines carry a whole month: 'N full reviews x Rs' counts N, the matching tool/meeting-time line 0."""
    key = str(r.get('item_id', ''))
    if key.startswith('fcpbuddy:') and ':partial:' not in key:
        m = re.match(r'\s*(\d+)\s+full reviews', str(r.get('detail', '')))
        return int(m.group(1)) if m else 0
    return 1


def _load():
    svc = pl._build_service()
    res = svc.spreadsheets().values().batchGet(
        spreadsheetId=LEDGER_SHEET_ID, ranges=["'Ledger'!A1:O", "'Payees'!A1:M"],
        valueRenderOption='UNFORMATTED_VALUE').execute()
    ledger, payees = (v.get('values', []) for v in res['valueRanges'])

    def records(grid):
        if not grid:
            return []
        head = [str(h).strip() for h in grid[0]]
        return [{h: (r[i] if i < len(r) else '') for i, h in enumerate(head)} for r in grid[1:] if r]

    rows = [r for r in records(ledger)
            if r.get('item_id') and str(r.get('status', '')).strip() != 'removed from source']
    for r in rows:
        r['amount'] = _num(r.get('amount'))
        r['month'] = str(r.get('month', '')).strip()
        r['units'] = _units(r)
    people = {}
    for p in records(payees):
        pid = str(p.get('payee_id', '')).strip()
        if pid:
            emails = [e.strip() for e in str(p.get('emails', '')).split(',') if e.strip()]
            cue = [e for e in emails if e.endswith('@cuemath.com')]
            people[pid] = {'name': str(p.get('name', '')).strip(), 'email': (cue or emails or [''])[0],
                           'internal': str(p.get('internal', '')).strip().lower() == 'yes',
                           'emails': {e.lower() for e in emails},
                           'phones': {re.sub(r'\D', '', x)[-10:] for x in str(p.get('phones', '')).split(',') if x.strip()},
                           'dbids': {x.strip() for x in str(p.get('dbids', '')).split(',') if x.strip()}}
    return rows, people


def load(force=False):
    if not force and _cache['rows'] is not None and time.time() - _cache['ts'] < CACHE_TTL:
        return
    with _lock:
        if not force and _cache['rows'] is not None and time.time() - _cache['ts'] < CACHE_TTL:
            return
        try:
            _cache['rows'], _cache['payees'] = _load()
            _cache['error'] = ''
        except Exception as exc:          # keep serving the last good copy
            _cache['error'] = f'ledger load failed: {exc}'
            print(f'[ledger_loader] {_cache["error"]}', flush=True)
            if _cache['rows'] is None:
                _cache['rows'], _cache['payees'] = [], {}
        _cache['ts'] = time.time()


def _streams(rows):
    found = {r['stream'] for r in rows if r.get('stream')}
    return [s for s in STREAM_ORDER if s in found] + sorted(found - set(STREAM_ORDER))


def _ack_index(acks):
    """acknowledgments-tab rows -> ({email: {month: at}}, {db_id: {month: at}})."""
    by_email, by_db = {}, {}
    for a in acks or []:
        month, at = str(a.get('month', '')).strip(), str(a.get('acknowledged_at', '')).strip()
        if not month:
            continue
        em, db = str(a.get('email', '')).strip().lower(), str(a.get('db_id', '')).strip()
        if em:
            by_email.setdefault(em, {})[month] = at
        if db:
            by_db.setdefault(db, {})[month] = at
    return by_email, by_db


def overview(acks=None) -> dict:
    """Totals by stream x month and per person, for the admin category view. `acks` are the
    acknowledgments-tab rows; each person gets {month: acknowledged_at} matched by any of their
    emails or DBIDs."""
    load()
    rows, people = _cache['rows'], _cache['payees']
    ack_email, ack_db = _ack_index(acks)
    months = sorted({r['month'] for r in rows if r['month']}, reverse=True)
    by_stream_month = {}
    by_payee = {}
    statuses = {}
    for r in rows:
        s, m, amt = r['stream'], r['month'], r['amount']
        cell = by_stream_month.setdefault(s, {}).setdefault(m, {'amount': 0.0, 'count': 0})
        cell['amount'] += amt
        cell['count'] += r['units']
        st = str(r.get('status', '')).strip() or 'approved'
        sc = statuses.setdefault(s, {}).setdefault(st, {'amount': 0.0, 'count': 0})
        sc['amount'] += amt
        sc['count'] += r['units']
        pid = str(r.get('payee_id', '')).strip() or f"name::{r.get('payee_name', '')}"
        info = people.get(pid, {})
        p = by_payee.get(pid)
        if p is None:
            signed = {}
            for e in info.get('emails', ()):
                signed.update(ack_email.get(e, {}))
            for d in info.get('dbids', ()):
                signed.update(ack_db.get(d, {}))
            p = by_payee[pid] = {'payee_id': pid, 'name': info.get('name') or r.get('payee_name', ''),
                                 'email': info.get('email', ''), 'internal': info.get('internal', False),
                                 'streams': {}, 'acks': signed}
        ps = p['streams'].setdefault(s, {})
        pm = ps.setdefault(m, {'amount': 0.0, 'count': 0})
        pm['amount'] += amt
        pm['count'] += r['units']
    return {
        'streams': _streams(rows),
        'months': [{'month': m, 'label': _month_label(m)} for m in months],
        'totals': by_stream_month,
        'statuses': statuses,
        'payees': sorted(by_payee.values(), key=lambda p: p['name'].lower()),
        'error': _cache['error'],
        'last_loaded': time.strftime('%d %b %Y %H:%M', time.localtime(_cache['ts'])) if _cache['ts'] else 'Never',
    }


def payee_detail(pid: str) -> dict:
    load()
    rows = [r for r in _cache['rows']
            if (str(r.get('payee_id', '')).strip() or f"name::{r.get('payee_name', '')}") == pid]
    info = _cache['payees'].get(pid, {})
    out = {}
    for r in rows:
        out.setdefault(r['month'], []).append({
            'stream': r['stream'], 'candidate': str(r.get('candidate', '')),
            'date': str(r.get('session_date', '')), 'detail': str(r.get('detail', '')),
            'amount': r['amount'], 'status': str(r.get('status', '')).strip() or 'approved',
        })
    months = []
    for m in sorted(out, reverse=True):
        items = sorted(out[m], key=lambda x: (x['stream'], x['date']))
        months.append({'month': m, 'label': _month_label(m), 'rows': items})
    return {'payee_id': pid, 'name': info.get('name') or (rows[0].get('payee_name', '') if rows else pid),
            'email': info.get('email', ''), 'streams': _streams(rows), 'months': months}


# Streams the personal view reads from the ledger; interviews and second opinions come from
# payouts_loader directly, so they are not repeated here.
PERSONAL_STREAMS = ('Demo evaluation', 'First-class review', 'Training mock')


def personal_months(db_id: str = '', email: str = '', phone: str = '') -> dict:
    """{month: [row, ...]} of PERSONAL_STREAMS ledger rows for the payee matching this person
    (by DBID, email or phone), in the personal view's row shape."""
    load()
    email = (email or '').strip().lower()
    phone = re.sub(r'\D', '', phone or '')[-10:]
    pids = {pid for pid, p in (_cache['payees'] or {}).items()
            if (db_id and db_id in p.get('dbids', ())) or (email and email in p.get('emails', ()))
            or (phone and phone in p.get('phones', ()))}
    if not pids:
        return {}
    out = {}
    for r in _cache['rows']:
        if str(r.get('payee_id', '')).strip() in pids and r.get('stream') in PERSONAL_STREAMS:
            out.setdefault(r['month'], []).append({
                'candidate': str(r.get('candidate', '')), 'role': r['stream'],
                'date': str(r.get('session_date', '')), 'amount': r['amount'],
                'attendance': 'done', 'attendance_label': f"{r['stream']} - {r.get('detail', '')}".strip(' -'),
            })
    return out


# ── Review-buddy logs: each buddy's own tab in that month's "Review Buddy Payout" sheet ──────
# Shown as-is (the tabs have different layouts) on the person's page, so they and admins can see
# the reviews, tool time and meetings the first-class-review payout is based on.
REVIEW_BUDDY_SHEETS = {'2026-11': '1iFtHQVYSR7OWlb0e4oSC4K56oE6QPMDmXYTyfo17KWU'}
_log_cache = {}          # month -> {'ts', 'tabs': {title: rows}}
_MAX_LOG_ROWS = 400


def _letters(s):
    return re.sub(r'[^a-z]', '', str(s).lower())


def _buddy_tabs(month):
    c = _log_cache.get(month)
    if c and time.time() - c['ts'] < CACHE_TTL:
        return c['tabs']
    sid = REVIEW_BUDDY_SHEETS[month]
    svc = pl._build_service()
    titles = [s['properties']['title'] for s in svc.spreadsheets().get(
        spreadsheetId=sid, fields='sheets.properties.title').execute()['sheets']]
    titles = [t for t in titles if 'compiled' not in t.lower()]
    res = svc.spreadsheets().values().batchGet(spreadsheetId=sid, ranges=[f"'{t}'!A1:Q{_MAX_LOG_ROWS}" for t in titles],
                                               valueRenderOption='FORMATTED_VALUE').execute()['valueRanges']
    tabs = {}
    for t, vr in zip(titles, res):
        rows = [[str(c).strip() for c in r] for r in vr.get('values', [])]
        rows = [r for r in rows if any(r)]
        width = max((max((i + 1 for i, c in enumerate(r) if c), default=0) for r in rows), default=0)
        tabs[t] = [r[:width] + [''] * (width - len(r[:width])) for r in rows]
    _log_cache[month] = {'ts': time.time(), 'tabs': tabs}
    return tabs


def _tab_for(name, tabs):
    """The buddy tab whose title is this person's name or first name (letters only, any case)."""
    full, parts = _letters(name), [_letters(p) for p in str(name).replace('.', ' ').split() if _letters(p)]
    for t in tabs:
        k = _letters(t)
        if k and (k == full or k in parts or (len(k) > 4 and k in full)):
            return t
    return None


def review_logs(pids) -> list:
    """[{month, label, tab, rows}] for the payees `pids`, newest month first."""
    load()
    pids = set(pids)
    names = [(_cache['payees'] or {}).get(p, {}).get('name', '') for p in pids]
    out = []
    for month in sorted(REVIEW_BUDDY_SHEETS, reverse=True):
        # only people paid for first-class reviews that month, so a namesake never sees someone else's log
        if not any(str(r.get('payee_id', '')).strip() in pids and r.get('stream') == 'First-class review'
                   and r['month'] == month for r in _cache['rows']):
            continue
        try:
            tabs = _buddy_tabs(month)
        except Exception as exc:
            print(f'[ledger_loader] review log {month}: {exc}', flush=True)
            continue
        tab = next((t for t in (_tab_for(n, tabs) for n in names if n) if t), None)
        if tab:
            out.append({'month': month, 'label': _month_label(month), 'tab': tab, 'rows': tabs[tab]})
    return out


def payees_matching(db_id: str = '', email: str = '', phone: str = '') -> set:
    load()
    email = (email or '').strip().lower()
    phone = re.sub(r'\D', '', phone or '')[-10:]
    return {pid for pid, p in (_cache['payees'] or {}).items()
            if (db_id and db_id in p.get('dbids', ())) or (email and email in p.get('emails', ()))
            or (phone and phone in p.get('phones', ()))}
