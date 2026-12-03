# -*- coding: utf-8 -*-
"""Blueprint alerts: watchlist, alert channels (Telegram/Telegram-like), weekly report, notifications - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from datetime import datetime
import re
from app import APP_NAME, _alert_broadcast, _alert_channels_shape, _alerts_last_seen, _build_weekly_report, _esc, _job_start, _JobRejectedError, _job_rejected_response, _load_enriched_portfolio_from_db, _notify_alert_email, _notify_discord_webhook, _notify_slack_webhook, _run_watchlist_check, _set_alerts_last_seen, _validate_probe_url, _watchlist_get_slack_webhook, app, get_db, normalize_domain_name, row_to_dict, send_telegram, take_portfolio_snapshot, telegram_configured

bp = Blueprint('alerts', __name__)

@bp.route('/api/notifications')
def api_notifications_list():
    conn = get_db()
    try:
        _domains, sync_counts, alerts = _load_enriched_portfolio_from_db(conn, _alerts_last_seen(conn))
        return jsonify({'success': True, 'alerts': alerts, 'count': len(alerts), 'sync_counts': sync_counts})
    finally:
        conn.close()


@bp.route('/api/notifications/mark-seen', methods=['POST'])
def api_notifications_mark_seen():
    """Dynamic Alerts Center: the user displayed the page -> watermark = now.
    The page will show 0 notifications until new alerts arrive."""
    conn = get_db()
    try:
        now = _set_alerts_last_seen(conn)
        return jsonify({'success': True, 'last_seen_at': now})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/watchlist', methods=['GET'])
def api_watchlist_list():
    """Lists the watchlist + counters + notification channel status."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        items = [row_to_dict(r) for r in cursor.execute(
            "SELECT * FROM domain_watchlist ORDER BY "
            "CASE status WHEN 'available' THEN 0 WHEN 'watching' THEN 1 ELSE 2 END, "
            "updated_at DESC LIMIT 500").fetchall()]
        counts = {'watching': 0, 'available': 0, 'purchased': 0, 'removed': 0}
        for r in cursor.execute(
                "SELECT status, COUNT(*) FROM domain_watchlist GROUP BY status").fetchall():
            counts[r[0]] = r[1]
        slack_url = _watchlist_get_slack_webhook()
        masked = ('***' + slack_url[-6:]) if len(slack_url) > 6 else ('***' if slack_url else '')
        return jsonify({'success': True, 'items': items, 'counts': counts,
                        'notify': {'telegram_configured': telegram_configured(),
                                   'slack_configured': bool(slack_url),
                                   'slack_url_masked': masked}})
    finally:
        conn.close()


@bp.route('/api/watchlist', methods=['POST'])
def api_watchlist_add():
    """Adds a target domain to watch (domain name + budget + reason, Sudos-style)."""
    data = request.get_json(silent=True) or {}
    dom = normalize_domain_name(data.get('domain_name') or '')
    if not dom:
        return jsonify({'error': 'domain_name required (e.g. example.com)'}), 400
    budget = None
    if data.get('target_budget') not in (None, ''):
        try:
            budget = float(data['target_budget'])
        except (TypeError, ValueError):
            budget = None
    reason = (str(data.get('reason') or '')).strip()[:300]
    conn = get_db()
    try:
        cursor = conn.cursor()
        exists = cursor.execute(
            "SELECT id, status FROM domain_watchlist WHERE domain_name = ?", (dom,)).fetchone()
        if exists:
            return jsonify({'error': 'Domain already in the watchlist (status: %s)'
                            % exists['status']}), 409
        now_iso = datetime.now().isoformat()
        cursor.execute(
            "INSERT INTO domain_watchlist (domain_name, target_budget, reason, status, "
            "created_at, updated_at) VALUES (?, ?, ?, 'watching', ?, ?)",
            (dom, budget, reason, now_iso, now_iso))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid, 'domain': dom})
    finally:
        conn.close()


@bp.route('/api/watchlist/check', methods=['POST'])
def api_watchlist_check():
    """RDAP probe (1 entry if watchlist_id, otherwise up to 50 in watching).
    Async - returns job_id, tracked via GET /api/jobs/<job_id>."""
    data = request.get_json(silent=True) or {}
    if data.get('watchlist_id') is not None:
        try:
            wid = int(data['watchlist_id'])
        except (TypeError, ValueError):
            return jsonify({'error': 'watchlist_id must be an integer'}), 400
    else:
        wid = None
    # P2: identity = a specific watchlist entry, or the whole watching set.
    fp = 'watchlist_check:' + ('all' if wid is None else str(wid))
    try:
        job_id = _job_start(_run_watchlist_check, wid, job_type='watchlist_check', fingerprint=fp)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({'success': True, 'async': True, 'job_id': job_id})


@bp.route('/api/watchlist/status', methods=['POST'])
def api_watchlist_set_status():
    """Status transition: watching / purchased / removed."""
    data = request.get_json(silent=True) or {}
    try:
        wid = int(data.get('watchlist_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'watchlist_id required (integer)'}), 400
    status = (str(data.get('status') or '')).strip().lower()
    if status not in ('watching', 'purchased', 'removed'):
        return jsonify({'error': "status must be 'watching', 'purchased' or 'removed'"}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT id FROM domain_watchlist WHERE id = ?", (wid,)).fetchone()
        if not row:
            return jsonify({'error': 'Watchlist entry not found'}), 404
        now_iso = datetime.now().isoformat()
        cursor.execute(
            "UPDATE domain_watchlist SET status = ?, updated_at = ? WHERE id = ?",
            (status, now_iso, wid))
        conn.commit()
        return jsonify({'success': True, 'id': wid, 'status': status})
    finally:
        conn.close()


@bp.route('/api/watchlist/remove', methods=['POST'])
def api_watchlist_remove():
    """Permanently removes a watchlist entry."""
    data = request.get_json(silent=True) or {}
    try:
        wid = int(data.get('watchlist_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'watchlist_id required (integer)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM domain_watchlist WHERE id = ?", (wid,))
        conn.commit()
        return jsonify({'success': True, 'removed': cursor.rowcount})
    finally:
        conn.close()


@bp.route('/api/watchlist/notify-config', methods=['GET', 'POST'])
def api_watchlist_notify_config():
    """GET: Telegram/Slack status (masked). POST: sets the Slack webhook (UI override)."""
    if request.method == 'GET':
        slack_url = _watchlist_get_slack_webhook()
        masked = ('***' + slack_url[-6:]) if len(slack_url) > 6 else ('***' if slack_url else '')
        return jsonify({'success': True, 'telegram_configured': telegram_configured(),
                        'slack_configured': bool(slack_url), 'slack_url_masked': masked})
    data = request.get_json(silent=True) or {}
    url = (str(data.get('slack_webhook_url') or '')).strip()
    if url and not url.lower().startswith(('http://', 'https://')):
        return jsonify({'error': 'slack_webhook_url must be a valid http(s) URL'}), 400
    # Anti-SSRF guard: the webhook must point to a public hostname
    if url:
        try:
            _validate_probe_url(url)
        except ValueError as ve:
            return jsonify({'error': f'Invalid webhook URL: {ve}'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        if url:
            cursor.execute(
                "INSERT INTO app_settings (key, value) VALUES ('watchlist_slack_webhook_url', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (url,))
        else:
            cursor.execute(
                "DELETE FROM app_settings WHERE key = 'watchlist_slack_webhook_url'")
        conn.commit()
        return jsonify({'success': True, 'slack_configured': bool(url)})
    finally:
        conn.close()


@bp.route('/api/alert_channels', methods=['GET'])
def api_alert_channels_get():
    """Alert channel status (masked URLs, explicit e-mail)."""
    return jsonify({'success': True, 'channels': _alert_channels_shape()})


@bp.route('/api/alert_channels', methods=['POST'])
def api_alert_channels_save():
    """Saves alert channels (strict validation, app_settings upsert)."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        saves = {}
        if 'slack_webhook_url' in data:
            v = str(data.get('slack_webhook_url') or '').strip()
            if v and not re.fullmatch(r'https?://[^\s]+', v):
                return jsonify({'error': 'slack_webhook_url must be a valid http(s) URL'}), 400
            # Anti-SSRF guard: the webhook must point to a public hostname
            if v:
                try:
                    _validate_probe_url(v)
                except ValueError as ve:
                    return jsonify({'error': f'Invalid webhook URL (slack_webhook_url): {ve}'}), 400
            saves['alert_slack_webhook_url'] = v[:1000]
        if 'discord_webhook_url' in data:
            v = str(data.get('discord_webhook_url') or '').strip()
            if v and not re.fullmatch(r'https?://[^\s]+', v):
                return jsonify({'error': 'discord_webhook_url must be a valid http(s) URL'}), 400
            # Anti-SSRF guard: the webhook must point to a public hostname
            if v:
                try:
                    _validate_probe_url(v)
                except ValueError as ve:
                    return jsonify({'error': f'Invalid webhook URL (discord_webhook_url): {ve}'}), 400
            saves['alert_discord_webhook_url'] = v[:1000]
        if 'email_enabled' in data:
            saves['alert_email_enabled'] = '1' if str(data.get('email_enabled')) in ('1', 'true', 'on', 'yes') else '0'
        if 'email_to' in data:
            v = str(data.get('email_to') or '').strip().lower()[:255]
            if v and not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', v):
                return jsonify({'error': 'email_to must be a valid e-mail address'}), 400
            saves['alert_email_to'] = v
        if 'email_from' in data:
            v = str(data.get('email_from') or '').strip().lower()[:255]
            if v:
                if not re.fullmatch(r'[^@\s]+@[^@\s]+\.[^@\s]+', v):
                    return jsonify({'error': 'email_from must be a valid e-mail address'}), 400
                dom = v.split('@', 1)[1]
                row = conn.execute("SELECT 1 FROM domains WHERE domain_name = ? COLLATE NOCASE", (dom,)).fetchone()
                if not row:
                    return jsonify({'error': f'email_from: domain {dom} is not in the portfolio (unknown SMTP alias)'}), 400
            saves['alert_email_from'] = v
        for key, val in saves.items():
            conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True, 'channels': _alert_channels_shape()})


@bp.route('/api/alert_channels/test', methods=['POST'])
def api_alert_channels_test():
    """Sends a test alert on the requested channels (timestamp to prevent dedup)."""
    data = request.get_json(silent=True) or {}
    wanted = [c for c in (data.get('channels') or []) if c in ('slack', 'discord', 'email')]
    if not wanted:
        return jsonify({'error': "channels: non-empty subset of ['slack','discord','email'] required"}), 400
    stamp = datetime.now().strftime('%H:%M:%S')
    text = f"DomainHub alert test - channel working ({stamp})"
    results = {}
    for ch in wanted:
        if ch == 'slack':
            results['slack'] = _notify_slack_webhook(f'*Test DomainHub ({stamp})*\n' + text)
        elif ch == 'discord':
            results['discord'] = _notify_discord_webhook(f"Test DomainHub ({stamp}) — {text}")
        else:
            results['email'] = _notify_alert_email(f"DomainHub alert test ({stamp})", text)
    return jsonify({'success': True, 'sent': results})


@bp.route('/api/weekly_report/preview', methods=['GET'])
def api_weekly_report_preview():
    """Weekly report preview without broadcasting."""
    return jsonify({'success': True, 'report': _build_weekly_report()})


@bp.route('/api/weekly_report/send', methods=['POST'])
def api_weekly_report_send():
    """Builds the weekly report, broadcasts it on the enabled channels and
    stores a 'weekly' snapshot."""
    report = _build_weekly_report()
    sent = _alert_broadcast('DomainHub weekly report', report['text'])
    take_portfolio_snapshot('weekly')
    return jsonify({'success': True, 'sent': sent, 'report': report})


@bp.route('/api/telegram/test', methods=['POST'])
def api_telegram_test():
    """Sends a test message on Telegram to validate TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID."""
    if not telegram_configured():
        return jsonify({
            'success': False,
            'error': 'TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured in .env'
        }), 400
    ok = send_telegram(
        f"<b>Telegram CRM connection test</b>\n\nYour Telegram bot is correctly connected to { _esc(APP_NAME) } ({datetime.now().strftime('%d/%m/%Y %H:%M')})."
    )
    if not ok:
        return jsonify({'success': False, 'error': 'Telegram send failed - check the token and chat_id in .env'}), 502
    return jsonify({'success': True, 'message': 'Test notification sent to your Telegram'})

