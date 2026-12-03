# -*- coding: utf-8 -*-
"""Blueprint pages: dashboard, how-it-works, assistant, lander previews, robots.txt, login/logout - hub routes moved from app.py (verbatim bodies)."""

from flask import Response, jsonify, redirect, render_template, request, session
from flask import Blueprint
from datetime import datetime
from services import redirect_engine as LANDER_ENGINE
from werkzeug.security import check_password_hash
import hmac
import secrets as _auth_secrets
import time
from app import _alerts_last_seen, _branding_for_engine, _get_client_ip, _load_enriched_portfolio_from_db, _login_clear_failures, _login_read_lock, _login_record_failure, _security_state_db_active, app, get_db, row_to_dict, send_telegram
import app as _crm_app  # F-01: the MODULE (AUTH_USER/AUTH_HASH live there, resolved lazily)

bp = Blueprint('pages', __name__)

@bp.route('/')
def index():
    conn = get_db()
    cursor = conn.cursor()
    domains = []
    audit_logs = []
    sync_counts = {}
    alerts = []
    try:
        domains, sync_counts, alerts = _load_enriched_portfolio_from_db(conn, _alerts_last_seen(cursor))
        cursor.execute("""
            SELECT l.id, l.domain_id, d.domain_name, l.action_type, l.provider, l.status, l.timestamp, l.details
            FROM dns_audit_logs l
            LEFT JOIN domains d ON d.id = l.domain_id
            ORDER BY l.id DESC LIMIT 12
        """)
        audit_logs = [row_to_dict(r) for r in cursor.fetchall()]
    except Exception as e:
        print(f"[INDEX PREFETCH ERROR] {e}")
    finally:
        conn.close()
    return render_template(
        'index.html',
        domains=domains,
        audit_logs=audit_logs,
        sync_counts=sync_counts,
        alerts=alerts,
        total_domains=len(domains)
    )


@bp.route('/how-it-works')
def how_it_works_page():
    """Documentation page: architecture and operation guide for the CRM."""
    return render_template('how_it_works.html')


@bp.route('/assistant')
def assistant_page():
    return render_template('assistant.html')


@bp.route('/lander/<path:domain_name>')
def api_lander_preview(domain_name):
    """Authenticated preview of a domain's sovereign sales page."""
    dom = (domain_name or '').strip().lower()
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM domains WHERE domain_name = ?", (dom,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({'error': 'Domain not found in portfolio.db'}), 404
    d = row_to_dict(row)
    branding = _branding_for_engine()
    html_body = LANDER_ENGINE.build_lander_html(
        dom, float(d.get('buy_now_price') or 0), branding,
        show_price=branding.get('white_label_show_price', '1') == '1',
        floor_price=float(d.get('min_offer') or 0),
        preview_mode=True,
        display_name=d.get('display_name') or '',
    )
    return Response(html_body, mimetype='text/html')


@bp.route('/lander')
def api_lander_storefront_preview():
    """Authenticated preview of the white-label storefront."""
    branding = _branding_for_engine()
    conn = get_db()
    try:
        inventory = LANDER_ENGINE.load_storefront_inventory(conn.cursor())
    finally:
        conn.close()
    html_body = LANDER_ENGINE.build_storefront_html(
        inventory,
        branding,
        show_price=branding.get('white_label_show_price', '1') == '1',
        preview_mode=True,
    )
    return Response(html_body, mimetype='text/html')


@bp.route('/robots.txt')
def robots_txt():
    """No-index: no search engine may crawl the CRM."""
    return Response('User-agent: *\nDisallow: /\n', mimetype='text/plain')


@bp.route('/login', methods=['GET', 'POST'])
def login_page():
    ip = _get_client_ip()
    now = time.time()
    nxt = (request.values.get('next') or '').strip()
    # Empty next (direct access to /login) -> '/'. Before: redirect('')
    # answered with a 302 to an empty Location and the browser re-displayed
    # /login even though the session was already authenticated.
    if nxt == '' or not (nxt.startswith('/') and not nxt.startswith('//') and not nxt.startswith('/\\')):
        nxt = '/'

    if request.method == 'POST':
        # F-01 (BATCH-R5): resolve the credentials from the app MODULE at
        # call time. Under CRM_NO_BOOT=1 the boot block never ran init_auth(),
        # so the module globals are None and every POST /login used to 500
        # (NoneType.encode). Lazy init_auth() is idempotent (env > DB >
        # generate, persisted in app_settings) and safe to call here.
        if _crm_app.AUTH_USER is None or _crm_app.AUTH_HASH is None:
            _crm_app.init_auth()
        auth_user = _crm_app.AUTH_USER
        auth_hash = _crm_app.AUTH_HASH
        # P0-2 (audit hardening): the lock state is DB-backed (rate_limit_state)
        # so the lockout is SHARED across gunicorn workers (the previous
        # per-process dicts were split across workers -> bypassable). The
        # helpers are skipped only under the isolated test suite (CRM_TEST_MODE=1).
        if _security_state_db_active():
            unlock_at = _login_read_lock(ip)
            if unlock_at and now < unlock_at:
                return render_template('login.html', error='Too many failed attempts - locked for 15 minutes.',
                                       user='', next=nxt), 429
        username = (request.form.get('username') or '').strip()
        password = request.form.get('password') or ''
        # Constant-time comparison (username + password): no timing oracle.
        if (hmac.compare_digest(username.encode('utf-8'), auth_user.encode('utf-8'))
                and check_password_hash(auth_hash, password)):
            if _security_state_db_active():
                _login_clear_failures(ip)
            session.clear()  # P1-6: drop any pre-login state (anti session-fixation)
            session['authed'] = True
            session['user'] = auth_user
            session['csrf_token'] = _auth_secrets.token_hex(32)  # CSRF anti-fixation
            session.permanent = True
            return redirect(nxt)
        # --- failure ---
        locked_out = False
        remaining = None
        if _security_state_db_active():
            locked_out, remaining = _login_record_failure(ip)
        if locked_out:
            send_telegram('CRM AUTH: 5 failed logins - IP ' + ip +
                          ' locked 15 min (' + datetime.now().strftime('%Y-%m-%d %H:%M') + ' UTC).',
                          cooldown_key='auth_lock_' + ip, cooldown_minutes=15)
            return render_template('login.html', error='Too many failed attempts - locked for 15 minutes.',
                                   user=username, next=nxt), 429
        if remaining is None:
            # Test-suite isolation (CRM_TEST_MODE=1): no counter state kept.
            return render_template('login.html', error='Invalid credentials.',
                                   user=username, next=nxt), 401
        return render_template('login.html',
                               error='Invalid credentials. ' + str(remaining) + ' attempt(s) remaining.',
                               user=username, next=nxt), 401
    return render_template('login.html', error=None, user='', next=nxt)


@bp.route('/logout', methods=['POST'])
def logout_page():
    session.clear()
    return redirect('/login')

