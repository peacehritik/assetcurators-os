# -*- coding: utf-8 -*-
"""Blueprint system: health, async jobs, CSV export, master sync, RDAP, audit logs, public config, single syncs, terminal logs, cleanup, lander verification - hub routes moved from app.py (verbatim bodies)."""

from flask import Response, jsonify, request, send_file
from flask import Blueprint
from datetime import date
from datetime import datetime
from registrars import RegistrarManager
from wino import status as wino_status
import os
import pytz
import requests
import ssrf
import time
from app import AFTERNIC, APP_NAME, APP_RUNTIME_LOGS, APP_URL, ATOM, CLOUDFLARE, PURELYMAIL, SEDO, SELLERHUB, TERMINAL_LOG_FILE, _JOBS, _JOBS_LOCK, _TERMINAL_LEVELS, _TERMINAL_LOGS_LOCK, _classify_job_outcome, _get_financial_defaults, _get_sedo_campaign_id, _job_start, _JobRejectedError, _job_rejected_response, _marketplace_txt, _run_system_sync_all, _terminal_store_line, app, cleanup_expired_domains, get_db, normalize_domain_name, row_to_dict, telegram_configured
from blueprints.marketplaces import api_sedo_sync
from blueprints.mp_sync import api_afternic_sync, api_atom_sync, api_dynadot_sync_marketplace, api_sellerhub_sync, api_ud_sync_marketplace
from blueprints.infra import api_cloudflare_sync, api_purelymail_sync
from blueprints.registrars import api_registrar_sync_provider

bp = Blueprint('system', __name__)

@bp.route('/api/system/cleanup_expired', methods=['POST'])
def api_cleanup_expired():
    """Manual: runs the expired-domain cleanup (RDAP safety check against false positives)."""
    try:
        rep = cleanup_expired_domains()
        return jsonify({'success': True, **rep})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500


@bp.route('/api/public-config')
def api_public_config():
    """Public whitelabel configuration for the frontend, read from app_settings (portfolio.db) and .env."""
    conn = get_db()
    try:
        fin = _get_financial_defaults(conn)
        cid = _get_sedo_campaign_id(conn)
    finally:
        conn.close()
    return jsonify({
        'appName': os.getenv('APP_NAME', '').strip() or APP_NAME,
        'appUrl': os.getenv('APP_URL', '').strip() or APP_URL,
        'appBrandSubtitle': os.getenv('APP_BRAND_SUBTITLE', '').strip(),
        'sedoPartnerId': cid,
        **fin
    })


@bp.route('/api/rdap')
def api_rdap_query():
    domain = request.args.get('domain', '').strip()
    clean = normalize_domain_name(domain)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    res = RegistrarManager.query_rdap_authority(clean)
    return jsonify(res)


@bp.route('/api/audit-logs')
def api_audit_logs_list():
    try:
        limit = int(request.args.get('limit', 20))
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, 200))
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT l.id, l.domain_id, d.domain_name, l.action_type, l.provider, l.status, l.timestamp, l.details
            FROM dns_audit_logs l
            LEFT JOIN domains d ON d.id = l.domain_id
            ORDER BY l.id DESC LIMIT ?
        """, (limit,))
        logs = [row_to_dict(r) for r in cursor.fetchall()]
        return jsonify({'success': True, 'logs': logs, 'count': len(logs)})
    finally:
        conn.close()


@bp.route('/api/jobs/<job_id>')
def api_job_status(job_id):
    """GET - async job status (running / done / error + result)."""
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        snap = dict(job) if job else None
    if not snap:
        return jsonify({'success': False, 'error': 'Unknown job id'}), 404
    snap.pop('fingerprint', None)  # P2: internal dedup key, not part of the public job contract
    # BATCH-4: authoritative outcome classification (running / success /
    # partial / error) - the Operation Center persistent final state.
    outcome, outcome_summary, outcome_counts = _classify_job_outcome(job)
    snap['outcome'] = outcome
    snap['outcome_summary'] = outcome_summary
    snap['outcome_counts'] = outcome_counts
    return jsonify({'success': True, **snap})


@bp.route('/api/jobs/active')
def api_jobs_active():
    """GET - ALL currently RUNNING jobs, with their live progress.

    This is the data source for (a) reload recovery - a fresh page finds the
    alignment it started before navigating away - and (b) the global
    operation pill. Optional ?domain_name= filter returns only the jobs tagged
    with that domain. The fingerprint stays private, exactly like on
    /api/jobs/<id>. In-memory store: jobs are visible while the server
    process is alive (a server restart clears them - the UI then shows the
    honest interrupted/unknown state, it never invents completion)."""
    domain_filter = (request.args.get('domain_name') or '').strip().lower() or None
    out = []
    recent = []
    with _JOBS_LOCK:
        for j in _JOBS.values():
            if j['status'] != 'running':
                # BATCH-4: finished jobs feed the persistent history (recent_jobs)
                if j['status'] in ('done', 'error'):
                    rsnap = dict(j)
                    rsnap.pop('fingerprint', None)
                    recent.append(rsnap)
                continue
            if domain_filter is not None and (j.get('domain') or '').lower() != domain_filter:
                continue
            snap = dict(j)
            snap.pop('fingerprint', None)
            out.append(snap)
    # Enrich every snapshot with the authoritative outcome (jobs + recent_jobs)
    for snap in out:
        oc, osum, ocounts = _classify_job_outcome(snap)
        snap['outcome'] = oc
        snap['outcome_summary'] = osum
        snap['outcome_counts'] = ocounts
    recent.sort(key=lambda x: x.get('finished_at') or x.get('started_at') or '', reverse=True)
    recent = recent[:10]
    for snap in recent:
        oc, osum, ocounts = _classify_job_outcome(snap)
        snap['outcome'] = oc
        snap['outcome_summary'] = osum
        snap['outcome_counts'] = ocounts
    out.sort(key=lambda x: x.get('started_at') or '')
    return jsonify({'success': True, 'jobs': out, 'count': len(out),
                    'recent_jobs': recent})


@bp.route('/api/system/all_apis_status')
def api_system_all_apis_status():
    """Returns the full live diagnostics for the 16 APIs and the CRM DNS (.env) configuration."""
    from registrars import (SpaceshipAdapter, NamecheapAdapter, UnstoppableAdapter,
                            DynadotAdapter, PorkbunAdapter, GoDaddyAdapter)
    reg_adapters = {
        "Spaceship": SpaceshipAdapter(),
        "Dynadot": DynadotAdapter(),
        "Namecheap": NamecheapAdapter(),
        "Unstoppable Domains": UnstoppableAdapter(),
        "Porkbun": PorkbunAdapter(),
        "GoDaddy": GoDaddyAdapter(),
    }
    registrars_info = {}
    for name, ad in reg_adapters.items():
        try:
            registrars_info[name] = ad.check_api_status()
        except Exception as e:
            registrars_info[name] = {"status": "error", "message": str(e)[:140]}

    marketplaces_info = {
        "Afternic": AFTERNIC.check_api_status(),
        "Spaceship SellerHub": SELLERHUB.check_api_status(),
        "Atom": ATOM.check_api_status(),
        "Sedo": SEDO.check_api_status(),
        "Dynadot Marketplace": registrars_info.get("Dynadot") or {"status": "not_configured"},
    }

    w_st = wino_status()
    tg_ok = telegram_configured()
    # MP-05a (BATCH-2): the news source count is computed dynamically from the
    # wino status (builtin sources + custom feeds) - no hardcoded total.
    _news = w_st.get("news") or {}
    _news_names = [str(k) for k in _news.keys()]
    _news_ok = sum(1 for v in _news.values() if v.get("configured"))
    services_info = {
        "Cloudflare DNS": CLOUDFLARE.check_api_status(),
        "Purelymail Catch-All": PURELYMAIL.check_api_status(),
        "Telegram Bot": {
            "status": "ok" if tg_ok else "not_configured",
            "message": "Telegram bot configured" if tg_ok else "TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing in .env"
        },
        "Gemini AI (Wino)": {
            "status": "ok" if w_st["gemini"]["configured"] else "not_configured",
            "message": f"Model {w_st['gemini']['model']}" if w_st["gemini"]["configured"] else "GEMINI_API_KEY missing in .env"
        },
        "News APIs (%d sources)" % len(_news_names): {
            "status": "ok" if _news_ok else "not_configured",
            "message": f"{_news_ok}/{len(_news_names)} active keys ({', '.join(_news_names)})"
        }
    }

    env_dns = {
        "SEDO_VERIFY_TXT_VALUE": bool(_marketplace_txt("sedo")),
        "AFTERNIC_VERIFY_TXT_VALUE": bool(_marketplace_txt("afternic")),
        "ATOM_VERIFY_TXT_VALUE": bool(_marketplace_txt("atom")),
        "DYNADOT_VERIFY_TXT_VALUE": bool(_marketplace_txt("dynadot")),
        "SPACESHIP_VERIFY_TXT_VALUE": bool(_marketplace_txt("spaceship")),
        "UNSTOPPABLE_VERIFY_TXT_VALUE": bool(_marketplace_txt("unstoppable")),
        "PURELYMAIL_OWNERSHIP_PROOF": bool(PURELYMAIL.env_ownership_proof or PURELYMAIL.is_configured()),
    }

    return jsonify({
        "success": True,
        "registrars": registrars_info,
        "marketplaces": marketplaces_info,
        "services": services_info,
        "env_dns": env_dns
    })


@bp.route('/api/system/sync_all', methods=['POST'])
def api_system_sync_all():
    """One-Click Master Sync - async (returns job_id, tracked via GET /api/jobs/<job_id>).

    P2: singleton - a second Master Sync while one is still active (running or
    queued in the executor) is rejected with HTTP 409 (no second job created)."""
    try:
        job_id = _job_start(_run_system_sync_all, job_type='sync_all', fingerprint='sync_all')
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({'success': True, 'async': True, 'job_id': job_id,
                    'message': 'Master Sync started (background job).'})


@bp.route('/api/export_csv')
def api_export_csv():
    """Portfolio CSV export (read-only) - the 'Export CSV' button in the header.
    UTF-8 with BOM for a clean opening in Excel."""
    import csv as _csv
    import io as _io
    conn = get_db()
    cursor = conn.cursor()
    cursor.execute('SELECT * FROM domains ORDER BY domain_name ASC')
    rows = cursor.fetchall()
    conn.close()
    cols = ['id', 'domain_name', 'tld', 'status', 'category', 'registrar', 'api_provider',
            'marketplaces', 'jev_decision', 'jev_confidence', 'buy_now_price', 'floor_price',
            'min_offer', 'target_price', 'purchase_cost', 'renewal_cost', 'renewal_date',
            'expiration_date', 'days_until_expiry', 'dns_provider', 'current_nameservers',
            'landing_page_url', 'auto_renew', 'transfer_locked', 'last_sync_date', 'notes']
    buf = _io.StringIO()
    writer = _csv.writer(buf)
    writer.writerow(cols)
    for r in rows:
        writer.writerow(['' if r[c] is None else r[c] for c in cols])
    return Response(buf.getvalue().encode('utf-8-sig'),
                    mimetype='text/csv',
                    headers={'Content-Disposition':
                             'attachment; filename="portfolio-' + date.today().isoformat() + '.csv"'})


@bp.route('/api/sync/registrar/<provider>', methods=['POST'])
def api_sync_single_registrar(provider):
    """Selectively syncs one specific registrar into portfolio.db."""
    t0 = time.time()
    with app.test_request_context(json={'provider': provider}):
        resp = api_registrar_sync_provider()
        data = resp.get_json() if hasattr(resp, 'get_json') else (resp[0].get_json() if isinstance(resp, tuple) else {})
    latency_ms = max(1, int((time.time() - t0) * 1000))
    data['latency_ms'] = latency_ms
    return jsonify(data)


@bp.route('/api/sync/marketplace/<mp_key>', methods=['POST'])
def api_sync_single_marketplace(mp_key):
    """Selectively syncs one marketplace mirror table into portfolio.db."""
    t0 = time.time()
    clean_mp = str(mp_key or '').strip().lower()
    if clean_mp == 'afternic':
        resp = api_afternic_sync()
    elif clean_mp in ('sellerhub', 'spaceship'):
        resp = api_sellerhub_sync()
    elif clean_mp == 'atom':
        resp = api_atom_sync()
    elif clean_mp == 'sedo':
        resp = api_sedo_sync()
    elif clean_mp in ('dynadot', 'dynadot_v2'):
        resp = api_dynadot_sync_marketplace()
    elif clean_mp == 'unstoppable':
        resp = api_ud_sync_marketplace()
    else:
        return jsonify({'success': False, 'error': f'Marketplace not supported: {clean_mp}'}), 400

    # F-02 (BATCH-R5): propagate the inner HTTP status (502/400/...) instead of
    # flattening everything to 200 - a failed upstream sync must be visible.
    if isinstance(resp, tuple):
        inner = resp[0]
        data = inner.get_json() if hasattr(inner, 'get_json') else {}
        data = data or {}
        status_code = resp[1] if isinstance(resp[1], int) else 200
    else:
        data = resp.get_json() if hasattr(resp, 'get_json') else {}
        data = data or {}
        status_code = int(getattr(resp, 'status_code', 200) or 200)
    latency_ms = max(1, int((time.time() - t0) * 1000))
    data['latency_ms'] = latency_ms
    data['marketplace'] = clean_mp
    return jsonify(data), status_code


@bp.route('/api/sync/services/<service_key>', methods=['POST'])
def api_sync_single_service(service_key):
    """Selectively syncs Cloudflare or PurelyMail into portfolio.db."""
    t0 = time.time()
    clean_s = str(service_key or '').strip().lower()
    if clean_s == 'cloudflare':
        resp = api_cloudflare_sync()
    elif clean_s == 'purelymail':
        resp = api_purelymail_sync()
    else:
        return jsonify({'success': False, 'error': f'Service not supported: {clean_s}'}), 400

    data = resp.get_json() if hasattr(resp, 'get_json') else (resp[0].get_json() if isinstance(resp, tuple) else {})
    latency_ms = max(1, int((time.time() - t0) * 1000))
    data['latency_ms'] = latency_ms
    data['service'] = clean_s
    return jsonify(data)


@bp.route('/api/system/verify_sales_landers', methods=['POST'])
def api_system_verify_sales_landers():
    """Direct HTTP probe (100% internal, zero third-party services) verifying the HTTPS Sales Page responses."""
    data = request.json or {}
    single_dom = normalize_domain_name(data.get('domain_name') or '') if data.get('domain_name') else None
    try:
        limit = int(data.get('limit') or 25)
    except (TypeError, ValueError):
        limit = 25
    limit = max(1, min(limit, 120))

    conn = get_db()
    try:
        if single_dom:
            rows = conn.execute("SELECT id, domain_name, sales_lander, dns_provider, current_nameservers FROM domains WHERE domain_name = ?", (single_dom,)).fetchall()
        else:
            rows = conn.execute("SELECT id, domain_name, sales_lander, dns_provider, current_nameservers FROM domains WHERE status = 'Actif' ORDER BY domain_name ASC LIMIT ?", (limit,)).fetchall()
    finally:
        conn.close()

    checked = []
    ok_count = 0
    for r in rows:
        name = r['domain_name']
        # SEC-F5: centralized SSRF validation (webhook policy, fail-closed)
        # BEFORE any network call - domain names come from the database
        # and are user-influenced.
        try:
            ssrf.validate_public_url(f"https://{name}")
        except ValueError as ssrf_err:
            checked.append({
                'domain': name,
                'lander': r['sales_lander'] or 'none',
                'http_code': 0,
                'status': 'skipped_ssrf',
                'location': '',
                'error': 'Blocked by SSRF policy: ' + str(ssrf_err)[:160],
                'healthy': False
            })
            continue
        try:
            resp = requests.get(f"https://{name}", timeout=6, allow_redirects=False, headers={'User-Agent': 'DomainPortfolioCRM-Probe/1.0'})
            code = resp.status_code
            loc = resp.headers.get('Location') or ''
            healthy = code in (200, 301, 302, 307, 308)
            if healthy:
                ok_count += 1
            checked.append({
                'domain': name,
                'lander': r['sales_lander'] or 'none',
                'http_code': code,
                'location': loc[:140],
                'healthy': healthy
            })
        except Exception as e:
            checked.append({
                'domain': name,
                'lander': r['sales_lander'] or 'none',
                'http_code': 0,
                'error': str(e)[:120],
                'healthy': False
            })

    return jsonify({
        'success': True,
        'checked_count': len(checked),
        'healthy_count': ok_count,
        'results': checked
    })


@bp.route('/api/health')
def api_health():
    """Unauthenticated health probe (CapRover health-check)."""
    return jsonify({'success': True, 'app': 'domain-portfolio-crm',
                    'product': 'AssetCurators OS', 'version': '1.0.0',
                    'author': 'Hafid Baslam', 'license': 'PolyForm-Noncommercial-1.0.0',
                    'time': datetime.now(pytz.UTC).strftime('%Y-%m-%dT%H:%M:%SZ')})


@bp.route('/api/system/terminal-logs')
def api_system_terminal_logs():
    """Stream of captured lines (stdout/stderr/HTTP) from the active worker, masked.
    Params: level=ALL|ERROR|WARN|HTTP|CRON|SUCCESS|INFO, search=..., limit=300 (max 1000), since_id=0."""
    level = (request.args.get('level') or 'ALL').strip().upper()
    if level not in _TERMINAL_LEVELS:
        level = 'ALL'
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = int(request.args.get('limit') or 300)
    except (TypeError, ValueError):
        limit = 300
    limit = max(1, min(limit, 1000))
    try:
        since_id = int(request.args.get('since_id') or 0)
    except (TypeError, ValueError):
        since_id = 0
    with _TERMINAL_LOGS_LOCK:
        all_lines = list(APP_RUNTIME_LOGS)
    stats = {'total': len(all_lines), 'errors': 0, 'warnings': 0, 'http': 0, 'cron': 0,
             'success': 0, 'info': 0}
    for ln in all_lines:
        if ln['level'] == 'ERROR':
            stats['errors'] += 1
        elif ln['level'] == 'WARN':
            stats['warnings'] += 1
        elif ln['level'] == 'HTTP':
            stats['http'] += 1
        elif ln['level'] == 'CRON':
            stats['cron'] += 1
        elif ln['level'] == 'SUCCESS':
            stats['success'] += 1
        else:
            stats['info'] += 1
    filtered = [ln for ln in all_lines if ln['id'] > since_id]
    if level != 'ALL':
        filtered = [ln for ln in filtered if ln['level'] == level]
    if search:
        filtered = [ln for ln in filtered if search in ln['text'].lower() or search in ln['ts'].lower()]
    last_id = all_lines[-1]['id'] if all_lines else 0
    return jsonify({
        'success': True,
        'lines': filtered[-limit:],
        'last_id': last_id,
        'stats': stats,
        'log_file': 'logs/crm_app.log',
        'process_note': 'Active worker in-memory buffer + RotatingFileHandler persistence (5 MB x 3) in logs/crm_app.log'
    })


@bp.route('/api/system/terminal-logs/clear', methods=['POST'])
def api_system_terminal_logs_clear():
    """Clears the in-memory buffer (the logs/crm_app.log file stays on disk)."""
    with _TERMINAL_LOGS_LOCK:
        APP_RUNTIME_LOGS.clear()
    _terminal_store_line('[TERMINAL] Terminal buffer cleared by user (in-memory only; logs/crm_app.log kept on disk).', 'info')
    return jsonify({'success': True, 'message': 'Terminal buffer cleared (in-memory). On-disk log retained.'})


@bp.route('/api/system/terminal-logs/download')
def api_system_terminal_logs_download():
    """Downloads the logs/crm_app.log file (masked content, 5 MB x 3 rotation)."""
    if not os.path.exists(TERMINAL_LOG_FILE):
        return jsonify({'success': False, 'error': 'No log file on disk yet (logs/crm_app.log).'}), 404
    return send_file(TERMINAL_LOG_FILE, as_attachment=True, download_name='crm_app.log')

