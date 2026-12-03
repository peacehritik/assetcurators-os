# -*- coding: utf-8 -*-
"""Blueprint deals: deal desk, leads, offers, sales, record sale, installments, expenses - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from datetime import date
from datetime import datetime
from datetime import timedelta
import json
import re
from app import EXPENSE_TYPES, LEAD_SOURCES, LEAD_STATUSES, LEAD_TYPES, OFFER_STATUSES, TRANSFER_STATUSES, _cascade_delist_everywhere, _enqueue_pending_delist, _finalize_or_retry_delist, _lead_dict_with_domain, _plan_from_row, app, get_db, normalize_domain_name, row_to_dict

bp = Blueprint('deals', __name__)

@bp.route('/api/record_sale', methods=['POST'])
def api_record_sale():
    data = request.get_json() or {}
    domain_id = data.get('domain_id')
    sale_price = float(data.get('sale_price') or 0)
    sale_channel = data.get('sale_channel')
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        domain = cursor.fetchone()
        if not domain:
            conn.close()
            return jsonify({'error': 'Domain not found'}), 404
        cost_val = float(domain['purchase_cost'] or 0.0)
        net_profit = round(sale_price - cost_val, 2)
        roi_pct = round((net_profit / cost_val * 100), 1) if cost_val > 0 else 100.0

        cursor.execute("""
            INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, outbound_method, closing_method, sale_date, purchase_cost, net_profit, roi_percentage, buyer_info, notes)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(domain_id) DO UPDATE SET sale_price=excluded.sale_price, sale_channel=excluded.sale_channel, marketplace=excluded.marketplace, outbound_method=excluded.outbound_method, closing_method=excluded.closing_method, sale_date=excluded.sale_date, purchase_cost=excluded.purchase_cost, net_profit=excluded.net_profit, roi_percentage=excluded.roi_percentage, buyer_info=excluded.buyer_info, notes=excluded.notes
        """, (domain_id, sale_price, sale_channel, data.get('marketplace'), data.get('outbound_method'), data.get('closing_method'), data.get('sale_date') or date.today().isoformat(), cost_val, net_profit, roi_pct, data.get('buyer_info'), data.get('notes')))
        cursor.execute("UPDATE domains SET status = 'Vendu' WHERE id = ?", (domain_id,))
        # CON-F1: durable delist intent in the SAME transaction as the sale
        # (a crash between commit and cascade can never lose the delist).
        _enqueue_pending_delist(conn, domain_id, domain['domain_name'], reason='sold_manual')
        conn.commit()
        # Universal Delist cascade: manual sale -> auto delist of the 5 marketplaces + Purelymail
        cascade_report = _finalize_or_retry_delist(conn, domain_id, domain['domain_name'],
                                                   reason='sold_manual', delete_local_domain=False)
        _done = [k for k, v in (cascade_report.get('external') or {}).items() if str(v).startswith('ok')]
        _pending = bool(cascade_report.get('pending_retry'))
        if _pending:
            _msg = ('Sale recorded - marketplace delisting partially failed and will be '
                    'retried automatically (pending).')
        elif _done:
            _msg = ('Sale recorded — delisted automatically: ' + ', '.join(sorted(_done)))
        else:
            _msg = 'Sale recorded.'
        return jsonify({'success': True, 'delist_pending': _pending,
                        'message': _msg, 'cascade': cascade_report})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/leads', methods=['GET'])
def api_leads_list():
    """Lists the leads pipeline (status/source/search filters, limit <=500)."""
    status = (request.args.get('status') or '').strip()
    source = (request.args.get('source') or '').strip().lower()
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if status and status in LEAD_STATUSES:
            where.append('l.status = ?')
            params.append(status)
        if source and source in LEAD_SOURCES:
            where.append('l.source = ?')
            params.append(source)
        if search:
            where.append('(l.domain_name LIKE ? OR l.buyer_name LIKE ? OR l.buyer_email LIKE ? OR l.message LIKE ?)')
            params += ['%' + search + '%'] * 4
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        rows = cursor.execute(
            "SELECT l.* FROM leads l" + wsql +
            " ORDER BY CASE l.status WHEN 'New' THEN 0 WHEN 'Contacted' THEN 1 WHEN 'Negotiating' THEN 2 "
            "WHEN 'Countered' THEN 3 WHEN 'Accepted' THEN 4 ELSE 5 END, l.updated_at DESC LIMIT ?",
            params + [limit]).fetchall()
        items = [_lead_dict_with_domain(cursor, r) for r in rows]
        counts = {s: 0 for s in LEAD_STATUSES}
        for r in cursor.execute("SELECT status, COUNT(*) FROM leads GROUP BY status").fetchall():
            counts[r[0]] = r[1]
        return jsonify({'success': True, 'items': items, 'counts': counts,
                        'total': sum(counts.values())})
    finally:
        conn.close()


@bp.route('/api/leads', methods=['POST'])
def api_lead_add():
    """Adds a manual lead (domain + buyer + message + optional amount)."""
    data = request.get_json(silent=True) or {}
    dom = normalize_domain_name(data.get('domain_name') or '')
    if not dom:
        return jsonify({'error': 'domain_name required'}), 400
    source = (data.get('source') or 'manual').strip().lower()
    if source not in LEAD_SOURCES:
        source = 'other'
    ltype = (data.get('type') or 'Inquiry').strip().capitalize()
    if ltype not in LEAD_TYPES:
        ltype = 'Other'
    offer_amount = None
    if data.get('offer_amount') not in (None, ''):
        try:
            offer_amount = float(data['offer_amount'])
        except (TypeError, ValueError):
            offer_amount = None
    conn = get_db()
    try:
        cursor = conn.cursor()
        dom_row = cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (dom,)).fetchone()
        now_iso = datetime.now().isoformat()
        cursor.execute(
            "INSERT INTO leads (domain_name, domain_id, source, type, buyer_name, buyer_email, buyer_phone, "
            "buyer_ip, message, status, offer_amount, external_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'New', ?, ?, ?, ?)",
            (dom, dom_row['id'] if dom_row else None, source, ltype,
             (data.get('buyer_name') or '').strip()[:200] or None,
             (data.get('buyer_email') or '').strip()[:255] or None,
             (data.get('buyer_phone') or '').strip()[:50] or None,
             (data.get('buyer_ip') or '').strip()[:64] or None,
             (data.get('message') or '').strip()[:4000] or None,
             offer_amount, (str(data.get('external_id') or '')).strip()[:200] or None,
             now_iso, now_iso))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid, 'domain': dom})
    finally:
        conn.close()


@bp.route('/api/leads/from_inbox', methods=['POST'])
def api_lead_from_inbox():
    """Captures a PurelyMail Catch-All message into the pipeline (deduplicated by external_id)."""
    data = request.get_json(silent=True) or {}
    dom = normalize_domain_name(data.get('domain_name') or '')
    if not dom:
        return jsonify({'error': 'domain_name required'}), 400
    ext = (str(data.get('external_id') or '')).strip()[:200]
    conn = get_db()
    try:
        cursor = conn.cursor()
        if ext:
            dup = cursor.execute("SELECT id FROM leads WHERE external_id = ?", (ext,)).fetchone()
            if dup:
                return jsonify({'success': True, 'id': dup['id'], 'duplicate': True})
        dom_row = cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (dom,)).fetchone()
        now_iso = datetime.now().isoformat()
        body = (data.get('body') or data.get('message') or '').strip()[:4000]
        subj = (data.get('subject') or '').strip()[:300]
        message = ((subj + '\n' + body) if subj else body) or None
        amount = None
        if data.get('offer_amount') not in (None, ''):
            try:
                amount = float(data['offer_amount'])
            except (TypeError, ValueError):
                amount = None
        cursor.execute(
            "INSERT INTO leads (domain_name, domain_id, source, type, buyer_name, buyer_email, buyer_ip, "
            "message, status, offer_amount, external_id, created_at, updated_at) "
            "VALUES (?, ?, 'purelymail', 'Inquiry', ?, ?, ?, ?, 'New', ?, ?, ?, ?)",
            (dom, dom_row['id'] if dom_row else None,
             (data.get('buyer_name') or '').strip()[:200] or None,
             (data.get('buyer_email') or '').strip()[:255] or None,
             (data.get('buyer_ip') or '').strip()[:64] or None,
             message, amount, ext or None, now_iso, now_iso))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid})
    finally:
        conn.close()


@bp.route('/api/leads/<int:lead_id>/status', methods=['POST'])
def api_lead_set_status(lead_id):
    """Lead status transition (+ optional counter-offer)."""
    data = request.get_json(silent=True) or {}
    status = (str(data.get('status') or '')).strip().title()
    if status not in LEAD_STATUSES:
        return jsonify({'error': 'status must be one of: %s' % ', '.join(LEAD_STATUSES)}), 400
    counter = None
    if data.get('counter_offer_amount') not in (None, ''):
        try:
            counter = float(data['counter_offer_amount'])
        except (TypeError, ValueError):
            counter = None
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Lead not found'}), 404
        now_iso = datetime.now().isoformat()
        if counter is not None:
            cursor.execute("UPDATE leads SET status = ?, counter_offer_amount = ?, updated_at = ? WHERE id = ?",
                           (status, counter, now_iso, lead_id))
        else:
            cursor.execute("UPDATE leads SET status = ?, updated_at = ? WHERE id = ?",
                           (status, now_iso, lead_id))
        conn.commit()
        return jsonify({'success': True, 'id': lead_id, 'status': status,
                        'hint': 'You can now convert this lead into a sale (POST /api/leads/%d/convert).'
                                % lead_id if status == 'Accepted' else None})
    finally:
        conn.close()


@bp.route('/api/leads/<int:lead_id>/convert', methods=['POST'])
def api_lead_convert(lead_id):
    """One-click conversion: lead -> sale (domain_sales with commission/gross/net) +
    'Vendu' status + Universal Delist cascade (reason='sold_lead_convert')."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        cursor = conn.cursor()
        lead = cursor.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        if not lead:
            return jsonify({'error': 'Lead not found'}), 404
        if lead['status'] not in ('New', 'Contacted', 'Negotiating', 'Countered', 'Accepted'):
            return jsonify({'error': 'Only open leads can be converted (current status: %s)'
                            % lead['status']}), 400
        dom_row = None
        if lead['domain_id']:
            dom_row = cursor.execute("SELECT * FROM domains WHERE id = ?", (lead['domain_id'],)).fetchone()
        if not dom_row:
            dom_row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?",
                                     (lead['domain_name'],)).fetchone()
        if not dom_row:
            return jsonify({'error': 'Domain not found in portfolio.db'}), 404
        price = None
        for cand in (data.get('price'), lead['offer_amount'], dom_row['buy_now_price']):
            try:
                if cand not in (None, ''):
                    price = float(cand)
                    break
            except (TypeError, ValueError):
                continue
        if price is None or price <= 0:
            return jsonify({'error': 'A positive sale price is required (price or offer_amount)'}), 400
        commission_rate = None
        if data.get('commission_rate') not in (None, ''):
            try:
                commission_rate = max(0.0, min(100.0, float(data['commission_rate'])))
            except (TypeError, ValueError):
                commission_rate = None
        commission = round(price * (commission_rate / 100.0), 2) if commission_rate is not None else 0.0
        cost_val = float(dom_row['purchase_cost'] or 0.0)
        gross = round(price - commission, 2)
        net = round(gross - cost_val, 2)
        roi_pct = round((net / cost_val * 100), 1) if cost_val > 0 else 100.0
        sale_date = (data.get('sale_date') or '').strip()[:10] or date.today().isoformat()
        buyer_info = ' | '.join(x for x in (lead['buyer_name'], lead['buyer_email'], lead['buyer_phone']) if x) or None
        platform = (data.get('platform') or '').strip()[:50] or lead['source']
        notes = (data.get('notes') or '').strip()[:1000] or None
        now_iso = datetime.now().isoformat()
        cursor.execute("""
            INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, outbound_method,
                                      closing_method, sale_date, purchase_cost, net_profit, roi_percentage,
                                      buyer_info, notes, commission_amount, gross_revenue, currency,
                                      transfer_status, sale_platform, lead_id)
            VALUES (?, ?, 'Inbound', ?, ?, 'manual', ?, ?, ?, ?, ?, ?, ?, ?, 'USD', 'Pending EPP', ?, ?)
            ON CONFLICT(domain_id) DO UPDATE SET
                sale_price=excluded.sale_price, sale_channel=excluded.sale_channel,
                marketplace=excluded.marketplace, outbound_method=excluded.outbound_method,
                closing_method=excluded.closing_method, sale_date=excluded.sale_date,
                purchase_cost=excluded.purchase_cost, net_profit=excluded.net_profit,
                roi_percentage=excluded.roi_percentage, buyer_info=excluded.buyer_info,
                notes=excluded.notes, commission_amount=excluded.commission_amount,
                gross_revenue=excluded.gross_revenue, currency=excluded.currency,
                transfer_status=excluded.transfer_status, sale_platform=excluded.sale_platform,
                lead_id=excluded.lead_id
        """, (dom_row['id'], price, (data.get('marketplace') or '').strip()[:50] or None,
              (data.get('outbound_method') or '').strip()[:50] or None,
              sale_date, cost_val, net, roi_pct, buyer_info, notes,
              commission, gross, platform, lead_id))
        sale_id = cursor.execute("SELECT id FROM domain_sales WHERE domain_id = ?",
                                 (dom_row['id'],)).fetchone()['id']
        cursor.execute("UPDATE domains SET status = 'Vendu' WHERE id = ?", (dom_row['id'],))
        cursor.execute("UPDATE leads SET status = 'Closed', sale_id = ?, updated_at = ? WHERE id = ?",
                       (sale_id, now_iso, lead_id))
        # CON-F2: durable delist intent in the SAME transaction as the sale
        # (a crash between commit and cascade can never lose the delist).
        _enqueue_pending_delist(conn, dom_row['id'], dom_row['domain_name'],
                                reason='sold_lead_convert')
        conn.commit()
        cascade_report = _finalize_or_retry_delist(conn, dom_row['id'], dom_row['domain_name'],
                                                   reason='sold_lead_convert', delete_local_domain=False)
        _done = [k for k, v in (cascade_report.get('external') or {}).items() if str(v).startswith('ok')]
        _pending = bool(cascade_report.get('pending_retry'))
        if _pending:
            _msg = ('Sale recorded from lead - marketplace delisting partially failed and will '
                    'be retried automatically (pending).')
        elif _done:
            _msg = ('Sale recorded from lead - delisted automatically: ' + ', '.join(sorted(_done)))
        else:
            _msg = 'Sale recorded from lead.'
        return jsonify({'success': True, 'sale_id': sale_id, 'price': price,
                        'commission': commission, 'net_profit': net,
                        'delist_pending': _pending, 'message': _msg,
                        'cascade': cascade_report})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/offers', methods=['GET'])
def api_offers_list():
    """Lists received offers (with domain + status, status/search filters)."""
    status = (request.args.get('status') or '').strip()
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if status and status in OFFER_STATUSES:
            where.append('o.status = ?')
            params.append(status)
        if search:
            where.append("(d.domain_name LIKE ? OR o.source LIKE ? OR o.buyer_email LIKE ?)")
            params += ['%' + search + '%'] * 3
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        rows = cursor.execute(
            "SELECT o.*, d.domain_name AS domain_name, d.status AS domain_status "
            "FROM offers o LEFT JOIN domains d ON d.id = o.domain_id" + wsql +
            " ORDER BY o.created_at DESC LIMIT ?", params + [limit]).fetchall()
        counts = {s: 0 for s in OFFER_STATUSES}
        for r in cursor.execute("SELECT status, COUNT(*) FROM offers GROUP BY status").fetchall():
            counts[r[0]] = r[1]
        return jsonify({'success': True, 'items': [row_to_dict(r) for r in rows], 'counts': counts})
    finally:
        conn.close()


@bp.route('/api/offers/<int:offer_id>/status', methods=['POST'])
def api_offer_set_status(offer_id):
    """Offer status transition (+ optional counter-offer)."""
    data = request.get_json(silent=True) or {}
    status = (str(data.get('status') or '')).strip()
    if status not in OFFER_STATUSES:
        return jsonify({'error': 'status must be one of: %s' % ', '.join(OFFER_STATUSES)}), 400
    counter = None
    if data.get('counter_offer_amount') not in (None, ''):
        try:
            counter = float(data['counter_offer_amount'])
        except (TypeError, ValueError):
            counter = None
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM offers WHERE id = ?", (offer_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Offer not found'}), 404
        if counter is not None:
            cursor.execute("UPDATE offers SET status = ?, counter_offer_amount = ? WHERE id = ?",
                           (status, counter, offer_id))
        else:
            cursor.execute("UPDATE offers SET status = ? WHERE id = ?", (status, offer_id))
        conn.commit()
        return jsonify({'success': True, 'id': offer_id, 'status': status,
                        'hint': 'Accepted - record the sale with POST /api/record_sale {domain_id, sale_price}.'
                                if status == 'Accepted' else None})
    finally:
        conn.close()


@bp.route('/api/sales', methods=['GET'])
def api_sales_list():
    """Lists portfolio sales (gross/net/commissions + transfer status)."""
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if search:
            where.append("(d.domain_name LIKE ? OR s.marketplace LIKE ? OR s.buyer_info LIKE ?)")
            params += ['%' + search + '%'] * 3
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        rows = cursor.execute(
            "SELECT s.*, d.domain_name AS domain_name FROM domain_sales s "
            "LEFT JOIN domains d ON d.id = s.domain_id" + wsql +
            " ORDER BY s.sale_date DESC LIMIT ?", params + [limit]).fetchall()
        items = []
        for r in rows:
            d = row_to_dict(r)
            if d.get('gross_revenue') is None:
                d['gross_revenue'] = round(float(d.get('sale_price') or 0)
                                           - float(d.get('commission_amount') or 0), 2)
            items.append(d)
        totals = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(sale_price),0), COALESCE(SUM(net_profit),0), "
            "COALESCE(SUM(commission_amount),0) FROM domain_sales").fetchone()
        return jsonify({'success': True, 'items': items,
                        'totals': {'count': totals[0] or 0, 'gross': round(float(totals[1] or 0), 2),
                                   'net': round(float(totals[2] or 0), 2),
                                   'commissions': round(float(totals[3] or 0), 2)}})
    finally:
        conn.close()


@bp.route('/api/sales/<int:sale_id>/transfer', methods=['POST'])
def api_sale_transfer_status(sale_id):
    """Updates the transfer tracking of a sale (Pending EPP / In Progress / Completed)."""
    data = request.get_json(silent=True) or {}
    status = (str(data.get('transfer_status') or '')).strip()
    if status not in TRANSFER_STATUSES:
        return jsonify({'error': 'transfer_status must be one of: %s' % ' / '.join(TRANSFER_STATUSES)}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM domain_sales WHERE id = ?", (sale_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Sale not found'}), 404
        cursor.execute("UPDATE domain_sales SET transfer_status = ? WHERE id = ?", (status, sale_id))
        conn.commit()
        return jsonify({'success': True, 'id': sale_id, 'transfer_status': status})
    finally:
        conn.close()


@bp.route('/api/installments', methods=['GET'])
def api_installments_list():
    """Lists LTO plans (status/finished/search filters) + totals."""
    status = (request.args.get('status') or '').strip().lower()
    search = (request.args.get('search') or '').strip().lower()
    finished = (request.args.get('finished') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if status in ('active', 'completed', 'defaulted'):
            where.append('status = ?')
            params.append(status)
        elif finished in ('1', 'true'):
            where.append("status = 'completed'")
        if search:
            where.append('(domain_name LIKE ? OR buyer_name LIKE ? OR buyer_email LIKE ?)')
            params += ['%' + search + '%'] * 3
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        rows = cursor.execute(
            "SELECT * FROM installment_plans" + wsql +
            " ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, updated_at DESC LIMIT ?",
            params + [limit]).fetchall()
        items = [_plan_from_row(cursor, r) for r in rows]
        totals = {'active': 0, 'total_value': 0.0, 'paid': 0.0, 'remaining': 0.0}
        for d in items:
            totals['total_value'] += float(d.get('total_amount') or 0)
            totals['paid'] += d.get('paid_amount') or 0
            totals['remaining'] += d.get('remaining_amount') or 0
            if d['status'] == 'active':
                totals['active'] += 1
        totals['total_value'] = round(totals['total_value'], 2)
        totals['paid'] = round(totals['paid'], 2)
        totals['remaining'] = round(totals['remaining'], 2)
        return jsonify({'success': True, 'items': items, 'totals': totals})
    finally:
        conn.close()


@bp.route('/api/installments', methods=['POST'])
def api_installment_create():
    """Creates an installment payment plan (total / months / commission)."""
    data = request.get_json(silent=True) or {}
    dom = normalize_domain_name(data.get('domain_name') or '')
    if not dom:
        return jsonify({'error': 'domain_name required'}), 400
    try:
        total = float(data['total_amount'])
        months = int(data.get('months_total') or 12)
    except (TypeError, ValueError, KeyError):
        return jsonify({'error': 'total_amount (number > 0) and months_total (1-60) required'}), 400
    if total <= 0 or months < 1 or months > 60:
        return jsonify({'error': 'total_amount must be > 0 and months_total between 1 and 60'}), 400
    commission_rate = 0.0
    if data.get('commission_rate') not in (None, ''):
        try:
            commission_rate = max(0.0, min(100.0, float(data['commission_rate'])))
        except (TypeError, ValueError):
            commission_rate = 0.0
    conn = get_db()
    try:
        cursor = conn.cursor()
        dom_row = cursor.execute("SELECT id, purchase_cost FROM domains WHERE domain_name = ?",
                                 (dom,)).fetchone()
        per_month = round(total / months, 2)
        commission = round(total * (commission_rate / 100.0), 2)
        gross = round(total - commission, 2)
        cost = float(dom_row['purchase_cost'] or 0) if dom_row else 0.0
        net = round(gross - cost, 2)
        now_iso = datetime.now().isoformat()
        started = (data.get('started_at') or '').strip()[:10] or date.today().isoformat()
        try:
            due = (datetime.strptime(started, '%Y-%m-%d') + timedelta(days=30)).date().isoformat()
        except ValueError:
            due = date.today().isoformat()
        cursor.execute(
            "INSERT INTO installment_plans (domain_name, domain_id, buyer_name, buyer_email, total_amount, "
            "currency, commission_rate, commission_amount, gross_revenue, net_profit, months_total, "
            "months_paid, amount_per_month, started_at, next_payment_due, final_transfer_date, status, "
            "payments_json, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'USD', ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, 'active', '[]', ?, ?)",
            (dom, dom_row['id'] if dom_row else None,
             (data.get('buyer_name') or '').strip()[:200] or None,
             (data.get('buyer_email') or '').strip()[:255] or None,
             total, commission_rate, commission, gross, net, months, per_month,
             started, due, (data.get('final_transfer_date') or '').strip()[:10] or None,
             now_iso, now_iso))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid, 'amount_per_month': per_month,
                        'gross_revenue': gross, 'net_profit': net})
    finally:
        conn.close()


@bp.route('/api/installments/<int:plan_id>/payment', methods=['POST'])
def api_installment_payment(plan_id):
    """Records a monthly payment (default amount = amount_per_month)."""
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM installment_plans WHERE id = ?", (plan_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Installment plan not found'}), 404
        if row['status'] != 'active':
            return jsonify({'error': 'Plan is not active (status: %s)' % row['status']}), 400
        now_iso = datetime.now().isoformat()
        try:
            amount = float(data['amount']) if data.get('amount') not in (None, '') \
                else float(row['amount_per_month'])
        except (TypeError, ValueError):
            return jsonify({'error': 'amount must be a number'}), 400
        if amount <= 0:
            return jsonify({'error': 'amount must be > 0'}), 400
        at = (data.get('at') or '').strip()[:10] or date.today().isoformat()
        payments = []
        try:
            payments = json.loads(row['payments_json'] or '[]')
        except (TypeError, ValueError):
            payments = []
        payments.append({'amount': amount, 'at': at,
                         'method': (data.get('method') or 'manual').strip()[:40] or 'manual'})
        paid = row['months_paid'] + 1
        new_status = 'completed' if paid >= row['months_total'] else 'active'
        due = None
        if new_status == 'active':
            try:
                due = (datetime.strptime(at, '%Y-%m-%d') + timedelta(days=30)).date().isoformat()
            except ValueError:
                due = (datetime.now() + timedelta(days=30)).date().isoformat()
        cursor.execute(
            "UPDATE installment_plans SET months_paid = ?, next_payment_due = ?, last_payment_at = ?, "
            "status = ?, payments_json = ?, updated_at = ? WHERE id = ?",
            (paid, due, at, new_status, json.dumps(payments), now_iso, plan_id))
        conn.commit()
        remaining = round(float(row['total_amount'])
                          - sum(float(p.get('amount') or 0) for p in payments), 2)
        return jsonify({'success': True, 'id': plan_id, 'months_paid': paid, 'status': new_status,
                        'next_payment_due': due, 'remaining_amount': max(0.0, remaining)})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/installments/<int:plan_id>/status', methods=['POST'])
def api_installment_set_status(plan_id):
    """Manual transition of a plan (active / completed / defaulted)."""
    data = request.get_json(silent=True) or {}
    status = (str(data.get('status') or '')).strip().lower()
    if status not in ('active', 'completed', 'defaulted'):
        return jsonify({'error': "status must be 'active', 'completed' or 'defaulted'"}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM installment_plans WHERE id = ?", (plan_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Installment plan not found'}), 404
        now_iso = datetime.now().isoformat()
        fin = date.today().isoformat() if status == 'completed' else None
        cursor.execute(
            "UPDATE installment_plans SET status = ?, "
            "final_transfer_date = COALESCE(?, final_transfer_date), updated_at = ? WHERE id = ?",
            (status, fin, now_iso, plan_id))
        conn.commit()
        return jsonify({'success': True, 'id': plan_id, 'status': status})
    finally:
        conn.close()


@bp.route('/api/deal_desk')
def api_deal_desk_overview():
    """Overview of the commercial pipeline (aggregated KPIs for the Deal Desk)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        lead_counts = {s: 0 for s in LEAD_STATUSES}
        for r in cursor.execute("SELECT status, COUNT(*) FROM leads GROUP BY status").fetchall():
            lead_counts[r[0]] = r[1]
        open_lead_value = cursor.execute(
            "SELECT COALESCE(SUM(offer_amount),0) FROM leads WHERE status IN "
            "('New','Contacted','Negotiating','Countered') AND offer_amount IS NOT NULL").fetchone()[0]
        offer_counts = {s: 0 for s in OFFER_STATUSES}
        for r in cursor.execute("SELECT status, COUNT(*) FROM offers GROUP BY status").fetchall():
            offer_counts[r[0]] = r[1]
        open_offer_value = cursor.execute(
            "SELECT COALESCE(SUM(amount),0) FROM offers WHERE status IN "
            "('New','Negotiating','Countered')").fetchone()[0]
        ym = date.today().strftime('%Y-%m')
        month_row = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(sale_price),0), COALESCE(SUM(net_profit),0) FROM domain_sales "
            "WHERE substr(sale_date,1,7) = ?", (ym,)).fetchone()
        all_row = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(sale_price),0), COALESCE(SUM(net_profit),0), "
            "COALESCE(SUM(commission_amount),0) FROM domain_sales").fetchone()
        inst_row = cursor.execute(
            "SELECT COUNT(*), COALESCE(SUM(total_amount),0) FROM installment_plans "
            "WHERE status = 'active'").fetchone()
        comps_row = cursor.execute("SELECT COUNT(*) FROM market_sales").fetchone()
        return jsonify({
            'success': True,
            'leads': {'counts': lead_counts, 'total': sum(lead_counts.values()),
                      'open_pipeline_value': round(float(open_lead_value or 0), 2)},
            'offers': {'counts': offer_counts, 'total': sum(offer_counts.values()),
                       'open_value': round(float(open_offer_value or 0), 2)},
            'sales': {'month': {'count': month_row[0] or 0,
                                'gross': round(float(month_row[1] or 0), 2),
                                'net': round(float(month_row[2] or 0), 2)},
                      'all': {'count': all_row[0] or 0,
                              'gross': round(float(all_row[1] or 0), 2),
                              'net': round(float(all_row[2] or 0), 2),
                              'commissions': round(float(all_row[3] or 0), 2)}},
            'installments': {'active': inst_row[0] or 0,
                             'active_value': round(float(inst_row[1] or 0), 2)},
            'market_comps': {'count': comps_row[0] or 0},
        })
    finally:
        conn.close()


@bp.route('/api/expenses', methods=['GET'])
def api_expenses_list():
    """Ledger of financial transactions (Item, Amount, Platform, Type, Date)
    + global aggregates (total, current month, by type, last 12 months)."""
    etype = (request.args.get('type') or '').strip()
    direction = (request.args.get('direction') or '').strip().lower()
    platform = (request.args.get('platform') or '').strip()
    month = (request.args.get('month') or '').strip()
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if etype in EXPENSE_TYPES:
            where.append('type = ?')
            params.append(etype)
        if direction in ('income', 'expense'):
            where.append('direction = ?')
            params.append(direction)
        if platform:
            where.append('platform LIKE ?')
            params.append('%' + platform + '%')
        if re.fullmatch(r'\d{4}-\d{2}', month):
            where.append("substr(expense_date, 1, 7) = ?")
            params.append(month)
        if search:
            where.append('(item LIKE ? OR domain_name LIKE ? OR notes LIKE ? OR platform LIKE ?)')
            params += ['%' + search + '%'] * 4
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        rows = cursor.execute("SELECT * FROM expenses" + wsql +
                              " ORDER BY expense_date DESC, id DESC LIMIT ?",
                              params + [limit]).fetchall()
        items = [row_to_dict(r) for r in rows]
        # Single GROUP BY per month instead of 28 aggregate queries
        # (2 totals + 2 current-month + 24 queries for the 12-month series).
        # All aggregates (global totals, current month, 12-month series)
        # are derived from this single pass: strictly identical result.
        month_agg = {}
        for r in cursor.execute("""
            SELECT substr(expense_date, 1, 7) AS ym,
                   COALESCE(SUM(CASE WHEN direction = 'income' THEN amount ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN direction = 'expense' THEN amount ELSE 0 END), 0)
            FROM expenses
            GROUP BY substr(expense_date, 1, 7)
        """).fetchall():
            month_agg[r[0]] = (float(r[1] or 0), float(r[2] or 0))
        tot_i = sum(v[0] for v in month_agg.values())
        tot_e = sum(v[1] for v in month_agg.values())
        ym = date.today().strftime('%Y-%m')
        m_i, m_e = month_agg.get(ym, (0.0, 0.0))
        by_type = {}
        for r in cursor.execute(
                "SELECT type, COALESCE(SUM(amount),0) FROM expenses GROUP BY type").fetchall():
            by_type[r[0]] = round(float(r[1] or 0), 2)
        by_month = []
        base = date.today().replace(day=1)
        for i in range(11, -1, -1):
            tm = base.year * 12 + (base.month - 1) - i
            y, m = divmod(tm, 12)
            m_key = '%04d-%02d' % (y, m + 1)
            mi, me = month_agg.get(m_key, (0.0, 0.0))
            by_month.append({'month': m_key, 'income': round(mi, 2),
                             'expense': round(me, 2),
                             'net': round(mi - me, 2)})
        return jsonify({'success': True, 'items': items, 'total': len(items),
                        'summary': {
                            'total_expense': round(float(tot_e or 0), 2),
                            'total_income': round(float(tot_i or 0), 2),
                            'net': round(float(tot_i or 0) - float(tot_e or 0), 2),
                            'month_income': round(float(m_i or 0), 2),
                            'month_expense': round(float(m_e or 0), 2),
                            'month_net': round(float(m_i or 0) - float(m_e or 0), 2),
                            'by_type': by_type,
                            'by_month': by_month,
                        }})
    finally:
        conn.close()


@bp.route('/api/expenses', methods=['POST'])
def api_expense_add():
    """Adds a line to the financial journal (Add Finance, Sudos mode)."""
    data = request.get_json(silent=True) or {}
    item = (data.get('item') or '').strip()
    if not item:
        return jsonify({'error': 'item required (what is this record about?)'}), 400
    try:
        amount = float(data['amount'])
    except (TypeError, ValueError, KeyError):
        return jsonify({'error': 'amount required (number > 0)'}), 400
    if amount <= 0 or amount > 100_000_000:
        return jsonify({'error': 'amount must be > 0'}), 400
    etype = (data.get('type') or 'Other').strip()
    if etype not in EXPENSE_TYPES:
        etype = 'Other'
    direction = (data.get('direction') or 'expense').strip().lower()
    if direction not in ('income', 'expense'):
        return jsonify({'error': "direction must be 'income' or 'expense'"}), 400
    edate = (data.get('expense_date') or '').strip()[:10] or date.today().isoformat()
    try:
        datetime.strptime(edate, '%Y-%m-%d')
    except ValueError:
        return jsonify({'error': 'expense_date must be YYYY-MM-DD'}), 400
    dom_raw = (data.get('domain_name') or '').strip().lower()
    dom = dom_raw if (dom_raw and re.fullmatch(r'[a-z0-9.-]+', dom_raw) and '.' in dom_raw) else None
    platform = (data.get('platform') or '').strip()[:50] or None
    conn = get_db()
    try:
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        cursor.execute(
            "INSERT INTO expenses (item, amount, currency, type, direction, platform, domain_name, "
            "expense_date, notes, created_at) VALUES (?, ?, 'USD', ?, ?, ?, ?, ?, ?, ?)",
            (item[:200], round(amount, 2), etype, direction, platform, dom, edate,
             (data.get('notes') or '').strip()[:1000] or None, now_iso))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid})
    finally:
        conn.close()


@bp.route('/api/expenses/<int:eid>', methods=['DELETE'])
def api_expense_delete(eid):
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM expenses WHERE id = ?", (eid,)).fetchone()
        if not row:
            return jsonify({'error': 'Expense record not found'}), 404
        cursor.execute("DELETE FROM expenses WHERE id = ?", (eid,))
        conn.commit()
        return jsonify({'success': True, 'id': eid})
    finally:
        conn.close()

