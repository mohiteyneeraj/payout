"""Interviewer Payouts — Flask backend.

Interviewers log in with the email on file in the payout sheet's roster
block plus a fixed 5-digit PIN (no password) and see their own
month-by-month payout totals with interview-level detail, with the option
to acknowledge/sign off on each month starting from ACK_START_MONTH.
"""
import os
import csv
import io
import json
import time
import secrets
import datetime
from flask import Flask, jsonify, request, send_from_directory, session, Response

import auth
import payouts_loader as pl
import panelists
import sheets_store as store
import ledger_loader as ledger

app = Flask(__name__, static_folder='static')

_SECRET_FILE = os.path.join(os.path.dirname(__file__), 'data', 'secret_key.json')

# First month panelists are asked to acknowledge/sign off on their payout —
# earlier months stay informational-only (no sign-off asked retroactively).
ACK_START_MONTH = os.environ.get('ACK_START_MONTH', '2026-08')
# Every month up to and including this one has been paid out; later months show as pending.
PAID_THROUGH = os.environ.get('PAID_THROUGH', '2026-10')


def _get_secret_key() -> str:
    """FLASK_SECRET_KEY should always be set in production -- a serverless
    host's filesystem is either read-only or not shared/persisted across
    invocations, so the file fallback below only really works for a
    traditional always-on process (e.g. local dev, or Render without the
    env var set). Without either, sessions won't survive a cold start."""
    env_key = os.environ.get('FLASK_SECRET_KEY')
    if env_key:
        return env_key
    if os.path.isfile(_SECRET_FILE):
        with open(_SECRET_FILE, encoding='utf-8') as f:
            return json.load(f)['key']
    key = secrets.token_hex(32)
    try:
        os.makedirs(os.path.dirname(_SECRET_FILE), exist_ok=True)
        with open(_SECRET_FILE, 'w', encoding='utf-8') as f:
            json.dump({'key': key}, f)
    except OSError:
        print('[app] Could not persist a generated secret key (read-only filesystem?) -- '
              'set FLASK_SECRET_KEY so sessions survive a restart.', flush=True)
    return key


app.secret_key = _get_secret_key()

# Data loads synchronously, on demand, inside payouts_loader.load_data()
# (called from every route that needs it) rather than via a background
# thread here -- a serverless host gives no guarantee a spawned thread
# keeps running once the request that started it has returned.

# Temporary: surface the real exception in the response body while we don't
# yet have log access on this host. VERCEL is set automatically by Vercel's
# runtime, so this is on there and off everywhere else without extra config.
if os.environ.get('VERCEL'):
    from werkzeug.exceptions import HTTPException

    @app.errorhandler(Exception)
    def _debug_unhandled(e):
        if isinstance(e, HTTPException):
            return e
        import traceback
        traceback.print_exc()
        return jsonify({'ok': False, 'error': f'{type(e).__name__}: {e}'}), 500


# ── Serve frontend ───────────────────────────────────────────────────────────

@app.route('/')
def index():
    return send_from_directory('static', 'index.html')


@app.route('/static/<path:filename>')
def static_files(filename):
    return send_from_directory('static', filename)


# ── Auth ──────────────────────────────────────────────────────────────────────

@app.route('/api/auth/login', methods=['POST'])
def api_login():
    data = request.get_json(silent=True) or {}
    result = auth.verify_pin(data.get('email', ''), data.get('pin', ''))
    if result.get('ok'):
        session['authenticated'] = True
        session['db_id']   = result.get('db_id')
        session['email']   = result.get('email')
        session['name']    = result['name']
        session['is_admin'] = result.get('is_admin', False)
        session.permanent = True
        result['has_own_payouts'] = result.get('db_id') is not None
    return jsonify(result)


@app.route('/api/auth/logout', methods=['POST'])
def api_logout():
    session.clear()
    return jsonify({'ok': True})


@app.route('/api/me')
def api_me():
    if not session.get('authenticated'):
        return jsonify({'ok': False}), 401
    return jsonify({
        'ok': True, 'name': session.get('name'),
        'is_admin': session.get('is_admin', False),
        'has_own_payouts': session.get('db_id') is not None,
    })


# ── Payouts ───────────────────────────────────────────────────────────────────

def _apply_ack_status(data: dict, email: str) -> dict:
    """Mutate a get_payouts_for() result in place: mark each month
    acknowledged/not, and flag which months are even eligible for sign-off."""
    norm = (email or '').strip().lower()
    acks = {r['month']: r for r in store.read_tab('acknowledgments') if r.get('email') == norm}
    for m in data['months']:
        ack = acks.get(m['month'])
        m['ack_eligible']   = m['month'] >= ACK_START_MONTH
        m['acknowledged']   = bool(ack)
        m['acknowledged_at'] = ack.get('acknowledged_at') if ack else None
    data['ack_start_month'] = ACK_START_MONTH
    return data


def _payouts_for(db_id: str, email: str, phone: str = '') -> dict:
    """Interviews + second opinions (payouts_loader) plus demo evaluations, first-class reviews
    and training mocks (Payout Ledger) for one person; each month flagged paid / pending."""
    manual = db_id.startswith('manual::')
    data = pl.get_payouts_for(db_id) if not manual else {'months': [], 'details': {}}
    phone = phone or panelists.phone_for_email(email)
    extra = ledger.personal_months('' if manual else db_id, email, phone)
    by_month = {m['month']: m for m in data['months']}
    for month, rows in extra.items():
        m = by_month.get(month)
        if not m:
            m = by_month[month] = {'month': month, 'label': ledger._month_label(month), 'count': 0, 'amount': 0.0}
            data['months'].append(m)
        m['count'] += len(rows)
        m['amount'] = round(m['amount'] + sum(r['amount'] for r in rows), 2)
        data['details'].setdefault(month, []).extend(rows)
    data['months'].sort(key=lambda m: m['month'], reverse=True)
    for m in data['months']:
        m['paid'] = m['month'] <= PAID_THROUGH
    data['paid_amount'] = round(sum(m['amount'] for m in data['months'] if m['paid']), 2)
    data['pending_amount'] = round(sum(m['amount'] for m in data['months'] if not m['paid']), 2)
    data['paid_through'] = PAID_THROUGH
    return data


def _my_payouts() -> dict:
    return _payouts_for(session['db_id'], session.get('email', ''))


@app.route('/api/payouts')
def api_payouts():
    if not session.get('db_id'):
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    data = _my_payouts()
    _apply_ack_status(data, session.get('email', ''))
    return jsonify({'ok': True, 'name': session.get('name'), **data})


@app.route('/api/payouts/acknowledge', methods=['POST'])
def api_payouts_acknowledge():
    if not session.get('db_id'):
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    month = (request.get_json(silent=True) or {}).get('month', '')
    if month < ACK_START_MONTH:
        return jsonify({'ok': False, 'error': 'This month is not open for sign-off.'}), 400

    data = _my_payouts()
    match = next((m for m in data['months'] if m['month'] == month), None)
    if not match:
        return jsonify({'ok': False, 'error': 'No payout found for that month.'}), 404

    now = time.strftime('%Y-%m-%d %H:%M:%S')
    store.upsert_row('acknowledgments', ['email', 'month'], {
        'email': session.get('email', ''), 'db_id': session['db_id'], 'name': session.get('name', ''),
        'month': month, 'amount': match['amount'], 'acknowledged_at': now,
    })
    return jsonify({'ok': True, 'acknowledged_at': now})


# ── Admin ─────────────────────────────────────────────────────────────────────

def _require_admin():
    return bool(session.get('authenticated') and session.get('is_admin'))


@app.route('/api/admin/interviewers')
def api_admin_interviewers():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    rows = panelists.get_roster()
    for r in rows:   # add demo evaluations / first-class reviews / mocks from the ledger
        manual = r['db_id'].startswith('manual::')
        months = ledger.personal_months('' if manual else r['db_id'], r.get('email', ''), r.get('phone', ''))
        items = [x for v in months.values() for x in v]
        r['total_amount'] = round(r['total_amount'] + sum(x['amount'] for x in items), 2)
        r['total_count'] += len(items)
    return jsonify({'ok': True, 'interviewers': rows})


@app.route('/api/admin/payouts/<path:db_id>')
def api_admin_payouts(db_id):
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    if not panelists.is_in_roster(db_id):
        return jsonify({'ok': False, 'error': 'Not found'}), 404
    who = next((r for r in panelists.get_roster() if r['db_id'] == db_id), {})
    email = who.get('email', '')
    data = _payouts_for(db_id, email, who.get('phone', ''))
    _apply_ack_status(data, email)
    return jsonify({'ok': True, 'name': pl.get_display_name_any(db_id), **data})


@app.route('/api/admin/summary')
def api_admin_summary():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    return jsonify({'ok': True, 'monthly': panelists.get_org_monthly_totals()})


@app.route('/api/admin/ledger')
def api_admin_ledger():
    """All payout streams from the Payout Ledger sheet, for the category view."""
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    force = bool(request.args.get('refresh'))
    if force:
        ledger.load(force=True)
    acks = store.read_tab('acknowledgments', force=force)
    return jsonify({'ok': True, **ledger.overview(acks), 'ack_start_month': ACK_START_MONTH,
                    'paid_through': PAID_THROUGH})


@app.route('/api/admin/ledger/payee/<path:payee_id>')
def api_admin_ledger_payee(payee_id):
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    return jsonify({'ok': True, **ledger.payee_detail(payee_id)})


@app.route('/api/admin/ledger/payee/<path:payee_id>/review-log')
def api_admin_review_log(payee_id):
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    return jsonify({'ok': True, 'logs': ledger.review_logs([payee_id])})


@app.route('/api/payouts/review-log')
def api_my_review_log():
    if not session.get('db_id'):
        return jsonify({'ok': False, 'error': 'Not logged in'}), 401
    db_id, email = session['db_id'], session.get('email', '')
    pids = ledger.payees_matching('' if db_id.startswith('manual::') else db_id, email,
                                  panelists.phone_for_email(email))
    return jsonify({'ok': True, 'logs': ledger.review_logs(sorted(pids)) if pids else []})


@app.route('/api/admin/pins')
def api_admin_pins():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    return jsonify({'ok': True, 'pins': auth.sync_pins()})


@app.route('/api/admin/panelists')
def api_admin_panelists():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    return jsonify({'ok': True, 'panelists': panelists.get_roster()})


@app.route('/api/admin/panelists', methods=['POST'])
def api_admin_panelists_add():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    data = request.get_json(silent=True) or {}
    try:
        panelists.add_panelist(data.get('name', ''), data.get('email', ''), data.get('phone', ''))
    except ValueError as exc:
        return jsonify({'ok': False, 'error': str(exc)}), 400
    auth.sync_pins()
    return jsonify({'ok': True})


@app.route('/api/admin/panelists/<path:email>/remove', methods=['POST'])
def api_admin_panelists_remove(email):
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    panelists.remove_panelist(email)
    return jsonify({'ok': True})


@app.route('/api/admin/panelists/<path:email>/restore', methods=['POST'])
def api_admin_panelists_restore(email):
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    panelists.restore_panelist(email)
    return jsonify({'ok': True})


@app.route('/api/admin/export.csv')
def api_admin_export_csv():
    if not _require_admin():
        return jsonify({'ok': False, 'error': 'Not authorized'}), 403
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(['Name', 'Email', 'Total Interviews', 'Total Amount'])
    for row in panelists.get_roster():
        writer.writerow([row['name'], row['email'], row['total_count'], row['total_amount']])
    return Response(buf.getvalue(), mimetype='text/csv', headers={
        'Content-Disposition': 'attachment; filename=interviewer_payouts.csv',
    })


@app.route('/api/status')
def api_status():
    return jsonify({
        'ok': True,
        'last_loaded': pl.get_last_loaded(),
        'tab_count':   pl.get_tab_count(),
        'period':      pl.get_period_label(),
        'warnings':    pl.get_warnings(),
    })


app.permanent_session_lifetime = datetime.timedelta(days=30)

if __name__ == '__main__':
    app.run(debug=False, host='0.0.0.0', port=5001)
