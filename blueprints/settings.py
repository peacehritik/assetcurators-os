# -*- coding: utf-8 -*-
"""Blueprint settings: ui-preferences, overview, probe, pricing, config (.env overrides), txt (TXT records), backup-db, test-telegram - routes moved from app.py (bodies verbatim)."""

from flask import jsonify, request, send_file, session
from flask import Blueprint
from blueprints.alerts import api_telegram_test
from datetime import datetime
from registrars import RegistrarManager
from wino import AI_PROVIDERS
from wino import get_provider_api_key
from wino import get_provider_model
from wino import quotas as wino_quotas
from wino import status as wino_status
from wino import news_status as wino_news_status
import io
import json
import os
import pytz
import re
import requests
import services.config_store as CONFIG_STORE
import sqlite3
import tempfile
import time
# QA-P2 (2026-11-23): single NamecheapAdapter instance reused between
# /api/settings/overview calls. The _ip_cache (15 min) of _public_ip() is
# per instance: a fresh adapter per request made it useless and forced
# an external HTTP call (api.ipify.org + 2 fallbacks) on EVERY Settings
# tab load (measured: 5.1 s per live request vs 9 ms cached).
_NAMECHEAP_ADAPTER = None
from app import AFTERNIC, ATOM, CAPROVER, CLOUDFLARE, CUSTOM_MAIL, DATA_DIR, DB_PATH, DNRATER, HUB_DYNADOT, PURELYMAIL, SEDO, SELLERHUB, TYPESAFE, _APP_DIR, _MARKETPLACE_KEYS, _MAINTENANCE, _QUIESCING, _RESTORE_LOCK, _active_jobs_snapshot, _cloudflare_locked, _get_active_mail_transport, _get_custom_txts, _get_financial_defaults, _get_txt_overview, _inflight_mutations, _marketplace_txt, _refresh_env_secret_values, _resolve_txt_push_route, _save_custom_txts, _staging_consume, _staging_get, _staging_register, _tg_credentials, _validate_price_invariant, _validate_probe_base_url, _ensure_schema, app, audit_dns, get_app_table_count, get_db, row_to_dict, restore_feature_enabled, run_db_restore, telegram_configured
import app as _crm_module  # module-level globals (_QUIESCING, ...)
import services.db_registry as DB_REGISTRY
import services.db_restore as DB_RESTORE

bp = Blueprint('settings', __name__)

@bp.route('/api/settings/ui-preferences', methods=['GET'])
def api_settings_ui_preferences_get():
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT value FROM app_settings WHERE key = 'ui_portfolio_columns'")
        row = cursor.fetchone()
        columns = []
        if row and row['value']:
            try:
                columns = json.loads(row['value'])
            except Exception:
                columns = []
        if not isinstance(columns, list) or not columns:
            columns = [
                'domain', 'price', 'min_offer', 'afternic', 'sedo', 'atom',
                'spaceship', 'fruits', 'dynadot', 'status', 'cost', 'rtld',
                'dtld', 'views', 'renew', 'layout', 'lander', 'sale_method',
                'currency', 'category', 'purchase', 'registrar', 'exp_date', 'reg_date'
            ]
        cursor.execute("SELECT value FROM app_settings WHERE key = 'ui_portfolio_density'")
        row = cursor.fetchone()
        density = 'comfortable'
        if row and row['value']:
            if row['value'] in ('compact', 'comfortable', 'spacious'):
                density = row['value']
        return jsonify({'success': True, 'columns': columns, 'density': density})
    finally:
        conn.close()


@bp.route('/api/settings/ui-preferences', methods=['POST'])
def api_settings_ui_preferences_post():
    data = request.get_json(silent=True) or {}
    columns = data.get('columns', [])
    density = data.get('density', 'comfortable')
    if not isinstance(columns, list):
        return jsonify({'error': 'columns must be a list'}), 400
    if len(columns) > 30:
        return jsonify({'error': 'Maximum 30 columns allowed'}), 400
    ALLOWED_UI_COLUMNS = {
        'domain', 'price', 'min_offer', 'afternic', 'sedo', 'atom',
        'spaceship', 'fruits', 'dynadot', 'status', 'cost', 'rtld',
        'dtld', 'views', 'renew', 'layout', 'lander', 'sale_method',
        'currency', 'category', 'purchase', 'registrar', 'exp_date', 'reg_date',
        'display_name', 'folder',
        'decision', 'offers', 'dns_target', 'ns_lock'
    }
    valid_cols = [c for c in columns if isinstance(c, str) and c in ALLOWED_UI_COLUMNS]
    if not valid_cols:
        return jsonify({'error': 'At least one valid column name required'}), 400
    if density not in ('compact', 'comfortable', 'spacious'):
        return jsonify({'error': 'density must be one of: compact, comfortable, spacious'}), 400
    conn = get_db()
    try:
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('ui_portfolio_columns', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(valid_cols),)
        )
        conn.execute(
            "INSERT INTO app_settings (key, value) VALUES ('ui_portfolio_density', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (density,)
        )
        conn.commit()
        return jsonify({'success': True, 'columns': valid_cols, 'density': density})
    finally:
        conn.close()


def _restore_hostname():
    try:
        import socket
        return socket.gethostname() or 'unknown'
    except Exception:
        return 'unknown'


def _restore_system():
    try:
        import platform
        return '%s %s' % (platform.system(), platform.release())
    except Exception:
        return 'unknown'


@bp.route('/api/settings/overview')
def api_settings_overview():
    """Global diagnostic for the Settings tab: state of the 16 APIs, table_counts
    (P3-2: dynamic - derived from sqlite_master, internal sqlite_% tables
    excluded, so future migrations are reflected automatically), masked TXT
    variables, financial settings."""
    from registrars import (SpaceshipAdapter, NamecheapAdapter, UnstoppableAdapter,
                            DynadotAdapter, PorkbunAdapter, GoDaddyAdapter)
    conn = get_db()
    cursor = conn.cursor()
    
    # 1. Inventory count - DYNAMIC (P3-2): enumerate the real application
    #    tables from sqlite_master instead of a hardcoded list, so future
    #    migrations are reflected automatically. Internal sqlite_% tables
    #    (sqlite_sequence, sqlite_stat1, ...) are excluded. Table names come
    #    from sqlite_master (trusted, DB-owned) - the f-string COUNT is the
    #    same pattern the previous hardcoded list used.
    table_counts = {}
    # fetchall() first: reusing the SAME cursor for the inner COUNT while
    # iterating would reset the outer iteration (sqlite3 cursor semantics).
    for t_name in [r[0] for r in cursor.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name").fetchall()]:
        try:
            cnt = cursor.execute(f"SELECT COUNT(*) FROM {t_name}").fetchone()[0]
            table_counts[t_name] = cnt
        except Exception:
            table_counts[t_name] = 0

    # 1b. sent_emails inventory: total, per source, last send
    sent_emails_inv = {'count': table_counts.get('sent_emails', 0), 'by_source': {}, 'last_sent': None}
    try:
        for r in cursor.execute("SELECT source, COUNT(*) FROM sent_emails GROUP BY source"):
            sent_emails_inv['by_source'][r[0] or 'crm'] = r[1]
        last_row = cursor.execute(
            "SELECT id, from_email, to_email, subject, domain_name, source, sent_at "
            "FROM sent_emails ORDER BY sent_at DESC, id DESC LIMIT 1").fetchone()
        if last_row:
            sent_emails_inv['last_sent'] = {
                'id': last_row[0],
                'from_email': last_row[1],
                'to_email': last_row[2],
                'subject': (last_row[3] or '')[:120],
                'domain': last_row[4],
                'source': last_row[5],
                'sent_at': last_row[6]
            }
    except Exception:
        pass

    # 2. DNS presets
    presets = []
    try:
        cursor.execute("SELECT * FROM dns_presets")
        presets = [row_to_dict(r) for r in cursor.fetchall()]
    except Exception:
        pass

    # 3. Parametres financiers app_settings
    cursor.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
    cursor.execute("SELECT key, value FROM app_settings")
    db_settings = {r['key']: r['value'] for r in cursor.fetchall()}
    fin_defaults = _get_financial_defaults(conn)
    # VPS/CapRover security posture (names/states only, never a
    # key value) - captured BEFORE the connection is closed.
    try:
        security_posture = CONFIG_STORE.get_security_posture(conn)
    except Exception:
        security_posture = None
    conn.close()

    # 4. Diagnostic rapide des APIs
    do_probe = request.args.get('probe') == '1'
    apis = {}
    reg_map = {
        'spaceship': SpaceshipAdapter(),
        'dynadot': DynadotAdapter(),
        'namecheap': NamecheapAdapter(),
        'unstoppable': UnstoppableAdapter(),
        'porkbun': PorkbunAdapter(),
        'godaddy': GoDaddyAdapter()
    }
    for k, ad in reg_map.items():
        apis[k] = ad.check_api_status() if do_probe else {'status': 'configured' if ad.is_configured() else 'not_configured'}
    
    apis['afternic'] = AFTERNIC.check_api_status() if do_probe else {'status': 'configured' if AFTERNIC.is_configured() else 'not_configured'}
    apis['sellerhub'] = SELLERHUB.check_api_status() if do_probe else {'status': 'configured' if SELLERHUB.is_configured() else 'not_configured'}
    apis['atom'] = ATOM.check_api_status() if do_probe else {'status': 'configured' if ATOM.is_configured() else 'not_configured'}
    apis['sedo'] = SEDO.check_api_status() if do_probe else {'status': 'configured' if SEDO.is_configured() else 'not_configured'}
    apis['dynadot_v2'] = {'status': 'configured' if HUB_DYNADOT.is_configured() else 'not_configured'}
    apis['cloudflare'] = CLOUDFLARE.check_api_status() if do_probe else {'status': 'configured' if CLOUDFLARE.is_configured() else 'not_configured'}
    apis['purelymail'] = PURELYMAIL.check_api_status() if do_probe else {'status': 'configured' if PURELYMAIL.is_configured() else 'not_configured'}
    # Custom mail transport probe (SMTP+IMAP) - zero network without ?probe=1
    if do_probe:
        _cm_probe = CUSTOM_MAIL.test_connection()
        apis['custom_mail'] = {
            'status': 'ok' if _cm_probe.get('success') else 'error',
            'smtp': _cm_probe.get('smtp'),
            'imap': _cm_probe.get('imap'),
            'message': _cm_probe.get('message', '')
        }
    else:
        apis['custom_mail'] = {
            'status': 'configured' if CUSTOM_MAIL.is_configured() else 'not_configured',
            'active': CUSTOM_MAIL.is_active_provider()
        }
    
    saved_ai_p = db_settings.get('ai_provider')
    saved_ai_m = db_settings.get('ai_model')
    w_st = wino_status(saved_ai_p, saved_ai_m)
    ai_providers_data = (w_st.get('ai') or {}).get('providers') or {}
    for p_key, p_val in ai_providers_data.items():
        apis[f'ai_{p_key}'] = {
            'status': 'ok' if p_val.get('configured') else 'not_configured',
            'label': p_val.get('label'),
            'model': p_val.get('current_model') or 'not set (.env)'
        }
    apis['wino_news'] = {'status': 'ok' if any(v.get('configured') for v in w_st['news'].values()) else 'not_configured'}
    apis['telegram'] = {'status': 'ok' if telegram_configured() else 'not_configured'}
    apis['typesafe'] = TYPESAFE.check_api_status() if do_probe else {'status': 'configured' if TYPESAFE.is_configured() else 'not_configured', 'model': TYPESAFE.model}
    # DNRater valuation (on-demand, 30 coins/lookup): state from the local
    # configuration ONLY - zero network / zero coin (never calls /appraise).
    apis['dnrater'] = {'status': 'configured' if DNRATER.is_configured() else 'not_configured'}
    apis['caprover'] = CAPROVER.probe() if do_probe else {
        'status': 'configured' if CAPROVER.is_configured() else 'not_configured',
        'app_name': CAPROVER.lander_app,
    }

    # 5. TXT masquees
    def mask_txt(val):
        if not val:
            return ""
        s = str(val).strip()
        return s[:4] + "..." + s[-4:] if len(s) > 10 else "******"

    txt_records = {}
    for _mp_k in ('afternic', 'sedo', 'atom', 'spaceship', 'dynadot', 'unstoppable'):
        _t_obj = _marketplace_txt(_mp_k) or {}
        txt_records[_mp_k] = {
            'configured': bool(_t_obj.get('value')),
            'host': _t_obj.get('host') or os.getenv(f'{_mp_k.upper()}_VERIFY_TXT_HOST', '@').strip() or '@',
            'masked_value': mask_txt(_t_obj.get('value'))
        }

    server_ip = "127.0.0.1"
    try:
        global _NAMECHEAP_ADAPTER
        if _NAMECHEAP_ADAPTER is None:
            from registrars import NamecheapAdapter
            _NAMECHEAP_ADAPTER = NamecheapAdapter()
        server_ip = _NAMECHEAP_ADAPTER._public_ip()
    except Exception:
        pass

    # Active mail transport (hybrid custom/PurelyMail) + state of the
    # custom transport (passwords never exposed - hosts/users only).
    active_tr = _get_active_mail_transport()

    # Consolidated active mail transport for the tab 5 banner -
    # provider / label / SMTP+IMAP state / inbox_user. NO password:
    # only the active account identifier (PurelyMail or custom IMAP/SMTP).
    if active_tr.get('provider') == 'custom':
        active_inbox_user = (CUSTOM_MAIL.imap_user or CUSTOM_MAIL.smtp_user or '')
    else:
        active_inbox_user = (PURELYMAIL.resolve_inbox_user() or '')
    active_mail_transport = {
        'provider': active_tr.get('provider'),
        'label': active_tr.get('label'),
        'smtp_configured': CUSTOM_MAIL.is_smtp_configured(),
        'imap_configured': CUSTOM_MAIL.is_imap_configured(),
        'inbox_user': active_inbox_user,
    }

    return jsonify({
        'success': True,
        'security_posture': security_posture,
        'shadowed_env_keys': list((security_posture or {}).get('shadowed_env_keys') or []),
        'active_mail_transport': active_mail_transport,
        'table_counts': table_counts,
        # P3-2: authoritative dynamic count of the application tables
        # (internal sqlite_% tables excluded at the source).
        'table_count': len(table_counts),
        # Explicit list of the application tables of portfolio.db
        # (DB inspector of the Settings tab); sqlite_sequence (internal
        # table) excluded. 'sent_emails' and 'wino_custom_news' included.
        'tables': [{'name': n, 'count': c} for n, c in table_counts.items()],
        'dns_presets': presets,
        'apis': apis,
        'txt_records': txt_records,
        'server_ip': server_ip,
        # Aligned with _get_financial_defaults(conn): a single source of truth
        # (app_settings of portfolio.db then .env) for the displayed thresholds.
        'pricing_defaults': {
            'sellerhubMinOfferUsd': fin_defaults['sellerhubMinOfferUsd'],
            'defaultMinOfferUsd': fin_defaults['defaultMinOfferUsd'],
            'defaultFloorPriceUsd': fin_defaults['defaultFloorPriceUsd'],
            'defaultBuyNowUsd': fin_defaults['defaultBuyNowUsd'],
            'defaultTargetPriceUsd': fin_defaults['defaultTargetPriceUsd']
        },
        'purelymail_config': {
            'target_email_masked': mask_txt(PURELYMAIL.resolve_inbox_user() or PURELYMAIL.default_target_email),
            'inbox_user': PURELYMAIL.resolve_inbox_user(),
            'imap_ready': bool(PURELYMAIL.env_app_password or db_settings.get('purelymail_app_password') or PURELYMAIL.api_token),
            'mx_server': os.getenv("PURELYMAIL_MX_SERVER") or "mailserver.purelymail.com",
            'push_dkim': os.getenv("PURELYMAIL_PUSH_DKIM_DMARC", "1").strip() != "0",
            'account_credit': PURELYMAIL.check_account_credit() if do_probe else None
        },
        # Hybrid mail routing - active provider + state of the custom transport
        'mail_provider': active_tr['provider'],
        'mail_provider_label': active_tr['label'],
        'custom_mail_config': {
            'provider_env': (os.getenv('MAIL_PROVIDER', 'purelymail').strip().lower() or 'purelymail'),
            'active_provider': active_tr['provider'],
            'smtp_configured': CUSTOM_MAIL.is_smtp_configured(),
            'smtp_host': CUSTOM_MAIL.smtp_host or '',
            'smtp_port': CUSTOM_MAIL.smtp_port,
            'smtp_security': CUSTOM_MAIL.smtp_security,
            'smtp_user_masked': mask_txt(CUSTOM_MAIL.smtp_user),
            'from_email': CUSTOM_MAIL.smtp_from_email or '',
            'imap_configured': CUSTOM_MAIL.is_imap_configured(),
            'imap_host': CUSTOM_MAIL.imap_host or '',
            'imap_port': CUSTOM_MAIL.imap_port,
            'imap_security': CUSTOM_MAIL.imap_security,
            'imap_user_masked': mask_txt(CUSTOM_MAIL.imap_user),
            'sent_folder': CUSTOM_MAIL.imap_sent_folder or 'auto',
            'allow_local': CUSTOM_MAIL.allow_local
        },
        # sent_emails inventory (authoritative history of the Sent folder)
        'sent_emails': sent_emails_inv,
        # Factual description of the restore target
        # (Local workstation vs VPS/CapRover data volume) for the Settings
        # UI indicator. No secret material.
        'restore_target': {
            'hostname': _restore_hostname(),
            'system': _restore_system(),
            'data_dir': DATA_DIR,
            'db_path': DB_PATH,
            'external_data_dir': bool(os.environ.get('CRM_DATA_DIR', '').strip()),
            # HARDENING (task 7): server-side availability of the restore
            # EXECUTION (upload + confirm). The UI renders a disabled state
            # from this - it is a display of the server gate, not an
            # additional client-side control.
            'restore_enabled': restore_feature_enabled()[0],
            'restore_enabled_reason': restore_feature_enabled()[1],
            'maintenance': {'active': _MAINTENANCE.get('active'),
                            'reason': _MAINTENANCE.get('reason')},
        }
    })


@bp.route('/api/settings/probe/<connector>', methods=['POST'])
def api_settings_probe_single(connector):
    """Unit connection test measuring real latency and validating the key for any connector."""
    t0 = time.time()
    clean_k = str(connector or '').strip().lower()
    from registrars import (SpaceshipAdapter, NamecheapAdapter, UnstoppableAdapter,
                            DynadotAdapter, PorkbunAdapter, GoDaddyAdapter)
    reg_map = {
        'spaceship': SpaceshipAdapter(),
        'dynadot': DynadotAdapter(),
        'namecheap': NamecheapAdapter(),
        'unstoppable': UnstoppableAdapter(),
        'porkbun': PorkbunAdapter(),
        'godaddy': GoDaddyAdapter()
    }

    try:
        if clean_k in reg_map:
            res = reg_map[clean_k].check_api_status()
        elif clean_k in ('unstoppable_marketplace', 'ud_marketplace'):
            # UD marketplace probe (User API, read-only) -
            # dedicated check_marketplace_api_status method of UnstoppableAdapter.
            res = reg_map['unstoppable'].check_marketplace_api_status()
        elif clean_k == 'afternic':
            res = AFTERNIC.check_api_status()
        elif clean_k == 'sellerhub':
            res = SELLERHUB.check_api_status()
        elif clean_k == 'atom':
            res = ATOM.check_api_status()
        elif clean_k == 'sedo':
            res = SEDO.check_api_status()
        elif clean_k in ('dynadot_v2', 'dynadot_aftermarket'):
            if not HUB_DYNADOT.is_configured():
                res = {'status': 'not_configured', 'message': 'DYNADOT_API_KEY or Secret_Key_dynadot missing in .env'}
            else:
                try:
                    lst = HUB_DYNADOT.list_other_registrar_domains(page=1, page_size=1)
                    res = {'status': 'ok', 'message': 'Dynadot v2 HMAC connected', 'detail': 'Cryptographic signature valid'}
                except Exception as e:
                    res = {'status': 'error', 'message': str(e)[:140]}
        elif clean_k == 'cloudflare':
            res = CLOUDFLARE.check_api_status()
        elif clean_k == 'purelymail':
            res = PURELYMAIL.check_api_status()
        elif clean_k == 'caprover':
            res = CAPROVER.probe()
        elif clean_k == 'custom_mail':
            # Custom mail transport probe (SMTP + IMAP) -
            # CustomMailClient.test_connection(): connect + ehlo/starttls + login,
            # zero password exposed in the report.
            if not CUSTOM_MAIL.is_configured():
                res = {'status': 'not_configured', 'message': 'CUSTOM_SMTP_* / CUSTOM_IMAP_* not configured (Settings -> Configure)'}
            else:
                _probe_cm = CUSTOM_MAIL.test_connection()
                res = {
                    'status': 'ok' if _probe_cm.get('success') else 'error',
                    'message': _probe_cm.get('message', ''),
                    'detail': 'SMTP %s | IMAP %s' % (
                        (_probe_cm.get('smtp') or {}).get('status'),
                        (_probe_cm.get('imap') or {}).get('status'))
                }
        elif clean_k == 'telegram':
            tg_ok = telegram_configured()
            if not tg_ok:
                res = {'status': 'not_configured', 'message': 'TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID missing in .env'}
            else:
                # Read-only check (getMe): the global diagnostic no longer sends
                # a message in the chat at each probe. The explicit test send
                # stays available via /api/telegram/test and /api/settings/test-telegram.
                try:
                    tg_token, _ = _tg_credentials()
                    tg_resp = requests.get(f'https://api.telegram.org/bot{tg_token}/getMe', timeout=10)
                    tg_body = tg_resp.json() if tg_resp.status_code == 200 else {}
                    if tg_resp.status_code == 200 and tg_body.get('ok'):
                        me = tg_body.get('result') or {}
                        res = {'status': 'ok', 'message': 'Telegram bot token validated (getMe, read-only)',
                               'detail': f"Bot @{me.get('username') or 'unknown'}"}
                    else:
                        res = {'status': 'error',
                               'message': f"Telegram getMe failed (HTTP {tg_resp.status_code}: "
                                          f"{str(tg_body.get('description') or 'invalid token')[:80]})"}
                except Exception as e:
                    res = {'status': 'error', 'message': f'Telegram getMe error: {str(e)[:120]}'}
        elif clean_k == 'typesafe':
            res = TYPESAFE.check_api_status()
        elif clean_k in ('dnrater', 'ai_dnrater'):
            # DNRater valuation probe - 100% local, 0 coin: checks ONLY the
            # DNRATER_API_KEY configuration and NEVER calls /appraise (a live
            # appraisal costs 30 coins and is reserved to the explicit
            # on-demand endpoint and the assistant tool).
            _dnr_key = (os.getenv('DNRATER_API_KEY', '') or '').strip()
            if not _dnr_key:
                res = {'status': 'not_configured',
                       'message': 'DNRATER_API_KEY missing in .env (or Settings) - live valuations cost 30 coins each; '
                                  'the optional USDC x402 flow (base/solana) pays per lookup'}
            elif not _dnr_key.startswith('dnr_live_'):
                res = {'status': 'error',
                       'message': f'DNRATER_API_KEY present but unexpected format (expected dnr_live_..., got {_dnr_key[:4]}...)'}
            else:
                res = {'status': 'ok',
                       'message': 'DNRater API key configured (local check only - no /appraise call, 0 coin spent)',
                       'detail': 'Supported TLDs: ai, com, io, net, org, xyz'}
        elif clean_k in ('ai_gemini', 'gemini'):
            k = get_provider_api_key('gemini')
            m = get_provider_model('gemini')
            if not k:
                res = {'status': 'not_configured', 'message': 'GEMINI_API_KEY missing in .env'}
            elif not m:
                res = {'status': 'not_configured', 'message': 'GEMINI_MODEL missing in .env'}
            else:
                res = {'status': 'ok', 'message': 'Google Gemini configure', 'detail': f'Model: {m}'}
        elif clean_k in ('ai_openai', 'openai'):
            k = get_provider_api_key('openai')
            m = get_provider_model('openai')
            if not k:
                res = {'status': 'not_configured', 'message': 'OPENAI_API_KEY missing in .env'}
            elif not m:
                res = {'status': 'not_configured', 'message': 'OPENAI_MODEL missing in .env'}
            else:
                res = {'status': 'ok', 'message': 'OpenAI configure', 'detail': f'Model: {m}'}
        elif clean_k in ('ai_claude', 'claude', 'anthropic'):
            k = get_provider_api_key('claude')
            m = get_provider_model('claude')
            if not k:
                res = {'status': 'not_configured', 'message': 'ANTHROPIC_API_KEY missing in .env'}
            elif not m:
                res = {'status': 'not_configured', 'message': 'ANTHROPIC_MODEL missing in .env'}
            else:
                res = {'status': 'ok', 'message': 'Anthropic Claude configure', 'detail': f'Model: {m}'}
        elif clean_k in ('ai_deepseek', 'deepseek'):
            k = get_provider_api_key('deepseek')
            m = get_provider_model('deepseek')
            if not k:
                res = {'status': 'not_configured', 'message': 'DEEPSEEK_API_KEY missing in .env'}
            elif not m:
                res = {'status': 'not_configured', 'message': 'DEEPSEEK_MODEL missing in .env'}
            else:
                res = {'status': 'ok', 'message': 'DeepSeek configure', 'detail': f'Model: {m}'}
        elif clean_k in ('ai_custom', 'custom'):
            # Custom AI validation (OpenAI-compatible endpoint):
            # base URL + at least one model required, API KEY OPTIONAL (local
            # Ollama/LM Studio/llama.cpp/vLLM servers without auth). Form values
            # (test before saving) take precedence over .env; a sentinel mask
            # (4 bullets + last4) means "keep the existing value".
            body = request.get_json(silent=True) or {}
            base = str(body.get('base_url') or os.getenv('CUSTOM_AI_BASE_URL', '') or '').strip()
            k_form = str(body.get('api_key') or '').strip()
            if CONFIG_STORE._is_masked_sentinel(k_form, True):
                k_form = ''
            k = k_form or get_provider_api_key('custom')
            m = str(body.get('model') or get_provider_model('custom') or '').strip()
            if not base:
                res = {'status': 'not_configured', 'message': 'CUSTOM_AI_BASE_URL missing (form or .env)'}
            else:
                try:
                    ok_base = _validate_probe_base_url(base)
                except ValueError as ve:
                    ok_base, ssrf_err = None, str(ve)
                if not ok_base:
                    res = {'status': 'error', 'message': ssrf_err}
                elif not m:
                    res = {'status': 'not_configured', 'message': 'CUSTOM_AI_MODEL missing (1 model minimum)'}
                else:
                    try:
                        hdrs = {'Content-Type': 'application/json'}
                        if k:
                            hdrs['Authorization'] = f'Bearer {k}'
                        fr = requests.get(f"{ok_base.rstrip('/')}/models", headers=hdrs, timeout=8)
                        if fr.status_code == 200:
                            ids = [str(x.get('id')) for x in (fr.json().get('data') or []) if isinstance(x, dict) and x.get('id')]
                            mode = 'no key (local)' if not k else 'with key'
                            res = {'status': 'ok', 'message': f'Custom AI endpoint responding {mode}',
                                   'detail': f'Model: {m} — {len(ids)} model(s) expose(s): ' + ', '.join(sorted(ids)[:8])}
                        elif fr.status_code in (401, 403):
                            res = {'status': 'invalid_key', 'message': f'Custom AI /models HTTP {fr.status_code} - key rejected by the server'}
                        elif fr.status_code == 404:
                            res = {'status': 'ok', 'message': 'Custom AI /models not exposed — configuration ready (chat/completions expected)'}
                        else:
                            res = {'status': 'error', 'message': f'Custom AI /models HTTP {fr.status_code}'}
                    except Exception as e:
                        res = {'status': 'error', 'message': f'Custom AI unreachable: {str(e)[:120]}'}
        elif clean_k == 'wino_news':
            # builtins + Custom News APIs (100% dynamic denominator).
            news_st = wino_news_status()
            cfg_cnt = sum(1 for v in news_st.values() if v.get('configured'))
            res = {'status': 'ok' if cfg_cnt > 0 else 'not_configured', 'message': f'{cfg_cnt}/{len(news_st)} active news sources configured'}
        else:
            res = {'status': 'ok', 'message': f'Connector {clean_k} recognized'}
    except Exception as e:
        res = {'status': 'error', 'message': str(e)[:160]}

    latency_ms = max(1, int((time.time() - t0) * 1000))
    res['connector'] = clean_k
    res['latency_ms'] = latency_ms
    res['success'] = res.get('status') in ('ok', 'configured')
    return jsonify(res)


@bp.route('/api/settings/pricing', methods=['POST'])
def api_settings_save_pricing():
    data = request.json or {}
    conn = get_db()
    try:
        current = _get_financial_defaults(conn)
        mapping = [
            ('sellerhub_min_floor', 'sellerhubMinOfferUsd', data.get('sellerhubMinOfferUsd')),
            ('default_min_offer', 'defaultMinOfferUsd', data.get('defaultMinOfferUsd')),
            ('default_floor', 'defaultFloorPriceUsd', data.get('defaultFloorPriceUsd')),
            ('default_bin', 'defaultBuyNowUsd', data.get('defaultBuyNowUsd')),
            ('default_target', 'defaultTargetPriceUsd', data.get('defaultTargetPriceUsd')),
        ]
        parsed = {}
        merged = dict(current)
        for db_k, json_k, raw in mapping:
            if raw is not None:
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    return jsonify({'success': False, 'error': f'{json_k} must be a valid number'}), 400
                if val <= 0:
                    return jsonify({'success': False, 'error': f'{json_k} must be > 0'}), 400
                parsed[db_k] = val
                merged[json_k] = val
        ok_inv, err_inv = _validate_price_invariant(
            merged['defaultMinOfferUsd'],
            merged['defaultFloorPriceUsd'],
            merged['defaultBuyNowUsd'],
            merged['defaultTargetPriceUsd'],
        )
        if not ok_inv:
            return jsonify({'success': False, 'error': err_inv}), 400
        cursor = conn.cursor()
        cursor.execute("CREATE TABLE IF NOT EXISTS app_settings (key TEXT PRIMARY KEY, value TEXT)")
        for db_k, val in parsed.items():
            cursor.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (db_k, str(val)))
        conn.commit()
        return jsonify({'success': True, 'message': 'Financial parameters saved in app_settings (portfolio.db)'})
    finally:
        conn.close()


@bp.route('/api/settings/config')
def api_config_overview():
    """GET - Returns the masked overview of the whole configurable settings."""
    conn = get_db()
    try:
        overview = CONFIG_STORE.get_ui_config_overview(conn)
        env_path = os.path.join(_APP_DIR, '.env')
        items = {}
        for group_name, entries in overview.items():
            # Ignore non-list values (e.g. "security_posture")
            if not isinstance(entries, list):
                continue
            for entry in entries:
                items[entry["key"]] = {k2: v2 for k2, v2 in entry.items() if k2 != "label" or True}
        env_exists = os.path.isfile(env_path)
        env_writable = os.access(env_path, os.W_OK) if env_exists else False
        return jsonify({
            'success': True,
            'groups': overview,
            'items': items,
            'env_file_exists': env_exists,
            'env_file_writable': env_writable,
        })
    finally:
        conn.close()


@bp.route('/api/settings/config', methods=['POST'])
def api_config_save():
    """POST - Updates the configuration via UI; encrypts the secrets."""
    data = request.get_json(silent=True) or {}
    raw_updates = data.get('updates')
    updates = {}
    if isinstance(raw_updates, dict):
        updates = raw_updates
    elif isinstance(raw_updates, list):
        for item in raw_updates:
            if isinstance(item, dict) and item.get('key'):
                updates[str(item['key']).strip()] = item.get('value', '')
    if not updates:
        return jsonify({'success': False, 'error': 'updates must be a non-empty dictionary or list of {key, value} items'}), 400

    # sync_to_env is passed AS IS (passthrough):
    #   - explicit bool (true/false) -> respected as-is;
    #   - absent/invalid (None) -> default: sync active locally,
    #     DISABLED on VPS/container (is_vps_or_container_env in save_ui_config).
    env_path = os.path.join(_APP_DIR, '.env')
    _raw_sync = data.get('sync_to_env', None)
    sync_to_env = _raw_sync if isinstance(_raw_sync, bool) else None
    conn = get_db()
    try:
        results = CONFIG_STORE.save_ui_config(
            conn, updates, sync_to_env=sync_to_env, env_path=env_path,
            master_key=app.secret_key,
        )
        # Commit the config changes BEFORE audit logging (audit is non-blocking)
        try:
            conn.commit()
        except Exception:
            pass  # autocommit mode — no-op, harmless
        # Check for unknown keys -> 400
        unknown = [k for k, v in results.items() if v == 'unknown-key']
        if unknown:
            return jsonify({'success': False, 'error': f"Unknown keys: {', '.join(unknown)}"}), 400
        _refresh_env_secret_values()

        # Audit log non sensible
        changed_keys = [k for k, v in results.items() if v == 'ok']
        if changed_keys:
            # Fix for a latent bug - the previous INSERT did not set
            # timestamp (NOT NULL) and failed silently.
            audit_dns(conn, 0, 'config_updated', 'System',
                      {'keys': changed_keys, 'sync_to_env': sync_to_env}, 'SUCCESS')

        # Return overview
        overview = CONFIG_STORE.get_ui_config_overview(conn)
        return jsonify({
            'success': True,
            'results': results,
            'groups': overview,
            'synced_to_env': sync_to_env,
        })
    finally:
        conn.close()


@bp.route('/api/settings/config/clear', methods=['POST'])
def api_config_clear():
    """POST - Removes a UI override and restores the boot snapshot value."""
    data = request.get_json(silent=True) or {}
    key = (data.get('key') or '').strip()
    if not key:
        return jsonify({'success': False, 'error': 'key required'}), 400

    conn = get_db()
    try:
        rc = CONFIG_STORE.clear_ui_override(conn, key)
        if rc == 'unknown-key':
            return jsonify({'success': False, 'error': f'Unknown key: {key}'}), 400
        try:
            conn.commit()
        except Exception:
            pass
        _refresh_env_secret_values()

        overview = CONFIG_STORE.get_ui_config_overview(conn)
        return jsonify({'success': True, 'groups': overview})
    finally:
        conn.close()


@bp.route('/api/settings/txt')
def api_txt_get():
    """GET - Returns the state of the TXT records of all marketplaces."""
    conn = get_db()
    try:
        return jsonify({'success': True, **_get_txt_overview(conn)})
    finally:
        conn.close()


@bp.route('/api/settings/txt', methods=['POST'])
def api_txt_save():
    """POST — Met a jour les TXT records marketplace + custom TXTs."""
    data = request.get_json(silent=True) or {}
    # Same passthrough as /api/settings/config (explicit bool respected,
    # absent/invalid -> local/VPS default in save_ui_config).
    env_path = os.path.join(_APP_DIR, '.env')
    _raw_sync = data.get('sync_to_env', None)
    sync_to_env = _raw_sync if isinstance(_raw_sync, bool) else None

    conn = get_db()
    try:
        # Update individual TXT fields — compat 2 formes de payload :
        #   batch   : {host: {mp: v, ...}, value: {mp: v, ...}}
        #   unitaire: {marketplace: mp, host: "@", value: "..."} (table interactive)
        host_map = data.get('host')
        val_map = data.get('value')
        _mp_single = (data.get('marketplace') or '').lower()
        if isinstance(host_map, str) and _mp_single:
            host_map = {_mp_single: host_map}
        elif not isinstance(host_map, dict):
            host_map = {}
        if isinstance(val_map, str) and _mp_single:
            val_map = {_mp_single: val_map}
        elif not isinstance(val_map, dict):
            val_map = {}
        updates = {}
        for mp in _MARKETPLACE_KEYS:
            host_key = f"{mp.upper()}_VERIFY_TXT_HOST"
            val_key = f"{mp.upper()}_VERIFY_TXT_VALUE"
            h = host_map.get(mp, '')
            v = val_map.get(mp, '')
            if h:
                updates[host_key] = h
            if v:
                updates[val_key] = v

        # Also accepts the marketplace_txts shape {mp: {host, value}}
        # sent by the frontend - converted to the *_VERIFY_TXT_HOST/VALUE keys.
        mp_env_map = {
            'afternic': ('AFTERNIC_VERIFY_TXT_HOST', 'AFTERNIC_VERIFY_TXT_VALUE'),
            'spaceship': ('SPACESHIP_VERIFY_TXT_HOST', 'SPACESHIP_VERIFY_TXT_VALUE'),
            'sellerhub': ('SPACESHIP_VERIFY_TXT_HOST', 'SPACESHIP_VERIFY_TXT_VALUE'),
            'atom': ('ATOM_VERIFY_TXT_HOST', 'ATOM_VERIFY_TXT_VALUE'),
            'sedo': ('SEDO_VERIFY_TXT_HOST', 'SEDO_VERIFY_TXT_VALUE'),
            'dynadot': ('DYNADOT_VERIFY_TXT_HOST', 'DYNADOT_VERIFY_TXT_VALUE'),
            'unstoppable': ('UNSTOPPABLE_VERIFY_TXT_HOST', 'UNSTOPPABLE_VERIFY_TXT_VALUE'),
        }
        mp_txts = data.get('marketplace_txts')
        if isinstance(mp_txts, dict):
            updates = dict(updates) if isinstance(updates, dict) else {}
            for mp_k, mp_v in mp_txts.items():
                k_low = str(mp_k or '').strip().lower()
                if k_low in mp_env_map and isinstance(mp_v, dict):
                    hk, vk = mp_env_map[k_low]
                    if 'host' in mp_v:
                        updates[hk] = str(mp_v.get('host') or '').strip() or '@'
                    if 'value' in mp_v:
                        updates[vk] = str(mp_v.get('value') or '').strip()

        if updates:
            CONFIG_STORE.save_ui_config(
                conn, updates, sync_to_env=sync_to_env, env_path=env_path,
                master_key=app.secret_key,
            )
            # New TXT values enter the log masking pool
            # immediately (without waiting for a restart).
            _refresh_env_secret_values()

        # Custom TXTs
        custom = data.get('custom_txts')
        if custom is not None:
            if not isinstance(custom, list):
                return jsonify({'success': False, 'error': 'custom_txts must be a list'}), 400
            if len(custom) > 20:
                return jsonify({'success': False, 'error': 'Max 20 custom TXT entries'}), 400
            validated = []
            for entry in custom:
                if not isinstance(entry, dict):
                    return jsonify({'success': False, 'error': 'Each custom entry must be an object'}), 400
                h = (entry.get('host') or '').strip()
                v = (entry.get('value') or '').strip()
                if not h or not v:
                    return jsonify({'success': False, 'error': 'host and value are required for each custom entry'}), 400
                if len(h) > 255 or len(v) > 512:
                    return jsonify({'success': False, 'error': 'host <= 255 car, value <= 512 car'}), 400
                validated.append({'host': h, 'value': v})
            _save_custom_txts(conn, validated)

        try:
            conn.commit()
        except Exception:
            pass
        return jsonify({'success': True, 'synced_to_env': sync_to_env, **_get_txt_overview(conn)})
    finally:
        conn.close()


@bp.route('/api/settings/txt/push-batch', methods=['POST'])
def api_txt_push_batch():
    """POST - Push TXT records in bulk across multiple domains (read-only if dry_run)."""
    data = request.get_json(silent=True) or {}
    domains_input = data.get('domains', data.get('domain_ids', []))
    scope = (data.get('scope') or '').strip()
    marketplaces_list = data.get('marketplaces') or []
    include_custom = bool(data.get('include_custom', False))
    dry_run = bool(data.get('dry_run', False))

    conn = get_db()
    cursor = conn.cursor()
    try:
        # Collect domain IDs
        domain_ids = []
        # Enforce max 50 domains BEFORE any DB lookup
        if isinstance(domains_input, list) and scope != 'all_active':
            if len(domains_input) > 50:
                return jsonify({
                    'success': False,
                    'error': 'Max 50 domains per batch (received: {})'.format(len(domains_input))
                }), 400
        if scope == 'all_active':
            cursor.execute(
                "SELECT id FROM domains WHERE status NOT IN ('Vendu', 'Hidden') ORDER BY id LIMIT 50"
            )
            domain_ids = [r['id'] for r in cursor.fetchall()]
        elif isinstance(domains_input, list):
            for d in domains_input:
                # Accepts a dict {'domain_name': ...} in addition to int/str
                if isinstance(d, dict) and d.get('domain_name'):
                    d = d['domain_name']
                if isinstance(d, int):
                    domain_ids.append(d)
                elif isinstance(d, str):
                    d = d.strip()
                    if d:
                        # Case-insensitive lookup
                        cursor.execute("SELECT id FROM domains WHERE LOWER(domain_name) = LOWER(?)", (d,))
                        r = cursor.fetchone()
                        if r:
                            domain_ids.append(r['id'])
        else:
            return jsonify({'success': False, 'error': 'domains must be a list or scope=all_active'}), 400

        if len(domain_ids) > 50:
            return jsonify({'success': False, 'error': 'Max 50 domains per batch'}), 400

        # Determine target marketplaces
        if not marketplaces_list:
            # Use all configured marketplaces
            configured = []
            for mp in _MARKETPLACE_KEYS:
                val_key = f"{mp.upper()}_VERIFY_TXT_VALUE"
                row = conn.execute(
                    "SELECT value FROM app_settings WHERE key = ?", (f'cfg:{val_key}',)
                ).fetchone()
                if row and row[0]:
                    configured.append(mp)
            if not configured:
                configured = list(_MARKETPLACE_KEYS)
            marketplaces_list = configured

        # Collect TXT records per marketplace
        # Resolution via _get_txt_overview (cfg:* priority in app_settings
        # with decryption, fallback os.environ/.env) - not the raw read
        # of cfg:* keys (which did not see the .env fallback) anymore.
        ov = _get_txt_overview(conn)
        mp_txts_map = ov.get('marketplace_txts') or {}
        txt_records = {}
        for mp in marketplaces_list:
            info = mp_txts_map.get(mp) or {}
            if info.get('configured'):
                txt_records[mp] = {'host': (info.get('host') or '@'), 'value': info.get('value')}

        if include_custom:
            custom = _get_custom_txts(conn)
            for c in custom:
                if c.get('host') and c.get('value'):
                    txt_records[f"custom_{c['host']}"] = c

        if not txt_records:
            return jsonify({
                'success': False,
                'error': 'No TXT records configured for the selected marketplaces. Configure your TXT records first in /api/settings/txt',
            }), 400

        # Collect domains
        if domain_ids:
            cursor.execute("SELECT id, domain_name, registrar, current_nameservers, dns_provider, ns_locked, records_unlocked FROM domains WHERE id IN ({})".format(
                ','.join('?' * len(domain_ids))), domain_ids
            )
        else:
            cursor.execute("SELECT id, domain_name, registrar, current_nameservers, dns_provider, ns_locked, records_unlocked FROM domains WHERE 1=0")
        rows = cursor.fetchall()

        push_results = []
        cf_count = reg_count = man_count = 0
        for row in rows:
            did = row['id']
            dname = row['domain_name']
            reg = row['registrar'] or ''

            # NS-aware route: the authoritative DNS provider (actual
            # nameservers) wins over the domains.registrar label, so a domain
            # labelled for one registrar but delegated to another (e.g. UD
            # label + Spaceship nameservers) receives its TXT records on the
            # real DNS server.
            route, route_provider, action = _resolve_txt_push_route(cursor, did, reg)
            if route == 'cloudflare':
                cf_count += 1
            elif route == 'registrar':
                reg_count += 1
            else:
                man_count += 1

            # dry_run = NO DNS write, 'dry_run' status + routing
            plan = {
                'domain': dname,
                'domain_id': did,
                'domain_name': dname,
                'registrar': reg,
                'on_cloudflare': route == 'cloudflare',
                'route_provider': route_provider,
                'route': route,
                'status': 'dry_run',
                'details': 'Dry run: {} TXT record(s) routed via {} ({})'.format(
                    len(txt_records), route,
                    'Cloudflare' if route == 'cloudflare' else (route_provider or 'Manual')),
                'txt_records': txt_records,
                'action': action,
            }
            push_results.append(plan)

        # Actual push (non dry_run) — execute API calls
        if not dry_run:
            for plan in push_results:
                dname = plan['domain_name']
                pushed, errors = 0, []

                if plan['route'] == 'cloudflare':
                    if not CLOUDFLARE.is_configured():
                        plan['status'] = 'skipped'
                        plan['details'] = 'Cloudflare not configured (CF_API_TOKEN) - manual registration required'
                    else:
                        for mp_key, txt in plan['txt_records'].items():
                            try:
                                CLOUDFLARE.ensure_txt_record(dname, txt['host'], txt['value'], 300)
                                pushed += 1
                            except Exception as e:
                                errors.append('{}: {}'.format(mp_key, str(e)[:80]))
                elif plan['route'] == 'registrar':
                    adapter = RegistrarManager.get_adapter(plan.get('route_provider') or plan['registrar'])
                    if adapter is None or not adapter.is_configured() or not hasattr(adapter, 'add_dns_record'):
                        plan['status'] = 'skipped'
                        plan['details'] = "Registrar '{}' without an add_dns_record method - manual registration required".format(plan['registrar'])
                    else:
                        for mp_key, txt in plan['txt_records'].items():
                            try:
                                adapter.add_dns_record(dname, 'TXT', txt['host'], txt['value'], 300)
                                pushed += 1
                            except Exception as e:
                                errors.append('{}: {}'.format(mp_key, str(e)[:80]))
                else:
                    plan['status'] = 'manual'
                    plan['details'] = 'No active DNS API (Cloudflare or registrar) — manual record entry required'
                    continue

                if plan['status'] == 'dry_run':
                    plan['status'] = 'ok' if not errors else 'partial'
                    plan['details'] = '{}/{} TXT pushed'.format(pushed, len(plan['txt_records']))
                    if errors:
                        plan['details'] += ' — erreurs: ' + '; '.join(errors[:3])

            conn.commit()

            # Audit log - timestamp set explicitly (NOT NULL column;
            # the previous INSERT failed silently).
            try:
                conn.execute(
                    "INSERT INTO dns_audit_logs (domain_id, action_type, provider, details, status, timestamp) "
                    "VALUES (?, 'txt_batch_push', ?, ?, ?, ?)",
                    (0, 'System',
                     "Bulk TXT push ({} records) x {} domain(s): {}".format(
                         len(txt_records), len(push_results),
                         json.dumps({'domain_ids': [r['domain_id'] for r in push_results],
                                     'statuses': [r['status'] for r in push_results]}, ensure_ascii=False)),
                     'SUCCESS',
                     datetime.now(pytz.UTC).strftime('%Y-%m-%d %H:%M:%S')),
                )
                conn.commit()
            except Exception:
                pass

        # Per-route summary (expected by runTxtBatchPush on the frontend)
        summary = {
            'total': len(push_results),
            'cloudflare_count': cf_count,
            'registrar_count': reg_count,
            'manual_count': man_count,
        }
        return jsonify({
            'success': True,
            'dry_run': dry_run,
            'processed': len(push_results),
            'summary': summary,
            'results': push_results,
        })
    finally:
        conn.close()


def _sanitize_backup_copy(db_path: str, strip_pii: bool = False) -> None:
    """Returns a "safe" copy of portfolio.db (shareable, without secrets).

    - Removes from app_settings: secret_key, admin_password_hash,
      purelymail_app_password, admin_user, AND every non-cfg: key whose
      name looks like a credential (webhook / password / secret / token)
      - e.g. alert_slack_webhook_url, watchlist_discord_webhook_url.
    - Replaces the encrypted cfg:* values with [REDACTED_ENCRYPTED_SECRET]
      (enc:v1:/enc:v2:/enc:v3: prefix) - the vault stays, but not the
      encrypted keys.
    - Clears wino_custom_news.api_key_enc (if the table exists).
    - strip_pii=True additionally purges PII (leads, sent_emails,
      assistant_messages) and blanks the buyer columns of offers /
      domain_sales.
    - Rebuilds the final file with VACUUM INTO (a fresh file with no
      freelist pages) so NO deleted secret bytes can survive anywhere in
      the binary, then forces journal_mode=DELETE (no -wal/-shm).
    """
    conn = sqlite3.connect(db_path, timeout=30.0)
    try:
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute(
            "DELETE FROM app_settings WHERE key IN "
            "('secret_key', 'admin_password_hash', 'purelymail_app_password', 'admin_user') "
            "OR (key NOT LIKE 'cfg:%' AND (LOWER(key) LIKE '%webhook%' "
            "OR LOWER(key) LIKE '%password%' OR LOWER(key) LIKE '%secret%' "
            "OR LOWER(key) LIKE '%token%'))"
        )
        conn.execute(
            "UPDATE app_settings SET value = '[REDACTED_ENCRYPTED_SECRET]' "
            "WHERE key LIKE 'cfg:%' AND value LIKE 'enc:%'"
        )
        if strip_pii:
            for _t in ('leads', 'sent_emails', 'assistant_messages'):
                if _table_exists(conn, _t):
                    conn.execute("DELETE FROM %s" % _t)
            for _stmt in (
                "UPDATE offers SET buyer_name = NULL, buyer_email = NULL, "
                "buyer_phone = NULL, buyer_ip = NULL",
                "UPDATE domain_sales SET buyer_info = NULL",
            ):
                try:
                    conn.execute(_stmt)
                except sqlite3.Error:
                    pass  # column/table not in this schema version
        has_news = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='wino_custom_news'"
        ).fetchone()
        if has_news:
            conn.execute("UPDATE wino_custom_news SET api_key_enc = NULL")
        conn.commit()
    finally:
        conn.close()

    # Rebuild a fresh file WITHOUT freelist pages (VACUUM INTO): DELETE
    # above leaves the original pages (and their secret bytes) in the
    # freelist until overwritten - a shareable copy must not carry them.
    vacuum_path = db_path + '.vac'
    try:
        conn = sqlite3.connect(db_path, timeout=30.0)
        try:
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.execute("VACUUM INTO ?", (vacuum_path,))
        finally:
            conn.close()
        os.replace(vacuum_path, db_path)
    finally:
        try:
            if os.path.exists(vacuum_path):
                os.remove(vacuum_path)
        except OSError:
            pass


def _table_exists(conn, name: str) -> bool:
    try:
        return bool(conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone())
    except sqlite3.Error:
        return False


@bp.route('/api/settings/backup-db')
def api_settings_backup_db():
    """Downloads a consistent binary copy (Online Backup API, WAL compatible)
    of portfolio.db (Local & VPS).

    Two modes:
      - ?mode=safe (default): copy WITHOUT secrets - removes secret_key /
        admin_password_hash / purelymail_app_password / admin_user and every
        non-cfg webhook/password/secret/token key, redacts the encrypted
        cfg:* values (enc:...) to [REDACTED_ENCRYPTED_SECRET] and clears
        wino_custom_news.api_key_enc. Rebuilt via VACUUM INTO (no freelist
        residue). ?strip_pii=1 additionally purges PII (leads, sent_emails,
        assistant_messages, buyer columns). File: portfolio_safe_backup_{ts}.db.
      - ?mode=full: complete copy (enc:v2:/enc:v3: secrets included) for restore.
        File: portfolio_backup_{ts}.db.
    The live file is NEVER sent as-is: transactional snapshot to a temporary
    file deleted in finally before the download."""
    mode = (request.args.get('mode') or 'safe').strip().lower()
    if mode not in ('safe', 'full'):
        return jsonify({'error': "mode must be 'safe' or 'full'"}), 400
    strip_pii = str(request.args.get('strip_pii', '')).strip().lower() in ('1', 'true', 'yes')
    if not os.path.isfile(DB_PATH):
        return jsonify({'error': 'portfolio.db file not found'}), 404
    ts = datetime.now(pytz.UTC).strftime('%Y%m%d_%H%M%S')
    prefix = 'portfolio_safe_backup_' if mode == 'safe' else 'portfolio_backup_'
    tmp_fd, tmp_path = tempfile.mkstemp(prefix=f'{prefix}{ts}_', suffix='.db')
    os.close(tmp_fd)
    try:
        src_conn = sqlite3.connect(f'file:{os.path.abspath(DB_PATH)}?mode=ro', uri=True, timeout=30.0)
        dst_conn = sqlite3.connect(tmp_path, timeout=30.0)
        try:
            src_conn.backup(dst_conn)
        finally:
            src_conn.close()
            dst_conn.close()
        if mode == 'safe':
            _sanitize_backup_copy(tmp_path, strip_pii=strip_pii)
        with open(tmp_path, 'rb') as f:
            buf = io.BytesIO(f.read())
        buf.seek(0)
    finally:
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception:
            pass
    return send_file(
        buf,
        as_attachment=True,
        download_name=f'{prefix}{ts}.db',
        mimetype='application/x-sqlite3'
    )


# =====================================================================
# Two-stage upload / restore + restore history + server-side backup
# management. Pure logic: services/db_restore.py.
# Design: PROGRESS.md "Phase 1 - Restore architecture decision".
# =====================================================================
import secrets as _restore_secrets

_RESTORE_CONFIRM_PHRASE = 'RESTORE DATABASE'
_RESTORE_MAX_MB_DEFAULT = 256


def _restore_max_bytes():
    try:
        return max(1, int(os.environ.get('CRM_RESTORE_MAX_MB', _RESTORE_MAX_MB_DEFAULT))) * 1024 * 1024
    except (TypeError, ValueError):
        return _RESTORE_MAX_MB_DEFAULT * 1024 * 1024


def _target_secret_key():
    """The key the TARGET server uses for the enc:v2 vault after a restore:
    env SECRET_KEY when set (mandatory in production), else the CURRENT
    production DB's app_settings.secret_key (development mode), else None
    (a fresh install will adopt the key stored inside the restored DB)."""
    env_secret = os.environ.get('SECRET_KEY', '').strip()
    if env_secret:
        return env_secret
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT value FROM app_settings WHERE key = 'secret_key'").fetchone()
        return (str(row[0]).strip() if row and row[0] else None)
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _remove_staged(path):
    try:
        if path and os.path.isfile(path):
            os.remove(path)
    except OSError:
        pass


def _burn_staging(token, user, staged_path):
    """Terminal rejection: consume the single-use token AND delete the
    staged file (the operator must upload again). Used for definitive
    failures (bad phrase, changed/corrupt file, incompatible secrets) -
    NOT for transient rejections (active jobs, concurrent restore)."""
    _staging_consume(token, user)
    _remove_staged(staged_path)


@bp.route('/api/settings/restore-db', methods=['POST'])
def api_settings_restore_db():
    """Stage 1: upload + validate + stage (the production DB is NOT touched).

    Returns a single-use restore token (30 min, bound to this session), a
    full preview of the uploaded database (real counts, never hardcoded)
    and the secret-encryption compatibility verdict. Hard failures (bad
    header, corrupt file, FK violations, missing required tables) are
    rejected here - before any restore token exists.

    HARDENING (task 7): the restore EXECUTION is gated server-side
    (restore_feature_enabled): 503 restore_disabled when off. Non-
    destructive endpoints (history, backups) are never gated."""
    enabled, reason = restore_feature_enabled()
    if not enabled:
        return jsonify({'success': False, 'error': 'restore_disabled',
                        'message': 'Database restore is disabled on this '
                                   'server: %s' % reason,
                        'restore_enabled': False}), 503
    if 'file' not in request.files:
        return jsonify({'success': False, 'error': 'no_file',
                        'message': 'No file received (expected field: "file").'}), 400
    f = request.files['file']
    original_name = (f.filename or '').strip()
    ext = os.path.splitext(original_name)[1].lower()
    if ext not in DB_RESTORE.SUPPORTED_EXTENSIONS:
        return jsonify({'success': False, 'error': 'unsupported_format',
                        'message': 'Unsupported file format. Supported: .db, .sqlite, .sqlite3.'}), 400
    max_bytes = _restore_max_bytes()
    if request.content_length and request.content_length > max_bytes:
        return jsonify({'success': False, 'error': 'file_too_large',
                        'message': 'The file exceeds the maximum size of %d MB.'
                                   % (max_bytes // (1024 * 1024))}), 413

    staging_dir = DB_RESTORE.staging_dir_for(DATA_DIR)
    os.makedirs(staging_dir, exist_ok=True)
    token = _restore_secrets.token_urlsafe(16)
    staged_path = os.path.join(staging_dir, token + '.db')
    size = 0
    too_large = False
    try:
        with open(staged_path, 'wb') as out:
            while True:
                chunk = f.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    too_large = True
                    break
                out.write(chunk)
    except OSError:
        _remove_staged(staged_path)
        return jsonify({'success': False, 'error': 'storage_error',
                        'message': 'The server could not store the uploaded file.'}), 500
    if too_large:
        _remove_staged(staged_path)
        return jsonify({'success': False, 'error': 'file_too_large',
                        'message': 'The file exceeds the maximum size of %d MB.'
                                   % (max_bytes // (1024 * 1024))}), 413
    if size == 0:
        _remove_staged(staged_path)
        return jsonify({'success': False, 'error': 'empty_file',
                        'message': 'The uploaded file is empty.'}), 400

    try:
        res = DB_RESTORE.validate_sqlite_file(staged_path)
    except DB_RESTORE.RestoreError as e:
        _remove_staged(staged_path)
        return jsonify({'success': False, 'error': e.code,
                        'message': e.message, **(e.extra or {})}), e.status

    sha = DB_RESTORE.sha256_file(staged_path)
    compat = DB_RESTORE.check_secret_compatibility(staged_path, _target_secret_key())
    preview = dict(res['preview'])
    preview.update({
        'filename': original_name,
        'size': size,
        'sha256': sha,
        'sqlite_version': sqlite3.sqlite_version,
        'file_modified': datetime.fromtimestamp(
            os.path.getmtime(staged_path), pytz.UTC).isoformat(),
    })
    _staging_register(token, {
        'path': staged_path,
        'sha256': sha,
        'size': size,
        'user': session.get('user') or 'authed',
        'created_at': time.time(),
        'filename': original_name,
    })
    return jsonify({
        'success': True,
        'restore_token': token,
        'preview': preview,
        'secret_compat': compat,
        'max_mb': max_bytes // (1024 * 1024),
        'ttl_seconds': DB_RESTORE.TOKEN_TTL_SECONDS,
    })


@bp.route('/api/settings/restore-db/confirm', methods=['POST'])
def api_settings_restore_db_confirm():
    """Stage 2: explicit confirmation + controlled restore.

    Verifies, in order: staged token (single-use, TTL, same operator) ->
    typed confirmation phrase -> staged file hash unchanged -> fresh
    integrity validation -> secret compatibility (optional explicit
    re-encryption) -> no active jobs (409 with their identifiers) ->
    restore lock (one at a time). Only then the quiesce + swap protocol
    (run_db_restore) runs. The staged file is deleted on every exit path.

    HARDENING (task 7): gated server-side like the upload (503
    restore_disabled when the feature is off). The check happens BEFORE any
    token handling: a disabled feature never consumes a token."""
    enabled, reason = restore_feature_enabled()
    if not enabled:
        return jsonify({'success': False, 'error': 'restore_disabled',
                        'message': 'Database restore is disabled on this '
                                   'server: %s' % reason,
                        'restore_enabled': False}), 503
    d = request.get_json(silent=True) or {}
    token = (d.get('token') or '').strip()
    phrase = d.get('confirm_phrase') or ''
    want_reencrypt = bool(d.get('reencrypt_secrets'))
    user = session.get('user') or 'authed'
    if not token:
        return jsonify({'success': False, 'error': 'missing_token',
                        'message': 'A restore token is required (upload first).'}), 400
    # Non-destructive check: a transient rejection (active jobs, concurrent
    # restore) must NOT burn the token - the operator can re-confirm. The
    # token is consumed only right before the restore is EXECUTED.
    meta, err = _staging_get(token, user)
    staged_path = meta['path'] if meta else None
    if err == 'user_mismatch':
        return jsonify({'success': False, 'error': 'token_user_mismatch',
                        'message': 'This restore token belongs to another operator.'}), 403
    if not meta:
        return jsonify({'success': False, 'error': 'token_unknown_or_expired',
                        'message': 'Unknown or expired restore token - please upload again.'}), 410
    if not _restore_secrets.compare_digest(str(phrase), _RESTORE_CONFIRM_PHRASE):
        _burn_staging(token, user, staged_path)
        return jsonify({'success': False, 'error': 'confirmation_phrase_required',
                        'message': 'Type the exact confirmation phrase to proceed.'}), 400
    try:
        if DB_RESTORE.sha256_file(staged_path) != meta['sha256']:
            _burn_staging(token, user, staged_path)
            return jsonify({'success': False, 'error': 'staged_file_changed',
                            'message': 'The staged file changed since the upload - upload again.'}), 409
        DB_RESTORE.validate_sqlite_file(staged_path)
    except DB_RESTORE.RestoreError as e:
        _burn_staging(token, user, staged_path)
        return jsonify({'success': False, 'error': e.code, 'message': e.message}), e.status

    target_key = _target_secret_key()
    compat = DB_RESTORE.check_secret_compatibility(staged_path, target_key)
    reencrypted = False
    if not compat['compatible']:
        if not (want_reencrypt and compat['reencrypt_possible'] and target_key):
            _burn_staging(token, user, staged_path)
            return jsonify({
                'success': False, 'error': 'secret_incompatible',
                'message': 'The encrypted credentials in this database were created '
                           'with a different key than the one this server uses. '
                           'The restore is blocked to avoid leaving them unusable.',
                'incompatible_fields': compat['incompatible_fields'],
                'reencrypt_possible': compat['reencrypt_possible'],
            }), 422
        conn = sqlite3.connect(staged_path, timeout=30.0)
        try:
            row = conn.execute(
                "SELECT value FROM app_settings WHERE key = 'secret_key'").fetchone()
        finally:
            conn.close()
        source_key = str(row[0]).strip() if row and row[0] else None
        if not source_key:
            _burn_staging(token, user, staged_path)
            return jsonify({'success': False, 'error': 'secret_incompatible',
                            'message': 'No source key found inside the uploaded database - re-encryption is impossible.'}), 422
        out = DB_RESTORE.reencrypt_staged_secrets(staged_path, source_key, target_key)
        if out['failed_fields']:
            _burn_staging(token, user, staged_path)
            return jsonify({'success': False, 'error': 'secret_reencrypt_failed',
                            'message': 'Some credentials could not be re-encrypted: %s.'
                                       % ', '.join(out['failed_fields'][:5]),
                            'failed_fields': out['failed_fields']}), 422
        reencrypted = True
        meta['sha256'] = DB_RESTORE.sha256_file(staged_path)

    active = _active_jobs_snapshot()
    if active:
        # Transient: the token and the staged file stay valid - the operator
        # re-confirms once the jobs are done.
        return jsonify({
            'success': False, 'error': 'active_jobs',
            'message': 'A restore cannot run while operations are in progress. '
                       'Wait for them to finish (or track them) and confirm again.',
            'jobs': active}), 409
    if not _RESTORE_LOCK.acquire(blocking=False):
        # Transient: same as above.
        return jsonify({'success': False, 'error': 'restore_in_progress',
                        'message': 'Another restore is already in progress.'}), 409
    try:
        # Single-use enforcement, right before the destructive step: if a
        # concurrent confirm already consumed the token, abort here.
        meta, err = _staging_consume(token, user)
        if not meta:
            _remove_staged(staged_path)
            return jsonify({'success': False, 'error': 'token_unknown_or_expired',
                            'message': 'Unknown or expired restore token - please upload again.'}), 410
        res = run_db_restore(staged_path, user, meta['filename'],
                             meta['sha256'], reencrypted=reencrypted)
    except DB_RESTORE.RestoreError as e:
        return jsonify({'success': False, 'error': e.code,
                        'message': e.message, **(e.extra or {})}), e.status
    except Exception as e:
        print('[RESTORE] unexpected failure: %s: %s' % (type(e).__name__, e))
        return jsonify({'success': False, 'error': 'restore_failed',
                        'message': 'The restore failed and the previous database was kept (see the restore history).'}), 500
    finally:
        _RESTORE_LOCK.release()
        _remove_staged(staged_path)  # no-op when the swap consumed the file
    return jsonify({
        'success': True,
        'restored': True,
        'op_id': res['op_id'],
        'preview': res['preview'],
        'backup': res['backup'],
        'entry': res['entry'],
    })


@bp.route('/api/settings/restore-history')
def api_settings_restore_history():
    """Restore audit history: rows of the current db_restore_history table
    merged with the external JSONL evidence (which survives future restores
    of the database itself). No secrets are ever stored or returned."""
    rows = DB_RESTORE.list_restore_history(DB_PATH, DB_RESTORE.history_jsonl_path(DATA_DIR))
    return jsonify({'success': True, 'count': len(rows), 'history': rows})


@bp.route('/api/settings/restore-status')
def api_settings_restore_status():
    """HARDENING (task 4): restore availability + durable journal state +
    cross-process write-fence state. Read-only, always reachable (exempt
    from the maintenance gate) so an operator can diagnose a stuck restore."""
    journal = DB_RESTORE.RestoreJournal(DATA_DIR)
    doc = journal.load() or {}
    enabled, reason = restore_feature_enabled()
    fence, epoch = DB_RESTORE.fence_status(DB_PATH)
    return jsonify({
        'success': True,
        'restore_enabled': enabled,
        'restore_enabled_reason': reason,
        'maintenance': {'active': _MAINTENANCE.get('active'),
                        'reason': _MAINTENANCE.get('reason')},
        # _QUIESCING is a MODULE global of app.py (the Flask instance does
        # not carry it) - read it through the module, not the app object.
        'quiescing': bool(_crm_module._QUIESCING),
        'inflight_mutations': _inflight_mutations(),
        'open_connections': DB_REGISTRY.live_count(),
        'fence': {'active': fence == '1', 'epoch': epoch},
        'journal': {
            'present': bool(doc),
            'incomplete': journal.is_incomplete(),
            'state': doc.get('state'),
            'op_id': doc.get('op_id'),
            'states': doc.get('states'),
            'updated_at': doc.get('updated_at'),
            'detail': doc.get('detail'),
        },
    })


def _reconcile_finalize(journal, entry, db_path, final_state, note=None):
    """Shared tail of a reconcile: validate the database NOW in place,
    _ensure_schema (fence rows + missing columns), fence release, history
    (table + JSONL), durable final journal mark, in-memory state refresh."""
    res = DB_RESTORE.validate_restored_db(db_path)
    preview = res['preview']
    entry['after_table_count'] = preview['table_count']
    entry['after_domain_count'] = preview['domains_total']
    _ensure_schema()
    DB_RESTORE.fence_release(db_path)
    # History 'result' (success/failed/rolled_back) vs journal state.
    entry['result'] = {'RESTORE_COMPLETED': 'success',
                       'RESTORE_ROLLED_BACK': 'rolled_back'}[final_state]
    if note:
        entry['error_detail'] = ((note if not entry.get('error_detail')
                                  else entry['error_detail'] + ' | ') + note)[:500]
    try:
        DB_RESTORE.record_restore_history(db_path, entry)
    except Exception as e:
        print('[RESTORE] reconcile history warning: %s' % e)
    journal.mark(final_state, {'entry': entry, 'reconciled': True})
    try:
        _ov = get_db()
        try:
            CONFIG_STORE.apply_db_overrides_to_environ(_ov)
        finally:
            _ov.close()
        _refresh_env_secret_values()
        get_app_table_count(force=True)
    except Exception as e:
        print('[RESTORE] reconcile state refresh warning: %s' % e)


@bp.route('/api/settings/restore-reconcile', methods=['POST'])
def api_settings_restore_reconcile():
    """HARDENING (task 4): reconcile an incomplete restore journal after a
    crash (or process kill) during a restore. Only effective while the
    journal is non-terminal (the boot check then holds the app in
    maintenance mode, reason 'restore_incomplete').

    action:
      verify_and_finish  - the current database file is the RESTORED one
                           (sha256 == the journal's staged sha): re-run the
                           post-swap validation + _ensure_schema + fence
                           release + history + journal RESTORE_COMPLETED.
                           If it matches the PRE-RESTORE backup sha instead,
                           the rollback already happened: journal
                           RESTORE_ROLLED_BACK (no file change).
      rollback_to_backup - swap the validated pre-restore backup back into
                           place (the same validated-swap machinery as a
                           restore), then finalize RESTORE_ROLLED_BACK.

    If the current file matches NEITHER recorded sha: the state is UNKNOWN
    -> 409, nothing is modified (manual operator intervention)."""
    d = request.get_json(silent=True) or {}
    action = (d.get('action') or '').strip()
    if action not in ('verify_and_finish', 'rollback_to_backup'):
        return jsonify({'success': False, 'error': 'invalid_action',
                        'message': 'action must be "verify_and_finish" or '
                                   '"rollback_to_backup".'}), 400
    journal = DB_RESTORE.RestoreJournal(DATA_DIR)
    if not journal.is_incomplete():
        return jsonify({'success': False, 'error': 'restore_not_incomplete',
                        'message': 'There is no incomplete restore to '
                                   'reconcile.'}), 409
    doc = journal.load() or {}
    detail = doc.get('detail') or {}
    entry = dict(detail.get('entry') or {})
    entry.setdefault('result', 'failed')
    backup_path = entry.get('backup_path') or detail.get('backup_path')
    backup_sha = entry.get('backup_sha256') or detail.get('backup_sha256')
    staged_sha = (detail.get('staged_sha256')
                  or entry.get('source_sha256'))
    db_path = DB_PATH
    current_sha = (DB_RESTORE.sha256_file(db_path)
                   if os.path.isfile(db_path) else None)

    try:
        if action == 'rollback_to_backup':
            if not (backup_path and os.path.isfile(backup_path)):
                return jsonify({'success': False,
                                'error': 'backup_missing',
                                'message': 'The recorded pre-restore backup '
                                           'is not on disk; manual '
                                           'intervention is required.'}), 409
            if current_sha != backup_sha:
                # Never swap on a sha mismatch: validate the backup itself,
                # then swap it into place (validated-swap machinery).
                DB_RESTORE.validate_backup_file(backup_path)
                DB_RESTORE.swap_database(backup_path, db_path)
                _reconcile_finalize(journal, entry, db_path,
                                    'RESTORE_ROLLED_BACK',
                                    note='reconcile: rollback_to_backup')
            else:
                # The backup is already in place (crash after the rollback
                # swap): validate + finalize without touching the file.
                _reconcile_finalize(journal, entry, db_path,
                                    'RESTORE_ROLLED_BACK',
                                    note='reconcile: backup already in place')
        else:  # verify_and_finish
            if current_sha == staged_sha:
                _reconcile_finalize(journal, entry, db_path,
                                    'RESTORE_COMPLETED',
                                    note='reconcile: completed after crash')
            elif current_sha == backup_sha:
                _reconcile_finalize(journal, entry, db_path,
                                    'RESTORE_ROLLED_BACK',
                                    note='reconcile: backup already in place')
            else:
                return jsonify({
                    'success': False, 'error': 'state_unknown',
                    'message': 'The current database matches NEITHER the '
                               'restored file NOR the pre-restore backup '
                               'recorded in the journal. Nothing was '
                               'modified; manual operator intervention is '
                               'required.',
                    'current_sha256': current_sha,
                    'staged_sha256': staged_sha,
                    'backup_sha256': backup_sha,
                }), 409
    except DB_RESTORE.RestoreError as e:
        return jsonify({'success': False, 'error': e.code,
                        'message': e.message, **(e.extra or {})}), e.status
    except Exception as e:
        print('[RESTORE] reconcile failure: %s: %s' % (type(e).__name__, e))
        return jsonify({'success': False, 'error': 'reconcile_failed',
                        'message': 'The reconcile failed; the application '
                                   'stays in maintenance mode. See the '
                                   'server logs.'}), 500
    # The reconcile succeeded: the journal is terminal again - release the
    # maintenance mode the boot check set (reason 'restore_incomplete').
    _MAINTENANCE['active'] = False
    _MAINTENANCE['reason'] = None
    return jsonify({'success': True, 'reconciled': True,
                    'final_state': entry['result']})


@bp.route('/api/settings/db-backups')
def api_settings_db_backups_list():
    """Server-side database backups (pre-restore snapshots + manual
    backups). Filesystem metadata only - no content is read here."""
    bdir = DB_RESTORE.backup_dir_for(DATA_DIR)
    items = []
    if os.path.isdir(bdir):
        for name in sorted(os.listdir(bdir)):
            if not DB_RESTORE.safe_backup_filename(name):
                continue
            p = os.path.join(bdir, name)
            if not os.path.isfile(p):
                continue
            st = os.stat(p)
            items.append({'name': name, 'size': st.st_size,
                          'modified': datetime.fromtimestamp(st.st_mtime, pytz.UTC).isoformat()})
    return jsonify({'success': True, 'count': len(items), 'backups': items})


@bp.route('/api/settings/db-backups', methods=['POST'])
def api_settings_db_backup_create():
    """Create a manual, validated snapshot of the current database
    (SQLite Online Backup API, WAL-safe) in the server-side backup dir."""
    bdir = DB_RESTORE.backup_dir_for(DATA_DIR)
    os.makedirs(bdir, exist_ok=True)
    if not os.path.isfile(DB_PATH):
        return jsonify({'success': False, 'error': 'db_missing',
                        'message': 'portfolio.db not found on this server.'}), 404
    dst = DB_RESTORE.unique_backup_path(bdir, 'manual_backup_')
    DB_RESTORE.create_online_backup(DB_PATH, dst)
    info = DB_RESTORE.validate_backup_file(dst)
    return jsonify({'success': True, 'backup': {
        'name': os.path.basename(dst),
        'size': os.path.getsize(dst),
        'sha256': info['sha256'],
        'integrity': info['integrity'],
        'table_count': info['table_count'],
        'modified': datetime.fromtimestamp(os.path.getmtime(dst), pytz.UTC).isoformat(),
    }})


@bp.route('/api/settings/db-backups/<name>', methods=['DELETE'])
def api_settings_db_backup_delete(name):
    """Manual deletion of a server-side backup (user-initiated only: the
    restore procedure NEVER deletes backups automatically)."""
    if not DB_RESTORE.safe_backup_filename(name):
        return jsonify({'success': False, 'error': 'bad_name',
                        'message': 'Invalid backup name.'}), 400
    p = os.path.join(DB_RESTORE.backup_dir_for(DATA_DIR), name)
    if not os.path.isfile(p):
        return jsonify({'success': False, 'error': 'not_found',
                        'message': 'Backup not found.'}), 404
    os.remove(p)
    return jsonify({'success': True, 'deleted': name})


@bp.route('/api/settings/db-backups/<name>')
def api_settings_db_backup_download(name):
    if not DB_RESTORE.safe_backup_filename(name):
        return jsonify({'success': False, 'error': 'bad_name',
                        'message': 'Invalid backup name.'}), 400
    p = os.path.join(DB_RESTORE.backup_dir_for(DATA_DIR), name)
    if not os.path.isfile(p):
        return jsonify({'success': False, 'error': 'not_found',
                        'message': 'Backup not found.'}), 404
    # Buffered send (same pattern as /api/settings/backup-db): the file
    # handle is closed BEFORE the response is built, so the file can be
    # deleted right after the download (Windows handle release). Backups are
    # bounded by the upload limit (default 256 MB) - acceptable for a
    # single-operator deployment.
    with open(p, 'rb') as f:
        buf = io.BytesIO(f.read())
    buf.seek(0)
    return send_file(buf, as_attachment=True, download_name=name,
                     mimetype='application/x-sqlite3')


@bp.route('/api/settings/test-telegram', methods=['POST'])
def api_settings_test_telegram():
    return api_telegram_test()

