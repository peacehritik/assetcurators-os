# -*- coding: utf-8 -*-
"""Blueprint portfolio: analytics, portfolio global, snapshots, archive, bulk actions, white label, lander, add/update/delete domain, import CSV, renewal cost, offer delete, test sales lander - routes moved from app.py (bodies verbatim)."""

from flask import jsonify, request
from flask import Blueprint
from datetime import date
from datetime import datetime
from datetime import timedelta
from registrars import RegistrarManager
import ipaddress
import json
import pytz
import re
import requests
import socket
import urllib.parse
from services import ssrf
from app import ALLOWED_DOMAIN_FIELDS, IMPORT_MAX_FILE_BYTES, IMPORT_MAX_LINES, IMPORT_SOURCES, MARKETPLACE_KEYS, NS_TAKEOVER_PRESETS, SALES_LANDER_COMMISSION_NOTES, SALES_LANDER_KEYS, SALES_LANDER_LABELS, SNAPSHOT_KPI_FIELDS, WHITE_LABEL_SETTINGS, _apply_sales_lander_for_domain, _atom_disp, _build_lander_redirect_url, _cascade_delist_everywhere, _cf_ns_change_blocked, _enqueue_pending_delist, _finalize_or_retry_delist, _cloudflare_locked, _expiry_lifecycle_stage, _get_financial_defaults, _get_lander_dns_targets, _https_lander_badge, _import_num, _job_start, _JobRejectedError, _job_rejected_response, _parking_marketplace, _parse_expiry, _parse_import_csv, _process_add_domain_spec, _record_price_history, _renewal_cost_for_tld, _resolve_domain_dns_policy, _resolve_sales_lander_display, _run_lander_set_bulk, _run_lander_set_single, _run_restore_realign_job, _sync_dns_state, _sync_domain_renewal_cost, _validate_brand_asset_field, _validate_price_invariant, _validate_probe_url, _validate_public_ipv4, _verify_live_renewal_for_restore, _white_label_current, _white_label_read, app, audit_dns, get_db, normalize_domain_name, row_to_dict, take_portfolio_snapshot

bp = Blueprint('portfolio', __name__)

@bp.route('/api/analytics')
def api_analytics():
    conn = get_db()
    cursor = conn.cursor()
    try:
        today = date.today()

        # 1. Loading the domains and the mirror tables
        cursor.execute("SELECT * FROM domains ORDER BY id ASC")
        all_domains = [row_to_dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT * FROM marketplace_listings")
        all_listings = [row_to_dict(r) for r in cursor.fetchall()]
        listings_by_dom = {}
        for l in all_listings:
            listings_by_dom.setdefault(l['domain_id'], []).append(l)

        cursor.execute("SELECT * FROM afternic_sync")
        af_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM sellerhub_sync")
        sh_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM atom_sync")
        at_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM sedo_sync")
        se_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM dynadot_sync")
        dy_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM ud_sync")
        ud_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM purelymail_sync")
        pm_map = {(r['domain_name'] or '').lower(): row_to_dict(r) for r in cursor.fetchall()}

        cursor.execute("SELECT domain_id, SUM(cost) as total_rc FROM renewal_costs WHERE year_number >= 2 GROUP BY domain_id")
        rc_map = {r['domain_id']: float(r['total_rc'] or 0) for r in cursor.fetchall()}

        cursor.execute("SELECT domain_id, COUNT(*) as cnt, MAX(amount) as max_amt, SUM(amount) as sum_amt FROM offers GROUP BY domain_id")
        of_map = {r['domain_id']: {'count': r['cnt'], 'max': float(r['max_amt'] or 0), 'sum': float(r['sum_amt'] or 0)} for r in cursor.fetchall()}

        cursor.execute("SELECT * FROM domain_sales ORDER BY sale_date ASC")
        all_sales = [row_to_dict(r) for r in cursor.fetchall()]

        # 2. Base distributions (TLD, category, sales timeline)
        cursor.execute("SELECT COALESCE(tld, '.com') as tld, COUNT(*) as count, COALESCE(SUM(buy_now_price), 0) as total_value FROM domains GROUP BY tld ORDER BY count DESC")
        tld_dist = [row_to_dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT COALESCE(NULLIF(category, ''), 'Non classe') as category, COUNT(*) as count, COALESCE(SUM(buy_now_price), 0) as total_value FROM domains GROUP BY category ORDER BY count DESC")
        cat_dist = [row_to_dict(r) for r in cursor.fetchall()]

        cursor.execute("SELECT substr(sale_date, 1, 7) as month, COUNT(*) as sales_count, COALESCE(SUM(sale_price), 0) as revenue, COALESCE(SUM(net_profit), 0) as profit FROM domain_sales GROUP BY month ORDER BY month ASC")
        sales_timeline = [row_to_dict(r) for r in cursor.fetchall()]

        # 3. Detailed calculations on the domains
        total_domains = len(all_domains)
        active_domains = []
        sold_domains = []
        for d in all_domains:
            if (d.get('status') or '') == 'Vendu':
                sold_domains.append(d)
            else:
                active_domains.append(d)

        active_count = len(active_domains)
        sold_count = len(sold_domains)

        renew_count = sum(1 for d in active_domains if (d.get('jev_decision') or '') == 'RENEW')
        review_count = sum(1 for d in active_domains if (d.get('jev_decision') or '') == 'REVIEW')
        drop_count = sum(1 for d in active_domains if (d.get('jev_decision') or '') == 'DROP')

        buy_now_total = round(sum(float(d.get('buy_now_price') or 0) for d in active_domains), 2)
        renew_buy_now_total = round(sum(float(d.get('buy_now_price') or 0) for d in active_domains if (d.get('jev_decision') or '') == 'RENEW'), 2)
        floor_total = round(sum(float(d.get('floor_price') or 0) for d in active_domains), 2)
        min_offer_total = round(sum(float(d.get('min_offer') or 0) for d in active_domains), 2)

        purchase_cost_total = round(sum(float(d.get('purchase_cost') or 0) for d in all_domains), 2)
        renewal_history_total = round(sum(rc_map.values()), 2)
        total_invested = round(purchase_cost_total + renewal_history_total, 2)

        default_rc = _get_financial_defaults(conn)['defaultRenewalCostUsd']
        annual_renewal_runrate = round(sum(
            float(d.get('renewal_cost') or default_rc)
            for d in active_domains if (d.get('jev_decision') or '') == 'RENEW'
        ), 2)
        annual_drop_savings = round(sum(
            float(d.get('renewal_cost') or default_rc)
            for d in active_domains if (d.get('jev_decision') or '') == 'DROP'
        ), 2)

        sales_revenue_total = round(sum(float(s.get('sale_price') or 0) for s in all_sales), 2)
        sales_profit_total = round(sum(float(s.get('net_profit') or 0) for s in all_sales), 2)
        avg_sale_price = round(sales_revenue_total / len(all_sales), 2) if all_sales else 0.0
        avg_roi_pct = round(sum(float(s.get('roi_percentage') or 0) for s in all_sales) / len(all_sales), 1) if all_sales else 0.0
        sell_through_rate_pct = round((sold_count / total_domains) * 100, 2) if total_domains > 0 else 0.0

        offers_count = sum(v['count'] for v in of_map.values())
        offers_max = round(max((v['max'] for v in of_map.values()), default=0.0), 2)
        offers_sum = round(sum(v['sum'] for v in of_map.values()), 2)

        views_30d_total = sum(int(v.get('views_30d') or 0) for v in af_map.values())
        leads_30d_total = sum(int(v.get('leads_30d') or 0) for v in af_map.values())

        # 4. Couverture Marketplaces, Registrars, Sales Landers, Catch-All & Audit Sante
        mp_stats = {
            'afternic': {'label': 'Afternic', 'active': 0, 'pending': 0, 'total': 0},
            'spaceship': {'label': 'Spaceship SellerHub', 'active': 0, 'pending': 0, 'total': 0},
            'atom': {'label': 'Atom', 'active': 0, 'pending': 0, 'total': 0},
            'sedo': {'label': 'Sedo', 'active': 0, 'pending': 0, 'total': 0},
            'dynadot': {'label': 'Dynadot', 'active': 0, 'pending': 0, 'total': 0},
            'unstoppable': {'label': 'Unstoppable', 'active': 0, 'pending': 0, 'total': 0},
        }
        reg_stats = {}
        lander_counts = {
            'Spaceship SellerHub': 0,
            'Afternic Lander': 0,
            'Atom Lander': 0,
            'Sedo Lander': 0,
            'Dynadot Lander': 0,
            'Unstoppable Lander': 0,
            'Sovereign Lander (VPS)': 0,
            'Cloudflare Website': 0,
            'Parking NS Direct': 0,
            'No Sales Page': 0,
        }
        catchall_counts = {
            'Purelymail Active': 0,
            'Pending DNS': 0,
            'Cloudflare (Manual)': 0,
            'Not configured': 0,
        }

        expired_count = 0
        expiring_7d_count = 0
        expiring_30d_count = 0
        expiring_90d_count = 0
        unlisted_count = 0
        no_catchall_count = 0
        no_lander_count = 0
        no_price_count = 0
        cloudflare_locked_count = 0
        fully_healthy_count = 0

        forecast_buckets = {}
        for i in range(12):
            m_dt = (today.replace(day=1) + timedelta(days=32 * i)).replace(day=1)
            m_key = m_dt.strftime('%Y-%m')
            forecast_buckets[m_key] = {'month': m_key, 'total_count': 0, 'renew_count': 0, 'drop_count': 0, 'estimated_cost_usd': 0.0}

        traffic_candidates = []

        for d in active_domains:
            did = d['id']
            dname = (d.get('domain_name') or '').lower()
            reg = (d.get('registrar') or 'Other').strip() or 'Other'
            ns_list = [n.strip() for n in (d.get('current_nameservers') or '').split(',') if n.strip()]
            is_cf = ((d.get('dns_provider') or '').lower() == 'cloudflare') or RegistrarManager.is_cloudflare_ns(ns_list)
            if is_cf:
                cloudflare_locked_count += 1

            # Registrar aggregation
            if reg not in reg_stats:
                reg_stats[reg] = {'registrar': reg, 'count': 0, 'renew_count': 0, 'annual_cost': 0.0, 'buy_now_value': 0.0}
            reg_stats[reg]['count'] += 1
            reg_stats[reg]['buy_now_value'] = round(reg_stats[reg]['buy_now_value'] + float(d.get('buy_now_price') or 0), 2)
            if (d.get('jev_decision') or '') == 'RENEW':
                reg_stats[reg]['renew_count'] += 1
                reg_stats[reg]['annual_cost'] = round(reg_stats[reg]['annual_cost'] + float(d.get('renewal_cost') or default_rc), 2)

            # Buy Now price
            has_price = float(d.get('buy_now_price') or 0) > 0
            if not has_price:
                no_price_count += 1

            # Active marketplaces on this domain
            dom_mps = set(m.strip().lower() for m in (d.get('marketplaces') or '').split(',') if m.strip())
            dom_listings = listings_by_dom.get(did, [])
            for l in dom_listings:
                mp_low = (l.get('marketplace') or '').strip().lower()
                if mp_low in mp_stats and (l.get('listing_status') or '') != 'Inactive':
                    dom_mps.add(mp_low)

            af_row = af_map.get(dname)
            if af_row:
                dom_mps.add('afternic')
            sh_row = sh_map.get(dname)
            if sh_row:
                dom_mps.add('spaceship')
            at_row = at_map.get(dname)
            if at_row:
                dom_mps.add('atom')
            se_row = se_map.get(dname)
            if se_row and str(se_row.get('for_sale') or '').upper() in ('Y', '1', 'TRUE', 'YES'):
                dom_mps.add('sedo')
            dy_row = dy_map.get(dname)
            if dy_row and str(dy_row.get('for_sale_type') or '').lower() in ('buy now', 'buy now (bin)', 'make offer', 'make offer (bin)'):
                dom_mps.add('dynadot')
            ud_row = ud_map.get(dname)
            if ud_row and ((ud_row.get('price') or 0) > 0 or (ud_row.get('min_offer') or 0) > 0):
                dom_mps.add('unstoppable')

            if not dom_mps:
                unlisted_count += 1

            for mp_k in dom_mps:
                if mp_k not in mp_stats:
                    continue
                mp_stats[mp_k]['total'] += 1
                is_pend = False
                if mp_k == 'afternic' and af_row and (af_row.get('list_status') or '').upper() != 'ACTIVE':
                    is_pend = True
                elif mp_k == 'spaceship' and sh_row and (sh_row.get('status') or '').lower() == 'verifying':
                    is_pend = True
                elif mp_k == 'atom' and at_row and 'pend' in (at_row.get('status') or '').lower():
                    is_pend = True
                if is_pend:
                    mp_stats[mp_k]['pending'] += 1
                else:
                    mp_stats[mp_k]['active'] += 1

            # Sales Lander state
            sl = (d.get('sales_lander') or '').strip().lower()
            parked_mp = _parking_marketplace(ns_list)
            has_lander = False
            if is_cf:
                lander_counts['Cloudflare Website'] += 1
                has_lander = True
            elif sl == 'sovereign':
                lander_counts['Sovereign Lander (VPS)'] += 1
                has_lander = True
            elif sl == 'spaceship':
                lander_counts['Spaceship SellerHub'] += 1
                has_lander = True
            elif sl == 'afternic':
                lander_counts['Afternic Lander'] += 1
                has_lander = True
            elif sl == 'atom':
                lander_counts['Atom Lander'] += 1
                has_lander = True
            elif sl == 'sedo':
                lander_counts['Sedo Lander'] += 1
                has_lander = True
            elif sl == 'dynadot':
                lander_counts['Dynadot Lander'] += 1
                has_lander = True
            elif sl == 'unstoppable':
                lander_counts['Unstoppable Lander'] += 1
                has_lander = True
            elif parked_mp:
                lander_counts['Parking NS Direct'] += 1
                has_lander = True
            else:
                lander_counts['No Sales Page'] += 1
                no_lander_count += 1

            # Catch-All state
            pm_row = pm_map.get(dname)
            ca_st = (d.get('catchall_status') or '').strip()
            has_ca = False
            if is_cf:
                catchall_counts['Cloudflare (Manual)'] += 1
                has_ca = True
            elif ca_st == 'Active' or (pm_row and pm_row.get('catchall_enabled')):
                catchall_counts['Purelymail Active'] += 1
                has_ca = True
            elif ca_st in ('Pending DNS', 'Manual DNS', 'No Rule'):
                catchall_counts['Pending DNS'] += 1
                no_catchall_count += 1
            else:
                catchall_counts['Not configured'] += 1
                no_catchall_count += 1

            # Expiration & Forecast
            exp_dt = _parse_expiry(d.get('expiration_date'))
            if exp_dt:
                days_left = (exp_dt - today).days
                if days_left < 0:
                    expired_count += 1
                elif days_left <= 7:
                    expiring_7d_count += 1
                    expiring_30d_count += 1
                    expiring_90d_count += 1
                elif days_left <= 30:
                    expiring_30d_count += 1
                    expiring_90d_count += 1
                elif days_left <= 90:
                    expiring_90d_count += 1

                m_key = exp_dt.strftime('%Y-%m')
                if m_key in forecast_buckets:
                    forecast_buckets[m_key]['total_count'] += 1
                    if (d.get('jev_decision') or '') == 'RENEW':
                        forecast_buckets[m_key]['renew_count'] += 1
                        forecast_buckets[m_key]['estimated_cost_usd'] = round(
                            forecast_buckets[m_key]['estimated_cost_usd'] + float(d.get('renewal_cost') or default_rc), 2
                        )
                    elif (d.get('jev_decision') or '') == 'DROP':
                        forecast_buckets[m_key]['drop_count'] += 1

            # Health score check for this domain
            if bool(ns_list) and bool(dom_mps) and has_price and (has_lander or is_cf):
                fully_healthy_count += 1

            # Traffic & Offers candidate
            v30 = int((af_row or {}).get('views_30d') or 0)
            l30 = int((af_row or {}).get('leads_30d') or 0)
            of_info = of_map.get(did) or {'count': 0, 'max': 0.0, 'sum': 0.0}
            traffic_candidates.append({
                'id': did,
                'domain_name': d['domain_name'],
                'registrar': reg,
                'buy_now_price': float(d.get('buy_now_price') or 0),
                'views_30d': v30,
                'leads_30d': l30,
                'offers_count': of_info['count'],
                'max_offer': of_info['max'],
                'marketplaces_count': len(dom_mps),
                'sales_lander': 'Cloudflare' if is_cf else (sl or parked_mp or 'none'),
                'jev_decision': d.get('jev_decision') or 'REVIEW',
            })

        health_score_pct = round((fully_healthy_count / active_count) * 100, 1) if active_count > 0 else 100.0

        top_traffic_domains = sorted(
            traffic_candidates,
            key=lambda x: (x['leads_30d'], x['max_offer'], x['views_30d'], x['buy_now_price']),
            reverse=True
        )[:15]

        # 5. Latest DNS audit logs
        cursor.execute("""
            SELECT l.id, l.domain_id, d.domain_name, l.action_type, l.provider, l.status, l.timestamp
            FROM dns_audit_logs l
            LEFT JOIN domains d ON d.id = l.domain_id
            ORDER BY l.id DESC LIMIT 12
        """)
        recent_logs = [row_to_dict(r) for r in cursor.fetchall()]

        return jsonify({
            'success': True,
            'kpis': {
                'total_domains': total_domains,
                'active_domains': active_count,
                'sold_domains': sold_count,
                'renew_count': renew_count,
                'review_count': review_count,
                'drop_count': drop_count,
                'buy_now_total': buy_now_total,
                'renew_buy_now_total': renew_buy_now_total,
                'floor_total': floor_total,
                'min_offer_total': min_offer_total,
                'purchase_cost_total': purchase_cost_total,
                'renewal_history_total': renewal_history_total,
                'total_invested': total_invested,
                'annual_renewal_runrate': annual_renewal_runrate,
                'annual_drop_savings': annual_drop_savings,
                'sales_revenue_total': sales_revenue_total,
                'sales_profit_total': sales_profit_total,
                'avg_sale_price': avg_sale_price,
                'avg_roi_pct': avg_roi_pct,
                'sell_through_rate_pct': sell_through_rate_pct,
                'offers_count': offers_count,
                'offers_max': offers_max,
                'offers_sum': offers_sum,
                'views_30d_total': views_30d_total,
                'leads_30d_total': leads_30d_total,
                'health_score_pct': health_score_pct,
                'fully_healthy_count': fully_healthy_count,
            },
            'tld_distribution': tld_dist,
            'category_distribution': cat_dist,
            'registrar_distribution': sorted(reg_stats.values(), key=lambda x: x['count'], reverse=True),
            'decision_distribution': [
                {'decision': 'RENEW', 'count': renew_count},
                {'decision': 'REVIEW', 'count': review_count},
                {'decision': 'DROP', 'count': drop_count},
                {'decision': 'SOLD', 'count': sold_count},
            ],
            'marketplace_coverage': list(mp_stats.values()) + [
                {'label': 'No Marketplace', 'active': 0, 'pending': unlisted_count, 'total': unlisted_count}
            ],
            'lander_distribution': [{'label': k, 'count': v} for k, v in lander_counts.items() if v > 0],
            'catchall_distribution': [{'label': k, 'count': v} for k, v in catchall_counts.items() if v > 0],
            'sales_timeline': sales_timeline,
            'expiry_forecast': list(forecast_buckets.values()),
            'top_traffic_domains': top_traffic_domains,
            'health_audit': {
                'expired_count': expired_count,
                'expiring_7d_count': expiring_7d_count,
                'expiring_30d_count': expiring_30d_count,
                'expiring_90d_count': expiring_90d_count,
                'unlisted_count': unlisted_count,
                'no_catchall_count': no_catchall_count,
                'no_lander_count': no_lander_count,
                'no_price_count': no_price_count,
                'cloudflare_locked_count': cloudflare_locked_count,
            },
            'recent_audit_logs': recent_logs,
        })
    finally:
        conn.close()


@bp.route('/api/bulk_action', methods=['POST'])
def api_bulk_action():
    data = request.get_json() or {}
    action = data.get('action')
    domain_ids = data.get('domain_ids', [])
    value = data.get('value')
    
    if not action or not domain_ids:
        return jsonify({'error': 'Action and domain_ids required'}), 400
        
    conn = get_db()
    cursor = conn.cursor()
    success_count = 0
    
    try:
        if action == 'delete':
            # Universal Delist Cascade per domain: 5 marketplaces + Purelymail + local purge
            delete_errors = []
            for did in domain_ids:
                row = cursor.execute("SELECT domain_name FROM domains WHERE id = ?", (did,)).fetchone()
                if not row:
                    continue
                try:
                    _cascade_delist_everywhere(conn, did, row['domain_name'],
                                               reason='deleted_bulk', delete_local_domain=True)
                    success_count += 1
                except Exception as e:
                    print(f"[BULK DELETE ERROR] {row['domain_name']}: {e}")
                    delete_errors.append({
                        'domain_id': did,
                        'domain_name': row['domain_name'],
                        'error': str(e)[:300],
                    })
            conn.commit()
            # CON-F4: an honest answer. A partially failing bulk delete must
            # NEVER report a blanket success:True - the UI needs the exact
            # failed domains to reload and show what remains.
            return jsonify({
                'success': len(delete_errors) == 0,
                'partial': len(delete_errors) > 0 and success_count > 0,
                'deleted': success_count,
                'failed': len(delete_errors),
                'errors': delete_errors,
                'message': (
                    f'Bulk delete completed: {success_count} deleted, {len(delete_errors)} failed.'
                    if not delete_errors else
                    f'Bulk delete partially failed: {success_count} deleted, {len(delete_errors)} failed '
                    f"({', '.join(e['domain_name'] for e in delete_errors)}). "
                    'The failed domains were NOT deleted.'
                ),
            })
            
        elif action == 'set_decision':
            # Validate the value before writing (DB enums never invented)
            if str(value) not in ('RENEW', 'DROP', 'REVIEW', 'N/A'):
                conn.close()
                return jsonify({'error': 'Invalid decision value'}), 400
            # SQL placeholder interpolation: SAFE - placeholders is a join of
            # literal '?' marks (count from domain_ids), never user input. (Audit D-1)
            placeholders = ','.join('?' for _ in domain_ids)
            cursor.execute(f"UPDATE domains SET jev_decision = ? WHERE id IN ({placeholders})", [value] + domain_ids)
            success_count = cursor.rowcount
            conn.commit()
            
        elif action == 'set_category':
            placeholders = ','.join('?' for _ in domain_ids)
            cursor.execute(f"UPDATE domains SET category = ? WHERE id IN ({placeholders})", [value] + domain_ids)
            success_count = cursor.rowcount
            conn.commit()
            
        elif action == 'sync_registrars':
            # Run background sync via RegistrarManager
            for did in domain_ids:
                cursor.execute("SELECT domain_name, registrar FROM domains WHERE id = ?", (did,))
                d = cursor.fetchone()
                if d:
                    adapter = RegistrarManager.get_adapter(d['registrar'])
                    if adapter.is_configured():
                        try:
                            info = adapter.get_domain_info(d['domain_name'])
                            now_iso = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                            exp_date = info.get('expiration_date')
                            ns_list = info.get('nameservers') or []
                            ns_list = [ns.strip() for ns in ns_list if ns and ns.strip()] if isinstance(ns_list, list) else [str(ns_list)]
                            ns_str = ",".join(ns_list)
                            cursor.execute('''UPDATE domains SET expiration_date = ?, current_nameservers = ?, last_sync_date = ?, api_synced = 1 WHERE id = ?''', (exp_date, ns_str, now_iso, did))
                            _sync_dns_state(conn, cursor, did, d['domain_name'], ns_list)
                            success_count += 1
                        except Exception as sync_err:
                            print(f"[BULK SYNC ERROR] {d['domain_name']}: {sync_err}")
            conn.commit()

        elif action == 'set_folder':
            if not value or not isinstance(value, str):
                return jsonify({'error': 'set_folder requires a string value (folder name)'}), 400
            f_val = value.strip()[:100]
            placeholders = ','.join('?' for _ in domain_ids)
            cursor.execute(f"UPDATE domains SET folder = ? WHERE id IN ({placeholders})", [f_val] + domain_ids)
            success_count = cursor.rowcount
            conn.commit()

        elif action == 'update_capitalization':
            mapping = data.get('mapping')
            mode = data.get('mode')
            if mapping and isinstance(mapping, dict):
                for did_str, display_val in mapping.items():
                    did = int(did_str)
                    row = cursor.execute("SELECT domain_name FROM domains WHERE id = ?", (did,)).fetchone()
                    if not row:
                        continue
                    dom_name = row['domain_name']
                    dn_val = str(display_val).strip()
                    if dn_val.lower() == dom_name.lower():
                        cursor.execute("UPDATE domains SET display_name = ? WHERE id = ?", (dn_val, did))
                        success_count += 1
                # Commit of the mapping branch (the mode branch already commits)
                conn.commit()
            elif mode:
                mode = mode.lower()
                placeholders = ','.join('?' for _ in domain_ids)
                if mode in ('title', 'lower', 'upper'):
                    cursor.execute(f"SELECT id, domain_name FROM domains WHERE id IN ({placeholders})", domain_ids)
                    rows = cursor.fetchall()
                    for r in rows:
                        dn_val = getattr(r['domain_name'], mode)()
                        cursor.execute("UPDATE domains SET display_name = ? WHERE id = ?", (dn_val, r['id']))
                        success_count += 1
                else:
                    return jsonify({'error': f'Invalid mode: {mode}. Use title, lower, or upper.'}), 400
                conn.commit()
            else:
                return jsonify({'error': 'update_capitalization requires mode or mapping'}), 400

        elif action == 'adjust_prices':
            mode = data.get('mode', 'percent')
            percent = data.get('percent', 0)
            fixed_bin = data.get('buy_now_price')
            recalibrate = data.get('recalibrate', True)
            if mode == 'percent':
                try:
                    _pct_guard = float(percent if percent is not None else 0)
                except (TypeError, ValueError):
                    return jsonify({'error': 'percent must be a valid number'}), 400
                if _pct_guard <= -100:
                    return jsonify({'error': 'Percent adjustment must be > -100%'}), 400
            elif mode == 'fixed_bin' and fixed_bin is not None:
                try:
                    _fixed_guard = float(fixed_bin)
                except (TypeError, ValueError):
                    return jsonify({'error': 'buy_now_price must be a valid number'}), 400
                if _fixed_guard <= 0:
                    return jsonify({'error': 'buy_now_price must be > 0'}), 400
            placeholders = ','.join('?' for _ in domain_ids)
            cursor.execute(f"SELECT id, domain_name, status, buy_now_price, floor_price, min_offer, target_price FROM domains WHERE id IN ({placeholders})", domain_ids)
            rows = cursor.fetchall()
            updated = 0
            skipped = 0
            errors = []
            for r in rows:
                if str(r['status'] or '').lower() in ('vendu', 'sold'):
                    skipped += 1
                    continue
                cur_buy = float(r['buy_now_price'] or 0)
                cur_floor = float(r['floor_price'] or 0)
                cur_min = float(r['min_offer'] or 0)
                cur_target = float(r['target_price'] or 0)
                nb = cur_buy
                nf = cur_floor
                nm = cur_min
                nt = cur_target
                if mode == 'percent':
                    factor = 1 + _pct_guard / 100.0
                    nb = round(cur_buy * factor, 2) if cur_buy else 0
                    nf = round(cur_floor * factor, 2) if cur_floor else 0
                    nm = round(cur_min * factor, 2) if cur_min else 0
                    nt = round(cur_target * factor, 2) if cur_target else 0
                elif mode == 'fixed_bin' and fixed_bin is not None:
                    nb = _fixed_guard
                    if recalibrate:
                        # BATCH-1 canonical: Floor 70% / Min 50% / Target 85% of BIN
                        nf = round(nb * 0.7, 2)
                        nm = round(nb * 0.5, 2)
                        nt = round(nb * 0.85, 2)
                elif mode == 'recalibrate' or recalibrate:
                    # BATCH-1 canonical: the Target becomes the BIN ceiling;
                    # Floor 40% / Min 25% of the current Target.
                    nb = round(cur_target * 1.0, 2) if cur_target else cur_buy
                    nf = round(cur_target * 0.4, 2) if cur_target else cur_floor
                    nm = round(cur_target * 0.25, 2) if cur_target else cur_min
                # The 4 prices always stay >= 0 (negative fix_bin, etc.)
                nb, nf, nm, nt = max(0.0, nb), max(0.0, nf), max(0.0, nm), max(0.0, nt)
                # Canonical order: min_offer <= floor_price <= target_price <= buy_now_price
                if nm > nf:
                    nf = nm
                if nf > nt:
                    nt = nf
                if nt > nb:
                    nb = nt
                if nt == 0 and nb:
                    nt = nb
                _record_price_history(
                    conn, r['id'], r['domain_name'],
                    {'min_offer': r['min_offer'], 'floor_price': r['floor_price'],
                     'buy_now_price': r['buy_now_price'], 'target_price': r['target_price']},
                    {'min_offer': nm, 'floor_price': nf, 'buy_now_price': nb, 'target_price': nt},
                    source='bulk_adjust')
                cursor.execute(
                    "UPDATE domains SET buy_now_price = ?, floor_price = ?, min_offer = ?, target_price = ? WHERE id = ?",
                    (nb, nf, nm, nt, r['id'])
                )
                updated += 1
            conn.commit()
            success_count = updated
            return jsonify({'success': True, 'message': f'adjust_prices: {updated} updated, {skipped} skipped', 'updated': updated, 'skipped': skipped, 'errors': errors})

        elif action == 'fetch_nameservers':
            for did in domain_ids:
                row = cursor.execute("SELECT domain_name, registrar, dns_provider FROM domains WHERE id = ?", (did,)).fetchone()
                if not row:
                    continue
                reg_name = row['registrar'] or ''
                ns_list_raw = []
                try:
                    from registrars import RegistrarManager
                    adapter = RegistrarManager.get_adapter(reg_name)
                    if adapter.is_configured():
                        info = adapter.get_domain_info(row['domain_name'])
                        ns_list_raw = info.get('nameservers') or []
                        ns_list_raw = [ns.strip() for ns in ns_list_raw if ns and ns.strip()] if isinstance(ns_list_raw, list) else []
                except Exception as exc:
                    print(f"[BULK FETCH_NS ERROR] {row['domain_name']}: {exc}")
                if ns_list_raw:
                    ns_str = ",".join(ns_list_raw)
                    was_cf = ((row['dns_provider'] or '').strip().lower() == 'cloudflare')
                    is_cf_now = RegistrarManager.is_cloudflare_ns(ns_list_raw)
                    dns_provider = "Cloudflare" if is_cf_now else reg_name
                    if not was_cf and is_cf_now:
                        cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = ?, ns_locked = 1 WHERE id = ?", (ns_str, dns_provider, did))
                    else:
                        cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = ? WHERE id = ?", (ns_str, dns_provider, did))
                    # Real columns of dns_audit_logs (the previous INSERT
                    # failed silently: 'action' does not exist, provider/timestamp NOT NULL).
                    try:
                        cursor.execute(
                            "INSERT INTO dns_audit_logs (domain_id, action_type, provider, details, status, timestamp) VALUES (?, ?, ?, ?, ?, ?)",
                            (
                                did,
                                "fetch_nameservers",
                                reg_name or "System",
                                "Nameservers: {} ({})".format(ns_str, reg_name or "System"),
                                "SUCCESS",
                                datetime.now(pytz.UTC).strftime("%Y-%m-%d %H:%M:%S"),
                            ),
                        )
                    except Exception:
                        pass
                    success_count += 1
            conn.commit()

        conn.close()
        return jsonify({'success': True, 'message': f'Bulk action {action} applied to {success_count} domains.'})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500


@bp.route('/api/portfolio')
def api_portfolio():
    conn = get_db()
    cursor = conn.cursor()

    cursor.execute('SELECT * FROM domains ORDER BY jev_confidence DESC, id DESC')
    domains = []
    for d in cursor.fetchall():
        d_dict = row_to_dict(d)
        d_dict['marketplaces'] = d['marketplaces'] if 'marketplaces' in d.keys() else ''
        d_dict['https_lander_badge'] = _https_lander_badge(d_dict)
        # BATCH-1: single source of truth for the DNS policy (DB-only, no
        # API call) - exposes is_cloudflare + effective_* + dns_policy_mode.
        _resolve_domain_dns_policy(d_dict)
        d_dict.update(_resolve_sales_lander_display(d_dict))
        domains.append(d_dict)

    cursor.execute('SELECT * FROM marketplace_listings ORDER BY id ASC')
    all_listings = [row_to_dict(l) for l in cursor.fetchall()]

    cursor.execute('SELECT * FROM dns_presets ORDER BY id ASC')
    presets = [row_to_dict(pr) for pr in cursor.fetchall()]

    cursor.execute('SELECT * FROM domain_sales ORDER BY sale_date DESC')
    all_sales = [row_to_dict(s) for s in cursor.fetchall()]
    sales_by_domain = {s['domain_id']: s for s in all_sales}

    # Renewal costs per domain (year 1, year 2, ...)
    cursor.execute('SELECT * FROM renewal_costs ORDER BY domain_id ASC, year_number ASC')
    all_renewal_costs = [row_to_dict(r) for r in cursor.fetchall()]
    renewal_by_domain = {}
    for rc in all_renewal_costs:
        renewal_by_domain.setdefault(rc['domain_id'], []).append(rc)

    # Offers received per domain (amount + where received)
    cursor.execute('SELECT * FROM offers ORDER BY domain_id ASC, amount DESC')
    all_offers = [row_to_dict(r) for r in cursor.fetchall()]
    offers_by_domain = {}
    for of in all_offers:
        offers_by_domain.setdefault(of['domain_id'], []).append(of)

    # Afternic Portfolio API: mirror of the last sync (status, price, 30d stats)
    cursor.execute('SELECT * FROM afternic_sync')
    afternic_by_name = {}
    for r in cursor.fetchall():
        rd = row_to_dict(r)
        afternic_by_name[rd['domain_name'].lower()] = {
            'list_status': rd.get('list_status'),
            'buynow_price': rd.get('buynow_price'),
            'minbid_price': rd.get('minbid_price'),
            'intake_style': rd.get('intake_style'),
            'fast_transfer_status': rd.get('fast_transfer_status'),
            'views_30d': rd.get('views_30d') or 0,
            'leads_30d': rd.get('leads_30d') or 0,
            'last_synced_at': rd.get('last_synced_at'),
        }

    # Spaceship SellerHub: mirror of the last sync (status, price)
    cursor.execute('SELECT * FROM sellerhub_sync')
    sellerhub_by_name = {}
    for r in cursor.fetchall():
        rd = row_to_dict(r)
        sellerhub_by_name[rd['domain_name'].lower()] = {
            'status': rd.get('status'),
            'bin_price': rd.get('bin_price'),
            'bin_price_enabled': bool(rd.get('bin_price_enabled')),
            'min_price': rd.get('min_price'),
            'min_price_enabled': bool(rd.get('min_price_enabled')),
            'last_synced_at': rd.get('last_synced_at'),
        }

    # Atom Marketplace: mirror of the last sync (status, price, type)
    cursor.execute('SELECT * FROM atom_sync')
    atom_by_name = {}
    for r in cursor.fetchall():
        rd = row_to_dict(r)
        atom_by_name[rd['domain_name'].lower()] = {
            'status': rd.get('status'),
            'display_status': _atom_disp(rd.get('status')),
            'full_price': rd.get('full_price'),
            'selling_price': rd.get('selling_price'),
            'category': rd.get('category'),
            'listing_type': rd.get('listing_type'),
            'last_synced_at': rd.get('last_synced_at'),
        }

    # Purelymail Catch-All: mirror of the last sync
    cursor.execute('SELECT * FROM purelymail_sync')
    purelymail_by_name = {}
    for r in cursor.fetchall():
        rd = row_to_dict(r)
        purelymail_by_name[rd['domain_name'].lower()] = {
            'passes_mx': bool(rd.get('passes_mx')),
            'passes_spf': bool(rd.get('passes_spf')),
            'passes_dkim': bool(rd.get('passes_dkim')),
            'passes_dmarc': bool(rd.get('passes_dmarc')),
            'catchall_enabled': bool(rd.get('catchall_enabled')),
            'target_addresses': rd.get('target_addresses') or '',
            'last_synced_at': rd.get('last_synced_at'),
        }

    conn.close()

    # Attach renewal costs + total investment to each domain
    for d in domains:
        rcs = renewal_by_domain.get(d['id'], [])
        d['renewal_costs'] = rcs
        d['total_renewal_cost'] = round(sum(r['cost'] or 0 for r in rcs if (r.get('year_number') or 0) >= 2), 2)
        d['total_investment'] = round((d.get('purchase_cost') or 0) + d['total_renewal_cost'], 2)
        ofs = offers_by_domain.get(d['id'], [])
        d['offers'] = ofs
        d['max_offer'] = round(max((o['amount'] or 0 for o in ofs), default=0), 2)
        d_name_low = (d.get('domain_name') or '').lower()
        ns_list_dom = [n.strip() for n in (d.get('current_nameservers') or '').split(',') if n.strip()]
        is_cf_dom = ((d.get('dns_provider') or '').lower() == 'cloudflare') or RegistrarManager.is_cloudflare_ns(ns_list_dom)
        d['is_cloudflare'] = is_cf_dom
        d['afternic'] = afternic_by_name.get(d_name_low)
        d['sellerhub'] = sellerhub_by_name.get(d_name_low)
        d['atom'] = atom_by_name.get(d_name_low)
        d['purelymail'] = purelymail_by_name.get(d_name_low)

    listings_by_domain = {}
    for l in all_listings:
        listings_by_domain.setdefault(l['domain_id'], []).append(l)

    today = date.today()
    total_value = sum(d['buy_now_price'] or 0 for d in domains if d.get('jev_decision') == 'RENEW' and d.get('status') != 'Vendu')
    active_domains = sum(1 for d in domains if d.get('status') == 'Actif')
    sold_domains_count = sum(1 for d in domains if d.get('status') == 'Vendu')
    total_sales_revenue = sum(s['sale_price'] or 0 for s in all_sales)
    total_net_profit = sum(s['net_profit'] or 0 for s in all_sales)
    total_listings = len(all_listings)
    total_investment = round(sum(d.get('total_investment') or 0 for d in domains), 2)

    expiring_critical = 0
    expiring_warning = 0
    for d in domains:
        if d.get('expiration_date'):
            try:
                exp = datetime.strptime(d['expiration_date'], '%Y-%m-%d').date()
                days = (exp - today).days
                if 0 <= days <= 30:
                    expiring_critical += 1
                elif 30 < days <= 90:
                    expiring_warning += 1
            except:
                pass

    return jsonify({
        'domains': domains,
        'listings_by_domain': listings_by_domain,
        'sales_by_domain': sales_by_domain,
        'dns_presets': presets,
        'stats': {
            'total_value': total_value,
            'active_domains': active_domains,
            'sold_domains_count': sold_domains_count,
            'total_sales_revenue': total_sales_revenue,
            'total_net_profit': total_net_profit,
            'total_listings': total_listings,
            'total_investment': total_investment,
            'expiring_critical': expiring_critical,
            'expiring_warning': expiring_warning
        },
        'registrars_status': RegistrarManager.get_supported_statuses(),
    })


@bp.route('/api/update_domain', methods=['POST'])
def api_update_domain():
    data = request.get_json() or {}
    domain_id = data.get('domain_id')
    field = data.get('field')
    value = data.get('value')
    if not domain_id or not field: return jsonify({'error': 'domain_id and field required'}), 400
    if field not in ALLOWED_DOMAIN_FIELDS: return jsonify({'error': 'Field not allowed'}), 403

    if field in ('dns_configured', 'api_synced', 'auto_renew', 'transfer_locked', 'ns_locked', 'records_unlocked'):
        value = 1 if value in (True, 'true', '1', 1) else 0
    elif field in ('buy_now_price', 'floor_price', 'min_offer', 'target_price', 'purchase_cost', 'renewal_cost'):
        if value in (None, '', 'null'):
            value = None
        else:
            try:
                value = float(value)
            except (TypeError, ValueError):
                return jsonify({'error': f'{field} must be a valid number'}), 400
            if field in ('buy_now_price', 'floor_price', 'min_offer', 'target_price') and value <= 0:
                return jsonify({'error': f'{field} must be > 0'}), 400
    elif field == 'jev_confidence':
        if value is None:
            value = 0.50
        else:
            try:
                value = float(value)
            except (TypeError, ValueError):
                return jsonify({'error': 'jev_confidence must be a valid number'}), 400
    elif field == 'tld_count':
        if value in (None, ''):
            value = 0
        else:
            try:
                value = int(float(value))
            except (TypeError, ValueError):
                return jsonify({'error': 'tld_count must be a whole number'}), 400
        if value < 0:
            return jsonify({'error': 'tld_count must be >= 0'}), 400

    conn = get_db()
    try:
        cursor = conn.cursor()
        old_row = cursor.execute(
            "SELECT domain_name, min_offer, floor_price, buy_now_price, target_price "
            "FROM domains WHERE id = ?", (domain_id,)
        ).fetchone()
        if old_row is None:
            return jsonify({'error': 'Domain not found'}), 404

        # Validate status / jev_decision before writing (DB enums)
        if field == 'status':
            st_val = str(value or '').strip()
            if st_val not in ('Actif', 'Vendu', 'Expiré'):
                conn.close()
                return jsonify({'error': 'Invalid status (must be one of: Actif, Vendu, Expiré)'}), 400
            value = st_val
        elif field == 'jev_decision':
            jd_val = str(value or '').strip().upper()
            if jd_val not in ('RENEW', 'DROP', 'REVIEW', 'N/A'):
                conn.close()
                return jsonify({'error': 'Invalid jev_decision (must be one of: RENEW, DROP, REVIEW, N/A)'}), 400
            value = jd_val

        # Cloudflare guard: never allow setting an active sales_lander on a CF
        # domain (page served by Cloudflare). Operator ns_locked (0 or 1) is respected.
        _, is_cf = _cloudflare_locked(cursor, domain_id)
        if is_cf:
            if field == 'sales_lander' and str(value or '').strip().lower() not in ('', 'none'):
                conn.close()
                return jsonify({'error': 'Cloudflare domain: cannot set an active sales_lander (sales page served by Cloudflare)'}), 403

        # Financial invariant before the UPDATE (the domain keeps 4 consistent
        # prices min_offer <= floor_price <= target_price <= buy_now_price).
        if field in ('buy_now_price', 'floor_price', 'min_offer', 'target_price'):
            if old_row is not None:
                cand = {
                    'min_offer': old_row['min_offer'],
                    'floor_price': old_row['floor_price'],
                    'buy_now_price': old_row['buy_now_price'],
                    'target_price': old_row['target_price'],
                }
                cand[field] = value if value is not None else 0.0
                ok_inv, err_inv = _validate_price_invariant(
                    cand['min_offer'], cand['floor_price'], cand['buy_now_price'], cand['target_price'])
                if not ok_inv:
                    conn.close()
                    return jsonify({'error': err_inv}), 400

        # SQL identifier interpolation: SAFE - `field` was validated against
        # ALLOWED_DOMAIN_FIELDS above (hardcoded allow-list); never pass user
        # input here. (Audit D-1, Low.)
        cursor.execute(f"UPDATE domains SET {field} = ? WHERE id = ?", (value, domain_id))
        # CON-F3: durable delist intent in the SAME transaction as the
        # status change (a crash between commit and cascade must not lose
        # the delist of a freshly sold domain).
        if field == 'status' and value == 'Vendu' and old_row is not None:
            _enqueue_pending_delist(conn, domain_id, old_row['domain_name'],
                                    reason='status_sold')
        conn.commit()
        if field in ('min_offer', 'floor_price', 'buy_now_price', 'target_price') \
                and old_row is not None and value is not None:
            _record_price_history(
                conn, domain_id, old_row['domain_name'],
                {f: old_row[f] for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price')},
                {field: value}, source='manual')
        # Universal Delist Cascade: manual switch to 'Vendu' -> automatic delist
        if field == 'status' and value == 'Vendu':
            row = cursor.execute("SELECT domain_name FROM domains WHERE id = ?", (domain_id,)).fetchone()
            if row:
                report = _finalize_or_retry_delist(conn, domain_id, row['domain_name'],
                                                   reason='status_sold', delete_local_domain=False)
                _done = [k for k, v in (report.get('external') or {}).items() if str(v).startswith('ok')]
                _pending = bool(report.get('pending_retry'))
                if _pending:
                    _msg = ('Marked SOLD - marketplace delisting partially failed and will be '
                            'retried automatically (pending).')
                elif _done:
                    _msg = ('Marked SOLD — delisted automatically: ' + ', '.join(sorted(_done)))
                else:
                    _msg = 'Status updated.'
                return jsonify({'success': True, 'delist_pending': _pending,
                                'message': _msg, 'cascade': report})
        return jsonify({'success': True})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/update_marketplace', methods=['POST'])
def api_update_marketplace():
    data = request.get_json() or {}
    domain_id = data.get('domain_id')
    marketplace = data.get('marketplace')
    is_listed = data.get('is_listed')
    listing_price = data.get('listing_price')

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?", (domain_id, marketplace))
        existing = cursor.fetchone()

        if is_listed is False:
            cursor.execute("DELETE FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?", (domain_id, marketplace))
        else:
            price_val = float(listing_price) if listing_price else None
            if existing:
                cursor.execute("UPDATE marketplace_listings SET listing_price = ?, listing_status = 'Active' WHERE domain_id = ? AND marketplace = ?", (price_val, domain_id, marketplace))
            else:
                cursor.execute("INSERT INTO marketplace_listings (domain_id, marketplace, listing_price, listing_status, listed_date) VALUES (?, ?, ?, 'Active', ?)", (domain_id, marketplace, price_val, date.today().isoformat()))

        conn.commit()
        return jsonify({'success': True})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/add_domain', methods=['POST'])
def api_add_domain():
    data = request.get_json() or {}
    domain_name = normalize_domain_name(data.get('domain_name', ''))
    if not domain_name:
        return jsonify({'error': 'Invalid domain name — letters/digits/hyphens only, TLD required (ex: example.com)'}), 400
    tld = '.' + domain_name.split('.')[-1]

    # Numeric fields: controlled error (400) instead of an unhandled exception (500)
    try:
        jev_confidence = float(data.get('jev_confidence') or 0.50)
        renewal_cost = float(data.get('renewal_cost') or _renewal_cost_for_tld(tld))
    except (TypeError, ValueError):
        return jsonify({'error': 'jev_confidence et renewal_cost doivent etre des nombres'}), 400
    price_values = {}
    for f in ('buy_now_price', 'floor_price', 'min_offer', 'target_price', 'purchase_cost'):
        v = data.get(f)
        if v in (None, ''):
            price_values[f] = None
        else:
            try:
                price_values[f] = float(v)
            except (TypeError, ValueError):
                return jsonify({'error': f'{f} must be a number'}), 400

    # Financial invariant (canonical): min_offer <= floor_price <= target_price <= buy_now_price
    ok_inv, inv_msg = _validate_price_invariant(
        price_values['min_offer'], price_values['floor_price'],
        price_values['buy_now_price'], price_values['target_price'])
    if not ok_inv:
        return jsonify({'error': inv_msg}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (domain_name,))
        if cursor.fetchone():
            conn.close()
            return jsonify({'error': f'Domain already in the portfolio: {domain_name}'}), 409
        # Base onboarding fields: expiration, current NS, NS/records locks,
        # lander - received by the add modal (before 2026-11-10 they were ignored).
        expiration_date = (data.get('expiration_date') or '').strip() or None
        current_nameservers = (data.get('current_nameservers') or '').strip()
        ns_locked = 1 if data.get('ns_locked') in (1, True, '1', 'true') else 0
        records_unlocked = 1 if data.get('records_unlocked') in (1, True, '1', 'true') else 0
        sales_lander = (data.get('sales_lander') or '').strip().lower()
        if sales_lander not in SALES_LANDER_KEYS and sales_lander != '':
            sales_lander = ''
        ns_list_add = [n.strip() for n in current_nameservers.split(',') if n.strip()]
        if RegistrarManager.is_cloudflare_ns(ns_list_add) and sales_lander not in ('', 'none'):
            conn.close()
            return jsonify({'error': 'Cloudflare domain: cannot set an active sales_lander (sales page served by Cloudflare)'}), 403
        cursor.execute('''
            INSERT INTO domains (domain_name, tld, category, jev_decision, jev_confidence, renewal_cost, buy_now_price, floor_price, min_offer, target_price, purchase_cost, status, registrar, notes,
                                 expiration_date, current_nameservers, ns_locked, records_unlocked, sales_lander)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Actif', ?, ?, ?, ?, ?, ?, ?)
        ''', (
            domain_name, tld, data.get('category', 'Brandable'), data.get('jev_decision', 'REVIEW'),
            jev_confidence, renewal_cost,
            price_values['buy_now_price'], price_values['floor_price'], price_values['min_offer'],
            price_values['target_price'], price_values['purchase_cost'],
            data.get('registrar', 'Dynadot'), data.get('notes', ''),
            expiration_date, current_nameservers, ns_locked, records_unlocked, sales_lander
        ))
        conn.commit()
        return jsonify({'success': True, 'domain': domain_name})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/add_domains_batch', methods=['POST'])
def api_add_domains_batch():
    """Acquisition Center 2026 - single or bulk add (max 100 domains) with
    auto-calibration of the 4 prices (Min<=Floor<=BIN<=Target invariant guaranteed) and
    one-click onboarding pipeline (registrar sync, 5 TXT + 5 marketplaces,
    Purelymail Catch-All, HTTPS Sales Page).
    Backward compat: payload without the "domains" key = 1 domain (legacy
    /api/add_domain format); without the "onboarding" key = plain insert (zero onboarding).
    dry_run=true: full preview WITHOUT any write (no DB, no API)."""
    data = request.get_json() or {}
    if 'domains' in data:
        specs = data.get('domains')
        if not isinstance(specs, list) or not specs:
            return jsonify({'error': '"domains" must be a non-empty array'}), 400
        if len(specs) > 100:
            return jsonify({'error': 'Maximum 100 domains per batch'}), 400
        onb_raw = data.get('onboarding') or {}
        dry_run = bool(data.get('dry_run'))
        onb = {
            'sync_registrar': bool(onb_raw.get('sync_registrar', True)),
            'push_txt_verifications': bool(onb_raw.get('push_txt_verifications', True)),
            'enable_catchall': bool(onb_raw.get('enable_catchall', True)),
            'apply_https_lander': bool(onb_raw.get('apply_https_lander', True)),
            'list_on_marketplaces': bool(onb_raw.get('list_on_marketplaces', True)),
            # Sales Page strategy on add (3-step assistant):
            #   keep       = keep the NS + push 301/records (default)
            #   afternic_ns= switch the NS to ns1/ns2.afternic.com (15% commission)
            #   sedo_ns    = switch the NS to ns1/ns2.sedoparking.com
            #   manual     = nothing automatic, the CRM returns the values to paste
            'ns_strategy': (str(onb_raw.get('ns_strategy') or 'keep').strip().lower()
                            if str(onb_raw.get('ns_strategy') or 'keep').strip().lower()
                            in ('keep', 'afternic_ns', 'sedo_ns', 'manual') else 'keep'),
            # Subset of marketplaces to list (None = the 5 by default)
            'marketplaces': ([m for m in (onb_raw.get('marketplaces') or [])
                              if m in MARKETPLACE_KEYS] or None),
        }
    else:
        specs = [data]
        onb = {k: False for k in ('sync_registrar', 'push_txt_verifications',
                                  'enable_catchall', 'apply_https_lander', 'list_on_marketplaces')}
        dry_run = False
    conn = get_db()
    results = []
    try:
        for spec in specs:
            if not isinstance(spec, dict):
                results.append({'domain_name': None, 'status': 'error',
                                'error': 'Invalid entry (object required)', 'steps': [], 'plan': None})
                continue
            try:
                results.append(_process_add_domain_spec(conn, spec, onb, dry_run))
            except Exception as e:
                results.append({'domain_name': spec.get('domain_name') if isinstance(spec, dict) else None,
                                'status': 'error', 'error': str(e)[:200], 'steps': [], 'plan': None})
    finally:
        conn.close()
    added = sum(1 for r in results if r['status'] == 'added')
    dups = sum(1 for r in results if r['status'] == 'duplicate')
    errs = sum(1 for r in results if r['status'] == 'error')
    return jsonify({'success': errs == 0, 'dry_run': dry_run, 'added': added,
                    'duplicates': dups, 'errors': errs, 'results': results})


@bp.route('/api/delete_domain', methods=['POST'])
def api_delete_domain():
    data = request.get_json(silent=True) or {}
    try:
        domain_id = int(data.get('domain_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid domain_id'}), 400
    conn = get_db()
    try:
        row = conn.execute("SELECT domain_name FROM domains WHERE id = ?", (domain_id,)).fetchone()
        domain_name = (row[0] if row else '').strip().lower()
        # Universal Delist Cascade: 5 marketplaces + Purelymail + mirror cleanup + local purge
        delist_report = (_cascade_delist_everywhere(conn, domain_id, domain_name,
                                                    reason='deleted_manual', delete_local_domain=True)
                         if domain_name else {})
        _done = [k for k, v in (delist_report.get('external') or {}).items() if str(v).startswith('ok')]
        return jsonify({'success': True,
                        'message': ('Deleted and delisted automatically: ' + ', '.join(sorted(_done)))
                                   if _done else 'Deleted.',
                        'delist': delist_report})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/archive/domains', methods=['GET'])
def api_archive_list():
    """Liste l'archive des domaines purges (type: all|deleted|dropped, search, limit<=500)."""
    t = (request.args.get('type') or 'all').strip().lower()
    if t not in ('all', 'deleted', 'dropped'):
        t = 'all'
    search = (request.args.get('search') or '').strip().lower()
    try:
        limit = max(1, min(int(request.args.get('limit') or 200), 500))
    except (TypeError, ValueError):
        limit = 200
    conn = get_db()
    try:
        cursor = conn.cursor()
        where, params = [], []
        if t != 'all':
            where.append("archive_type = ?")
            params.append(t)
        if search:
            where.append("domain_name LIKE ?")
            params.append('%' + search + '%')
        wsql = (' WHERE ' + ' AND '.join(where)) if where else ''
        items = [row_to_dict(r) for r in cursor.execute(
            'SELECT * FROM deleted_domains_archive' + wsql +
            ' ORDER BY id DESC LIMIT ?', params + [limit]).fetchall()]
        # Current lifecycle stage (recomputed on display, zero network)
        # + restore gate "Recovery = Yes/No".
        for it in items:
            exp_for_stage = it.get('expiration_date')
            if not exp_for_stage:
                # Fallback: expiration in the snapshot (archive rows without a date column).
                try:
                    _snap = json.loads(it.get('snapshot_json') or '{}')
                    if isinstance(_snap, dict):
                        exp_for_stage = _snap.get('expiration_date')
                except Exception:
                    exp_for_stage = None
            s = _expiry_lifecycle_stage(exp_for_stage)
            it['lifecycle_stage'] = s['stage']
            it['recoverable'] = 1 if s['recoverable'] else 0
            it['stage_label'] = s['label']
            it['recover_label'] = s['recover_label']
            it['stage_detail'] = s['detail']
        counts = {'deleted': 0, 'dropped': 0}
        for r in cursor.execute(
                "SELECT archive_type, COUNT(*) FROM deleted_domains_archive "
                "GROUP BY archive_type").fetchall():
            counts[r[0]] = r[1]
        return jsonify({'success': True, 'items': items, 'counts': counts})
    finally:
        conn.close()


@bp.route('/api/archive/domains/restore', methods=['POST'])
def api_archive_restore():
    """Restores an archived domain from snapshot_json (status='Actif'), traces
    dns_audit_logs 'archive_restored' (or 'archive_merged_restore'), removes
    the archive entry. If the domain already exists in domains: smart merge
    of the archived metadata into the active row (200,
    merged=True); explicit 409 only if the active row is already priced
    and merge_if_exists is not passed."""
    data = request.get_json(silent=True) or {}
    try:
        aid = int(data.get('archive_id'))
    except (TypeError, ValueError):
        return jsonify({'error': 'archive_id required (integer)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT * FROM deleted_domains_archive WHERE id = ?", (aid,)).fetchone()
        if not row:
            return jsonify({'error': 'Archive entry not found'}), 404
        try:
            snap = json.loads(row['snapshot_json'] or '{}')
        except Exception:
            snap = {}
        if not isinstance(snap, dict):
            snap = {}
        name = normalize_domain_name(str(snap.get('domain_name') or row['domain_name'] or '')) or ''
        if not name:
            return jsonify({'error': 'Archive entry has no usable domain_name'}), 400

        existing = cursor.execute(
            "SELECT id, buy_now_price, expiration_date, current_nameservers, dns_provider "
            "FROM domains WHERE domain_name = ?", (name,)).fetchone()

        if existing:
            # Merge allowed only if the lifecycle stage is
            # "Recovery = Yes" (Expiration / Auto-Renew Grace / Redemption).
            cur_exp_live = str(existing['expiration_date'] or '')[:10]
            if cur_exp_live and cur_exp_live < date.today().isoformat():
                stage_info = _expiry_lifecycle_stage(cur_exp_live, None)
                if not stage_info['recoverable']:
                    return jsonify({
                        'error': f"Domain stage: {stage_info['label']} - Recovery: {stage_info['recover_label']}. "
                                 f"{stage_info['detail']}. Restore forbidden."
                    }), 409
            # Conflict: active row already present (registrar sync re-import, etc.)
            if existing['buy_now_price'] is not None and not data.get('merge_if_exists'):
                return jsonify({
                    'error': f"Domain already active in portfolio.db (id #{existing['id']}, priced). "
                             f"Re-send with merge_if_exists=true to merge the archived metadata, "
                             f"or purge the archive entry first."
                }), 409
            ns_list = [n.strip() for n in (existing['current_nameservers'] or '').split(',') if n.strip()]
            is_cf = ((existing['dns_provider'] or '').strip().lower() == 'cloudflare') \
                or bool(RegistrarManager.is_cloudflare_ns(ns_list))
            fields = {}
            for f in ('buy_now_price', 'floor_price', 'min_offer', 'target_price',
                      'purchase_cost', 'renewal_cost', 'category', 'folder',
                      'display_name', 'notes', 'jev_decision', 'jev_confidence',
                      'dnrater_bin_usd', 'dnrater_estimated_at', 'dnrater_note'):
                if f in snap and snap[f] is not None:
                    fields[f] = snap[f]
            if not is_cf and snap.get('sales_lander'):
                fields['sales_lander'] = snap['sales_lander']
            # Never overwrite a newer expiration_date, nor the live NS present,
            # nor import a past expiration by merge.
            snap_exp = str(snap.get('expiration_date') or '')[:10]
            cur_exp = str(existing['expiration_date'] or '')[:10]
            if snap_exp and (not cur_exp or snap_exp > cur_exp) and snap_exp >= date.today().isoformat():
                fields['expiration_date'] = snap_exp
            # Normalize legacy target_price > buy_now_price snapshots into canonical order
            try:
                if fields.get('buy_now_price') is not None:
                    binv = float(fields['buy_now_price'])
                    if binv > 0:
                        flr = float(fields.get('floor_price') or 0) or 0.0
                        if flr > binv:
                            flr = binv
                            fields['floor_price'] = flr
                        tgt = fields.get('target_price')
                        if tgt is not None:
                            tgt_f = float(tgt)
                            if tgt_f > binv or (flr > 0 and tgt_f < flr):
                                lo = flr if flr > 0 else 0.0
                                tgt_n = round(lo + (binv - lo) * 0.60)
                                fields['target_price'] = max(lo, min(binv, tgt_n))
                        mn = fields.get('min_offer')
                        if mn is not None and flr > 0 and float(mn) > flr:
                            fields['min_offer'] = flr
            except (TypeError, ValueError):
                pass
            if fields:
                cursor.execute(
                    "UPDATE domains SET %s WHERE id = ?" % ", ".join("%s = ?" % f for f in fields),
                    [fields[f] for f in fields] + [existing['id']]
                )
            try:
                audit_dns(conn, existing['id'], 'archive_merged_restore', 'Archive',
                          {'from_archive_id': aid, 'archive_type': row['archive_type'],
                           'merged_fields': sorted(fields.keys())}, 'success')
            except Exception:
                pass
            cursor.execute("DELETE FROM deleted_domains_archive WHERE id = ?", (aid,))
            conn.commit()
            return jsonify({
                'success': True, 'merged': True, 'domain': name, 'domain_id': existing['id'],
                'message': f"{name} restored (archived prices and metadata merged into active domain, "
                           f"keeping expiration {existing['expiration_date'] or snap.get('expiration_date') or '-'})."
            })

        # Classic restore: the domain is absent from domains.
        # BATCH-3: FULL PARAMETER RESTORE with live renewal verification.
        snap_exp = str(snap.get('expiration_date') or '')[:10]
        arch_exp_dt = _parse_expiry(snap_exp) if snap_exp else None
        arch_expired = bool(arch_exp_dt is not None and arch_exp_dt < date.today())
        live_exp_str, live_exp_dt = None, None
        if arch_expired:
            # Mandatory live renewal check: the domain must have been renewed
            # at the registry (registrar API + RDAP) before it comes back.
            ok_renew, live_exp_str, live_exp_dt, renew_sources = _verify_live_renewal_for_restore(
                name, snap_exp, snap.get('registrar'))
            if not ok_renew:
                return jsonify({
                    'success': False,
                    'error_code': 'RENEWAL_NOT_DETECTED',
                    'domain': name,
                    'archived_expiration_date': snap_exp or None,
                    'live_expiration_date': live_exp_str,
                    'sources': renew_sources,
                    'error': ('Renewal not detected: the live expiration date is not in the '
                              'future or has not changed since the archived date (%s). '
                              'Renew the domain at the registrar first, then restore.'
                              % (snap_exp or 'n/a')),
                }), 409
        else:
            # Pre-expiration deletion: best-effort live date (no 409 gate -
            # the domain was never expired; equality with the archived date
            # is the expected outcome).
            _ok, live_exp_str, live_exp_dt, _src = _verify_live_renewal_for_restore(
                name, snap_exp, snap.get('registrar'))

        fields = {k: v for k, v in snap.items() if k in ALLOWED_DOMAIN_FIELDS and k != 'domain_name'}
        fields['status'] = 'Actif'
        if not fields.get('tld'):
            fields['tld'] = '.' + name.split('.')[-1]
        # Columns that are NOT free-form updatable (excluded from
        # ALLOWED_DOMAIN_FIELDS) but MUST be restored from our own archive
        # snapshot (server-side, no user free-form input).
        for f in ('marketplaces', 'dns_provider', 'dns_configured', 'current_nameservers',
                  'base_nameservers', 'dnrater_bin_usd', 'dnrater_estimated_at', 'dnrater_note'):
            if f in snap and snap[f] is not None:
                fields[f] = snap[f]
        # Live expiration date (renewed) wins over the archived date; the
        # archived date is the fallback (pre-expiration deletion).
        final_exp = live_exp_str or snap_exp
        if final_exp:
            fields['expiration_date'] = final_exp
            fe_dt = _parse_expiry(final_exp)
            if fe_dt is not None:
                fields['days_until_expiry'] = (fe_dt - date.today()).days
        # Price matrix normalization: snapshots from the OLD invariant
        # (target_price > buy_now_price) are normalized into the canonical
        # order min_offer <= floor_price <= target_price <= buy_now_price
        # (target recomputed at 60% of the way from floor to BIN, clamped).
        try:
            if fields.get('buy_now_price') is not None:
                binv = float(fields['buy_now_price'])
                if binv > 0:
                    flr = float(fields.get('floor_price') or 0) or 0.0
                    if flr > binv:
                        flr = binv
                        fields['floor_price'] = flr
                    tgt = fields.get('target_price')
                    if tgt is not None:
                        tgt_f = float(tgt)
                        if tgt_f > binv or (flr > 0 and tgt_f < flr):
                            lo = flr if flr > 0 else 0.0
                            tgt_n = round(lo + (binv - lo) * 0.60)
                            fields['target_price'] = max(lo, min(binv, tgt_n))
                    mn = fields.get('min_offer')
                    if mn is not None and flr > 0 and float(mn) > flr:
                        fields['min_offer'] = flr
        except (TypeError, ValueError):
            pass
        keys = list(fields.keys())
        cursor.execute(
            "INSERT INTO domains (%s) VALUES (%s)" % (
                ', '.join(['domain_name'] + keys),
                ', '.join(['?'] * (len(keys) + 1))
            ),
            [name] + [fields[k] for k in keys]
        )
        conn.commit()
        new_id = cursor.lastrowid
        try:
            audit_dns(conn, new_id, 'archive_restored', 'Archive',
                      {'from_archive_id': aid, 'archive_type': row['archive_type'],
                       'restored_fields': sorted(keys),
                       'live_expiration_date': live_exp_str}, 'success')
        except Exception:
            pass
        cursor.execute("DELETE FROM deleted_domains_archive WHERE id = ?", (aid,))
        conn.commit()
        # BATCH-3: automatic re-activation job (re-listing on the
        # pre-expiration marketplaces + Catch-All + Sales Lander).
        mps_field = str(snap.get('marketplaces') or '').lower()
        snap_mps = [m.strip() for m in mps_field.split(',') if m.strip()]
        listings = snap.get('listings')
        if isinstance(listings, dict):
            for k in listings:
                if k not in snap_mps:
                    snap_mps.append(k)
        buy_now_snap = float(snap.get('buy_now_price') or 0) or 0
        target_mps = [m for m in snap_mps if m in MARKETPLACE_KEYS]
        if not target_mps and buy_now_snap > 0:
            target_mps = list(MARKETPLACE_KEYS)  # default: the 6 canonical marketplaces
        had_catchall = (snap.get('catchall_status') in ('Active', 'Pending DNS', 'active', 1)
                        or bool(str(snap.get('catchall_target') or '').strip()))
        prev_lander = str(snap.get('sales_lander') or '').strip().lower()
        if prev_lander not in SALES_LANDER_KEYS:
            prev_lander = 'none'
        job_id = None
        try:
            job_id = _job_start(
                _run_restore_realign_job, new_id, name, target_mps, had_catchall, prev_lander,
                job_type='restore_realign', fingerprint='restore_realign:%s' % name,
                domain=name, with_job=True)
        except Exception:
            job_id = None
        return jsonify({
            'success': True, 'domain': name, 'domain_id': new_id,
            'job_id': job_id,
            'expiration_date': final_exp,
            'previous_expiration_date': snap_exp or None,
            'restored_params': {k: fields.get(k) for k in (
                'buy_now_price', 'target_price', 'floor_price', 'min_offer',
                'dnrater_bin_usd', 'catchall_status', 'catchall_target',
                'sales_lander', 'marketplaces', 'ns_locked', 'folder', 'category')},
            'realignment': {'marketplaces': target_mps, 'catchall': bool(had_catchall),
                            'sales_lander': prev_lander if prev_lander != 'none' else None},
            'stage': 'renewed' if arch_expired else 'active',
            'recoverable': 1,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/archive/domains/purge', methods=['POST'])
def api_archive_purge():
    """Suppression definitive des entrees d'archive selectionnees (max 500 ids)."""
    data = request.get_json(silent=True) or {}
    ids = data.get('archive_ids') or []
    if not isinstance(ids, list):
        return jsonify({'error': 'archive_ids must be an array'}), 400
    clean_ids = []
    for i in list(ids)[:500]:
        try:
            clean_ids.append(int(i))
        except (TypeError, ValueError):
            continue
    if not clean_ids:
        return jsonify({'error': 'archive_ids must contain integers'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM deleted_domains_archive WHERE id IN (%s)"
            % ','.join(['?'] * len(clean_ids)), clean_ids)
        conn.commit()
        return jsonify({'success': True, 'purged': cursor.rowcount})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/white_label', methods=['GET'])
def api_white_label_get():
    """Current white-label charter + sovereign-lander domains."""
    settings = _white_label_current()
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT domain_name, buy_now_price FROM domains WHERE sales_lander = 'sovereign' "
            "AND status != 'Vendu' "
            "AND lower(COALESCE(dns_provider, '')) != 'cloudflare' "
            "AND lower(COALESCE(current_nameservers, '')) NOT LIKE '%.ns.cloudflare.com%' "
            "ORDER BY domain_name").fetchall()
        sovereign = [{'domain_name': r['domain_name'],
                      'price': float(r['buy_now_price'] or 0)} for r in rows]
    finally:
        conn.close()
    return jsonify({'success': True, 'settings': settings,
                    'vps_ip': settings.get('vps_ip', ''),
                    'vps_ip_source': settings.get('vps_ip_source', 'unset'),
                    'sovereign_domains': sovereign, 'sovereign_count': len(sovereign)})


@bp.route('/api/white_label', methods=['POST'])
def api_white_label_save():
    """Saves the white-label charter (strict validation, upsert app_settings)."""
    data = request.get_json(silent=True) or {}
    raw_db = _white_label_read()
    cur = _white_label_current()
    saved = {}
    for name, db_key, max_len in WHITE_LABEL_SETTINGS:
        raw = data.get(name)
        if raw is None:
            saved[db_key] = raw_db.get(db_key, '') if name == 'vps_ip' else cur[name]
            continue
        if name == 'vps_ip':
            val = str(raw).strip()
            if val:
                valid_ip = _validate_public_ipv4(val)
                if not valid_ip:
                    return jsonify({
                        'success': False,
                        'error': 'vps_ip must be a valid public IPv4 address (no loopback, private, link-local, multicast, or non-IPv4)',
                    }), 400
                saved[db_key] = valid_ip
            else:
                saved[db_key] = ''
            continue
        val = str(raw).strip()
        if name == 'show_price':
            val = '1' if val in ('1', 'true', 'on', 'yes') else '0'
        if len(val) > max_len:
            return jsonify({'success': False, 'error': '%s: max %d characters' % (name, max_len), 'status': 400}), 400
        if name in ('x_url', 'linkedin_url'):
            # Empty is allowed; otherwise a full http(s) URL without spaces.
            # Rejects javascript:, data:, and any non-http(s) scheme.
            if val and not re.fullmatch(r'https?://[^\s]+', val):
                return jsonify({
                    'success': False,
                    'error': '%s must be a full http:// or https:// URL without spaces' % name,
                }), 400
        if name in ('logo_url', 'favicon_url'):
            if val:
                try:
                    val = _validate_brand_asset_field(name, val)
                except ValueError as ve:
                    return jsonify({'success': False, 'error': '%s: %s' % (name, ve), 'status': 400}), 400
            saved[db_key] = val
            continue
        if name == 'accent_color':
            if not re.fullmatch(r'#[0-9a-fA-F]{6}', val):
                return jsonify({'error': 'accent_color must be a hex color like #10b981'}), 400
        if name == 'storefront_domain':
            val = val.lower()
            if val and not re.fullmatch(r'[a-z0-9.-]+', val):
                return jsonify({'error': 'storefront_domain must be a plain hostname (lower case)'}), 400
        if name == 'tracker_provider':
            val = val.lower()
            if val not in ('', 'clarity', 'ga4'):
                return jsonify({'error': "tracker_provider must be 'clarity' or 'ga4'"}), 400
        if name == 'tracker_id' and val and not re.fullmatch(r'[A-Za-z0-9._-]{1,100}', val):
            return jsonify({'error': 'tracker_id: alphanumerics, dot, dash, underscore only (max 100)'}), 400
        saved[db_key] = val
    conn = get_db()
    try:
        for k, v in saved.items():
            conn.execute("INSERT INTO app_settings (key, value) VALUES (?, ?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (k, v))
        conn.commit()
    finally:
        conn.close()
    updated = _white_label_current()
    return jsonify({
        'success': True,
        'settings': updated,
        'vps_ip': updated.get('vps_ip', ''),
        'vps_ip_source': updated.get('vps_ip_source', 'unset'),
    })


@bp.route('/api/snapshots', methods=['GET'])
def api_snapshots_list():
    """Lists the portfolio snapshots (newest first) with deltas."""
    try:
        limit = min(max(int(request.args.get('limit', 52) or 52), 1), 200)
    except (TypeError, ValueError):
        limit = 52
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT * FROM portfolio_snapshots ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        items = [dict(r) for r in rows]
    finally:
        conn.close()
    for i, it in enumerate(items):
        prev = items[i + 1] if i + 1 < len(items) else None
        it['delta'] = None
        if prev:
            it['delta'] = {f: round(float(it.get(f) or 0) - float(prev.get(f) or 0), 2)
                           for f in SNAPSHOT_KPI_FIELDS}
    return jsonify({'success': True, 'count': len(items), 'snapshots': items})


@bp.route('/api/snapshots', methods=['POST'])
def api_snapshots_create():
    """Triggers a manual portfolio snapshot."""
    stype = ((request.get_json(silent=True) or {}).get('type') or 'manual').strip().lower()
    if stype not in ('daily', 'weekly', 'manual'):
        return jsonify({'error': "type must be 'daily', 'weekly' or 'manual'"}), 400
    snap = take_portfolio_snapshot(stype)
    return jsonify({'success': True, 'snapshot': snap})


@bp.route('/api/import/parse-csv', methods=['POST'])
def api_import_parse_csv():
    """Preview of an import CSV (upload <= 10 MB .csv/.tsv/.txt or JSON text) - 0 DB write."""
    source_hint = 'auto'
    text = None
    if request.content_type and request.content_type.startswith('multipart/form-data'):
        f = request.files.get('file')
        if not f or not f.filename:
            return jsonify({'error': 'multipart field "file" required'}), 400
        fname = f.filename.lower()
        if not fname.endswith(('.csv', '.tsv', '.txt')):
            return jsonify({'error': 'Only .csv, .tsv or .txt files are accepted'}), 400
        raw = f.read()
        if len(raw) > IMPORT_MAX_FILE_BYTES:
            return jsonify({'error': 'File too large (max 10 MB)'}), 400
        text = raw.decode('utf-8-sig', errors='replace')
        source_hint = (request.form.get('source') or 'auto').strip().lower() or 'auto'
    else:
        data = request.get_json(silent=True) or {}
        text = data.get('text')
        if not isinstance(text, str) or not text.strip():
            return jsonify({'error': 'Provide a file upload (field "file") or JSON '
                                      '{"text": "...", "source": "..."}'}), 400
        source_hint = (data.get('source') or 'auto').strip().lower() or 'auto'
    if source_hint not in IMPORT_SOURCES:
        return jsonify({'error': 'Invalid source (auto|afternic|sedo|atom|sudos|spaceship|generic)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        items, invalid, detected = _parse_import_csv(text, source_hint, conn)
        names = [it['domain_name'] for it in items]
        existing = set()
        for i in range(0, len(names), 500):
            chunk = names[i:i + 500]
            if chunk:
                q = ("SELECT domain_name FROM domains WHERE domain_name IN (%s)"
                     % ','.join(['?'] * len(chunk)))
                existing.update(r[0] for r in cursor.execute(q, chunk).fetchall())
        new_count = 0
        for it in items:
            it['exists'] = it['domain_name'] in existing
            if not it['exists']:
                new_count += 1
        return jsonify({'success': True, 'detected_source': detected, 'total': len(items),
                        'new_count': new_count, 'existing_count': len(items) - new_count,
                        'invalid_lines': invalid, 'items': items})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/import/commit', methods=['POST'])
def api_import_commit():
    """Commits an import (max 500 items): new domains via
    _process_add_domain_spec + optional price update of existing domains
    (financial invariant + history source='import_csv').
    Batch > 15 items without network onboarding = fast local insert only."""
    data = request.get_json(silent=True) or {}
    items = data.get('items')
    if not isinstance(items, list) or not items:
        return jsonify({'error': '"items" must be a non-empty array'}), 400
    if len(items) > IMPORT_MAX_LINES:
        return jsonify({'error': 'Maximum %d domains per import' % IMPORT_MAX_LINES}), 400
    update_existing = bool(data.get('update_existing_prices'))
    onb_raw = data.get('onboarding') or {}
    if not isinstance(onb_raw, dict):
        onb_raw = {}
    ns_strategy = str(onb_raw.get('ns_strategy') or 'keep').strip().lower()
    if ns_strategy not in ('keep', 'afternic_ns', 'sedo_ns', 'manual'):
        ns_strategy = 'keep'
    onb = {
        'sync_registrar': bool(onb_raw.get('sync_registrar', False)),
        'push_txt_verifications': bool(onb_raw.get('push_txt_verifications', False)),
        'enable_catchall': bool(onb_raw.get('enable_catchall', False)),
        'apply_https_lander': bool(onb_raw.get('apply_https_lander', False)),
        'list_on_marketplaces': bool(onb_raw.get('list_on_marketplaces', False)),
        'ns_strategy': ns_strategy,
        'marketplaces': ([m for m in (onb_raw.get('marketplaces') or [])
                          if m in MARKETPLACE_KEYS] or None),
    }
    onb_network = (onb['sync_registrar'] or onb['push_txt_verifications'] or
                   onb['list_on_marketplaces'] or onb['apply_https_lander'] or
                   ns_strategy not in ('keep', 'manual'))
    if len(items) > 15 and not onb_network:
        onb = {'sync_registrar': False, 'push_txt_verifications': False,
               'enable_catchall': False, 'apply_https_lander': False,
               'list_on_marketplaces': False, 'ns_strategy': 'keep', 'marketplaces': None}
    conn = get_db()
    added = updated = skipped = 0
    errors, results = [], []
    try:
        cursor = conn.cursor()
        for it in items:
            if not isinstance(it, dict):
                errors.append({'domain_name': None, 'error': 'Invalid entry (object required)'})
                continue
            dn = normalize_domain_name(str(it.get('domain_name') or ''))
            if not dn:
                errors.append({'domain_name': None, 'error': 'Invalid domain name'})
                continue
            existing_row = cursor.execute(
                "SELECT id, min_offer, floor_price, buy_now_price, target_price, purchase_cost "
                "FROM domains WHERE domain_name = ?", (dn,)).fetchone()
            if existing_row is not None:
                if not update_existing:
                    skipped += 1
                    results.append({'domain_name': dn, 'status': 'skipped',
                                    'error': 'Already present (update_existing_prices=false)'})
                    continue
                provided, bad = {}, False
                for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price',
                          'purchase_cost'):
                    if it.get(f) not in (None, ''):
                        v = _import_num(it.get(f))
                        if v is None:
                            errors.append({'domain_name': dn, 'error': f'{f} must be a number'})
                            bad = True
                            break
                        provided[f] = v
                if bad:
                    continue
                if not provided:
                    skipped += 1
                    results.append({'domain_name': dn, 'status': 'skipped',
                                    'error': 'No price fields provided'})
                    continue
                merged = {
                    'min_offer': existing_row['min_offer'],
                    'floor_price': existing_row['floor_price'],
                    'buy_now_price': existing_row['buy_now_price'],
                    'target_price': existing_row['target_price'],
                }
                for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price'):
                    if f in provided:
                        merged[f] = provided[f]
                ok_inv, inv_msg = _validate_price_invariant(
                    merged['min_offer'], merged['floor_price'],
                    merged['buy_now_price'], merged['target_price'])
                if not ok_inv:
                    skipped += 1
                    errors.append({'domain_name': dn, 'error': inv_msg})
                    results.append({'domain_name': dn, 'status': 'error', 'error': inv_msg})
                    continue
                upds, params = [], []
                for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price',
                          'purchase_cost'):
                    if f in provided:
                        upds.append(f"{f} = ?")
                        params.append(provided[f])
                params.append(existing_row['id'])
                # SQL identifier interpolation: SAFE - upds is built from the
                # hardcoded price-field tuple above (fixed literals only). (D-1)
                cursor.execute(f"UPDATE domains SET {', '.join(upds)} WHERE id = ?", params)
                conn.commit()
                _record_price_history(
                    conn, existing_row['id'], dn,
                    {f: existing_row[f] for f in ('min_offer', 'floor_price',
                                                  'buy_now_price', 'target_price')},
                    {f: provided[f] for f in provided
                     if f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price')},
                    source='import_csv')
                updated += 1
                results.append({'domain_name': dn, 'status': 'updated',
                                'updated_fields': list(provided.keys())})
                continue
            spec = {
                'domain_name': dn,
                'buy_now_price': it.get('buy_now_price'),
                'floor_price': it.get('floor_price'),
                'min_offer': it.get('min_offer'),
                'target_price': it.get('target_price'),
                'purchase_cost': it.get('purchase_cost'),
                'category': it.get('category'),
                'registrar': it.get('registrar'),
                'folder': it.get('folder'),
                'notes': it.get('notes'),
                'expiration_date': it.get('expiration_date'),
            }
            rep = _process_add_domain_spec(conn, spec, onb, False)
            if rep.get('status') == 'added':
                added += 1
            elif rep.get('status') == 'duplicate':
                skipped += 1
            else:
                errors.append({'domain_name': dn, 'error': rep.get('error') or 'Insert failed'})
            results.append(rep)
        return jsonify({'success': True, 'added': added, 'updated': updated,
                        'skipped': skipped, 'errors': errors, 'results': results})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/domain/<int:did>/renewal_costs', methods=['POST'])
def api_renewal_cost_save(did):
    """Add or update a per-year renewal cost for a domain."""
    data = request.get_json() or {}
    try:
        year_number = int(data.get('year_number'))
        cost = float(data.get('cost'))
    except (TypeError, ValueError):
        return jsonify({'error': 'year_number and cost are required'}), 400
    if year_number < 1 or cost < 0:
        return jsonify({'error': 'year_number must be >= 1 and cost >= 0'}), 400
    currency = (data.get('currency') or 'USD').strip().upper()[:3] or 'USD'
    note = (data.get('note') or '').strip()
    conn = get_db()
    try:
        cursor = conn.cursor()
        if not cursor.execute("SELECT id FROM domains WHERE id = ?", (did,)).fetchone():
            return jsonify({'error': 'Domain not found'}), 404
        existing = cursor.execute(
            "SELECT id FROM renewal_costs WHERE domain_id = ? AND year_number = ?", (did, year_number)
        ).fetchone()
        if existing:
            cursor.execute(
                "UPDATE renewal_costs SET cost = ?, currency = ?, note = ? WHERE id = ?",
                (cost, currency, note, existing['id'])
            )
        else:
            cursor.execute(
                "INSERT INTO renewal_costs (domain_id, year_number, cost, currency, note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (did, year_number, cost, currency, note, datetime.now().isoformat())
            )
        conn.commit()
        _sync_domain_renewal_cost(conn, did)
        cursor.execute("SELECT * FROM renewal_costs WHERE domain_id = ? ORDER BY year_number ASC", (did,))
        costs = [row_to_dict(r) for r in cursor.fetchall()]
        total = round(sum(c['cost'] or 0 for c in costs if (c.get('year_number') or 0) >= 2), 2)
        return jsonify({'success': True, 'renewal_costs': costs, 'total_renewal_cost': total})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/renewal_cost/<int:cid>', methods=['DELETE'])
def api_renewal_cost_delete(cid):
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM renewal_costs WHERE id = ?", (cid,)).fetchone()
        if not row:
            return jsonify({'error': 'Cost entry not found'}), 404
        domain_id = row['domain_id']
        cursor.execute("DELETE FROM renewal_costs WHERE id = ?", (cid,))
        conn.commit()
        _sync_domain_renewal_cost(conn, domain_id)
        cursor.execute("SELECT * FROM renewal_costs WHERE domain_id = ? ORDER BY year_number ASC", (domain_id,))
        costs = [row_to_dict(r) for r in cursor.fetchall()]
        total = round(sum(c['cost'] or 0 for c in costs if (c.get('year_number') or 0) >= 2), 2)
        return jsonify({'success': True, 'renewal_costs': costs, 'total_renewal_cost': total})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/domain/<int:did>/offers', methods=['POST'])
def api_offer_add(did):
    """Add a received offer for a domain (amount + where the offer was received)."""
    data = request.get_json() or {}
    try:
        amount = float(data.get('amount'))
    except (TypeError, ValueError):
        return jsonify({'error': "Offer amount required (number > 0)"}), 400
    if amount <= 0:
        return jsonify({'error': 'The offer amount must be > 0'}), 400
    source = (data.get('source') or '').strip()
    if not source:
        return jsonify({'error': "Source required - where did you receive this offer?"}), 400
    note = (data.get('note') or '').strip()
    conn = get_db()
    try:
        cursor = conn.cursor()
        if not cursor.execute("SELECT id FROM domains WHERE id = ?", (did,)).fetchone():
            return jsonify({'error': 'Domain not found'}), 404
        cursor.execute(
            "INSERT INTO offers (domain_id, amount, source, note, created_at) VALUES (?, ?, ?, ?, ?)",
            (did, amount, source, note, datetime.now().isoformat())
        )
        conn.commit()
        cursor.execute("SELECT * FROM offers WHERE domain_id = ? ORDER BY amount DESC", (did,))
        offers = [row_to_dict(r) for r in cursor.fetchall()]
        return jsonify({'success': True, 'offers': offers, 'max_offer': round(max(o['amount'] for o in offers), 2)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/offer/<int:oid>', methods=['DELETE'])
def api_offer_delete(oid):
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM offers WHERE id = ?", (oid,)).fetchone()
        if not row:
            return jsonify({'error': 'Offer not found'}), 404
        domain_id = row['domain_id']
        cursor.execute("DELETE FROM offers WHERE id = ?", (oid,))
        conn.commit()
        cursor.execute("SELECT * FROM offers WHERE domain_id = ? ORDER BY amount DESC", (domain_id,))
        offers = [row_to_dict(r) for r in cursor.fetchall()]
        return jsonify({'success': True, 'offers': offers, 'max_offer': round(max((o['amount'] for o in offers), default=0), 2)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/lander/presets')
def api_lander_presets():
    """Returns the available Sales Page profiles (A / CNAME)."""
    presets = {}
    for k in SALES_LANDER_KEYS:
        if k == 'none':
            continue
        presets[k] = {
            'label': SALES_LANDER_LABELS.get(k, k),
            'commission_note': SALES_LANDER_COMMISSION_NOTES.get(k, ''),
            'ns_preset': NS_TAKEOVER_PRESETS.get(k),
            **_get_lander_dns_targets(k, 'example.com', '')
        }
    return jsonify({
        'success': True,
        'presets': presets,
        'labels': SALES_LANDER_LABELS,
        'ns_takeover_presets': NS_TAKEOVER_PRESETS,
    })


@bp.route('/api/lander/redirect-url/<domain_name>', methods=['POST'])
def api_lander_redirect_url(domain_name):
    """Destination URL (FreeSSL) + console link for the Spaceship URL Redirect product."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400
    data = request.json or {}
    lander = (data.get('lander') or '').strip().lower()
    if lander in ('', 'none', 'spaceship'):
        return jsonify({'success': True, 'required': False, 'destination_url': '',
                        'console_url': '', 'label': ''})
    conn = get_db()
    try:
        url = _build_lander_redirect_url(lander, clean, conn=conn)
        return jsonify({
            'success': True,
            'required': True,
            'label': SALES_LANDER_LABELS.get(lander, lander),
            'destination_url': url,
            'console_url': 'https://www.spaceship.com/application/domains/' + clean,
        })
    finally:
        conn.close()


@bp.route('/api/lander/set/<int:domain_id>', methods=['POST'])
def api_lander_set_single(domain_id):
    """Sets the Sales Page (A / CNAME) of a domain in 1 click while preserving the Purelymail Catch-All (MX)
    and the verification TXT records. Strictly forbidden (403) on ALL Cloudflare domains."""
    data = request.json or {}
    lander = (data.get('lander') or 'none').strip().lower()
    strategy = (data.get('strategy') or 'dns_safe').strip().lower()
    allow_ns_change = data.get('allow_ns_change') in (True, 1, '1', 'true')
    if lander not in SALES_LANDER_KEYS:
        return jsonify({'success': False, 'error': f'Unknown sales lander: {lander}'}), 400
    if strategy not in ('dns_safe', 'ns_takeover'):
        return jsonify({'success': False, 'error': f'Invalid lander strategy: {strategy}'}), 400
    async_job = data.get('async_job') in (True, 1, '1', 'true')
    conn = get_db()
    cursor = conn.cursor()
    domain = None
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        dom_name = domain['domain_name']
        _, is_cf = _cloudflare_locked(cursor, domain_id)
        if is_cf:
            cf_blk = True
            if strategy == 'ns_takeover':
                _, cf_blk, _ = _cf_ns_change_blocked(cursor, domain_id)
            if cf_blk:
                cf_err = f'Forbidden: {dom_name} is on Cloudflare (active website, sales lander forbidden).'
                cf_step = [{'step': 'cloudflare_guard', 'status': 'failed', 'detail': cf_err}]
                return jsonify({
                    'success': False,
                    'status': 403,
                    'error': cf_err,
                    'domain': dom_name,
                    'lander': lander,
                    'lander_status': 'blocked_cloudflare',
                    'strategy': strategy,
                    'https_mode': 'none',
                    'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
                    'blocking_lock': None,
                    'steps': cf_step,
                }), 403
        if not async_job:
            raw_res = _apply_sales_lander_for_domain(
                conn, domain, lander,
                strategy=strategy, allow_ns_change=allow_ns_change, return_meta=True,
            )
            if isinstance(raw_res, dict):
                res = raw_res
            else:
                ok_v, steps_v, err_v = raw_res
                res = {
                    'ok': bool(ok_v),
                    'steps': steps_v,
                    'error': err_v,
                    'http_status': 200 if ok_v else (403 if 'Cloudflare' in (err_v or '') else 400),
                    'lander_status': 'applied' if ok_v else 'error',
                    'strategy': strategy,
                    'https_mode': 'none',
                    'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
                    'blocking_lock': None,
                }
            if not res.get('ok'):
                code = int(res.get('http_status') or 400)
                return jsonify({
                    'success': False,
                    'status': code,
                    'error': res.get('error'),
                    'domain': dom_name,
                    'lander': lander,
                    'lander_status': res.get('lander_status') or 'error',
                    'strategy': res.get('strategy') or strategy,
                    'https_mode': res.get('https_mode') or 'none',
                    'commission_note': res.get('commission_note') or SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
                    'blocking_lock': res.get('blocking_lock'),
                    'steps': res.get('steps') or [],
                    'catchall_disabled_warning': res.get('catchall_disabled_warning') or '',
                    'lander_delivery_mode': res.get('lander_delivery_mode') or '',
                    'lander_ns_provider': res.get('lander_ns_provider') or '',
                    'lander_active_label': res.get('lander_active_label') or '',
                    'catchall_impacted_by_ns': bool(res.get('catchall_impacted_by_ns', False)),
                }), code
            label = SALES_LANDER_LABELS.get(lander, lander)
            msg = f"Sales Page for {dom_name} set to: {label} (Catch-All MX and TXT preserved)"
            if res.get('catchall_disabled_warning'):
                msg = f"Sales Page for {dom_name} set to: {label} (NS Takeover active - PurelyMail Catch-All and registrar TXT disabled until base NS restored)"
            resp_ok = {
                'success': True,
                'domain': dom_name,
                'lander': lander,
                'sales_lander': '' if lander == 'none' else lander,
                'lander_status': res.get('lander_status') or 'applied',
                'strategy': res.get('strategy') or strategy,
                'https_mode': res.get('https_mode') or 'none',
                'commission_note': res.get('commission_note') or SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
                'blocking_lock': res.get('blocking_lock'),
                'steps': res.get('steps') or [],
                'catchall_disabled_warning': res.get('catchall_disabled_warning') or '',
                'lander_delivery_mode': res.get('lander_delivery_mode') or '',
                'lander_ns_provider': res.get('lander_ns_provider') or '',
                'lander_active_label': res.get('lander_active_label') or '',
                'catchall_impacted_by_ns': bool(res.get('catchall_impacted_by_ns', False)),
                'message': msg,
            }
            for _k in ('catchall_status', 'base_nameservers', 'current_nameservers', 'warning'):
                if _k in res:
                    resp_ok[_k] = res[_k]
            return jsonify(resp_ok)
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()
    dom_name = domain['domain_name']
    fp = 'lander_set:%s:%s:%s' % (dom_name, lander, strategy)
    try:
        job_id = _job_start(
            _run_lander_set_single, dom_name, lander, strategy, allow_ns_change,
            job_type='lander_set', fingerprint=fp, domain=dom_name)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({
        'success': True,
        'async': True,
        'job_id': job_id,
        'domain': dom_name,
        'lander': lander,
        'strategy': strategy,
        'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
        'message': f'Sales Page update started for {dom_name}',
    }), 202


@bp.route('/api/lander/set_bulk', methods=['POST'])
def api_lander_set_bulk():
    """Applies a Sales Page (A / CNAME) in bulk - asynchronous
    (returns job_id, tracked via GET /api/jobs/<job_id>)."""
    data = request.json or {}
    domain_ids = data.get('domain_ids') or []
    lander = (data.get('lander') or '').strip().lower()
    strategy = (data.get('strategy') or 'dns_safe').strip().lower()
    allow_ns_change = data.get('allow_ns_change') in (True, 1, '1', 'true')
    if not domain_ids or lander not in SALES_LANDER_KEYS:
        return jsonify({'success': False, 'error': 'domain_ids and a valid lander required'}), 400
    if strategy not in ('dns_safe', 'ns_takeover'):
        return jsonify({'success': False, 'error': f'Invalid lander strategy: {strategy}'}), 400
    # P2: identity = same lander on the same order-independent set of domains.
    # repr() of the sorted tuple is collision-free: a single element containing
    # ',' or ':' cannot be forged to match a different (legitimate) id list.
    fp = 'lander_set_bulk:%s:%s:%s' % (
        repr(tuple(sorted(str(d) for d in domain_ids))), lander, strategy)
    try:
        job_id = _job_start(
            _run_lander_set_bulk, domain_ids, lander, strategy, allow_ns_change,
            job_type='lander_set_bulk', fingerprint=fp)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({
        'success': True, 'async': True, 'job_id': job_id,
        'strategy': strategy,
        'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
    })


def _normalize_host_setting(raw_val):
    """Extracts a lowercase plain hostname from a setting such as white_label_storefront_domain."""
    s = str(raw_val or '').strip().lower()
    if not s:
        return ''
    if '://' in s:
        try:
            s = (urllib.parse.urlparse(s).hostname or '').strip().lower()
        except Exception:
            s = ''
    else:
        s = s.split('/')[0].split(':')[0].strip()
    return s.rstrip('.')


def _resolve_apex_dns_ips(host):
    """Resolves A/AAAA records for `host`. Returns (sorted_ips, error_str_or_none)."""
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, OSError) as e:
        return [], str(e)
    ips = []
    seen = set()
    for info in infos or []:
        try:
            ip_str = str(info[4][0]).strip()
        except Exception:
            continue
        if ip_str and ip_str not in seen:
            seen.add(ip_str)
            ips.append(ip_str)
    if not ips:
        return [], 'No A/AAAA record returned by DNS'
    return ips, None


def _classify_probe_exception(exc):
    """Classifies network/TLS exceptions from a single scheme probe."""
    raw = f"{type(exc).__name__}: {str(exc)}"
    low = raw.lower()
    is_ssl = isinstance(exc, requests.exceptions.SSLError) or any(
        tok in low for tok in (
            'sslerror', 'tlsv1_alert', 'tlsv1 alert', 'sslv3_alert',
            'err_ssl_protocol_error', 'wrong_version_number', 'handshake',
            'certificate verify failed', 'certificate_verify_failed',
        )
    )
    is_edge_disconnect = any(
        tok in low for tok in (
            'remotedisconnected', 'remote end closed connection',
            'err_empty_response', 'connection aborted', 'connectionreseterror',
        )
    )
    is_timeout = isinstance(exc, requests.exceptions.Timeout) or 'timed out' in low or 'timeout' in low
    return {
        'raw_error': raw,
        'is_ssl_error': is_ssl,
        'is_edge_disconnect': is_edge_disconnect,
        'is_timeout': is_timeout,
    }


def _all_ips_global(ips):
    if not ips:
        return False
    for ip_str in ips:
        try:
            if not ssrf._is_global(ipaddress.ip_address(ip_str)):
                return False
        except ValueError:
            return False
    return True


def _probe_single_scheme(scheme, clean):
    """Probes `scheme://clean/` up to 6 redirects with per-hop SSRF validation."""
    current = f"{scheme}://{clean}/"
    chain = []
    resp = None
    blocked_reason = ''
    error = None
    raw_error = ''
    is_ssl_error = False
    is_edge_disconnect = False
    is_timeout = False
    body_snippet = ''
    x_served_by = ''
    final_url = ''
    final_status = 0

    try:
        for _hop in range(6):
            try:
                _validate_probe_url(current)
            except ValueError:
                retried_ok = False
                blocked_reason = 'ssrf_blocked'
                error = 'Blocked redirect to non-public target'
                try:
                    p_cur = urllib.parse.urlparse(current)
                    host = (p_cur.hostname or '').strip().lower().rstrip('.')
                    if p_cur.scheme in ('http', 'https') and host:
                        try:
                            ipaddress.ip_address(host)
                        except ValueError:
                            ips, _ = _resolve_apex_dns_ips(host)
                            if not ips:
                                blocked_reason = 'dns_missing'
                                error = f'DNS does not resolve yet for {host} (no A/AAAA record at apex)'
                            elif _all_ips_global(ips):
                                try:
                                    _validate_probe_url(current)
                                    retried_ok = True
                                    blocked_reason = ''
                                    error = None
                                except ValueError:
                                    pass
                except Exception:
                    pass
                if not retried_ok:
                    break

            resp = requests.get(
                current,
                timeout=(6, 12),
                allow_redirects=False,
                headers={'User-Agent': 'DomainPortfolioCRM-Probe/1.0'},
            )
            status_code = int(getattr(resp, 'status_code', 0) or 0)
            hdrs_obj = getattr(resp, 'headers', None) or {}
            if status_code in (301, 302, 303, 307, 308):
                loc = str(hdrs_obj.get('Location') or hdrs_obj.get('location') or '').strip()
                if loc:
                    chain.append({'url': loc[:160], 'status': status_code})
                    current = urllib.parse.urljoin(current, loc)
                    if hasattr(resp, 'close') and callable(resp.close):
                        resp.close()
                    resp = None
                    continue

            raw_url = getattr(resp, 'url', None)
            final_url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else current
            final_status = status_code
            try:
                x_served_by = str(hdrs_obj.get('X-Served-By') or hdrs_obj.get('x-served-by') or '').strip()
            except Exception:
                x_served_by = ''
            raw_text = getattr(resp, 'text', '')
            if isinstance(raw_text, bytes):
                raw_text = raw_text.decode('utf-8', errors='replace')
            elif not isinstance(raw_text, str):
                raw_text = ''
            body_snippet = raw_text[:8192]
            chain.append({'url': final_url[:200], 'status': final_status})
            if hasattr(resp, 'close') and callable(resp.close):
                resp.close()
            resp = None
            break
        else:
            if resp is not None and hasattr(resp, 'close') and callable(resp.close):
                resp.close()
            resp = None
            error = 'Redirect chain limit reached (max 6 hops)'
            raw_error = error
    except Exception as exc:
        if resp is not None and hasattr(resp, 'close') and callable(resp.close):
            try:
                resp.close()
            except Exception:
                pass
        meta = _classify_probe_exception(exc)
        error = f"{scheme} : {str(exc)[:160]}"
        raw_error = meta['raw_error']
        is_ssl_error = meta['is_ssl_error']
        is_edge_disconnect = meta['is_edge_disconnect']
        is_timeout = meta['is_timeout']

    return {
        'scheme': scheme,
        'responded': bool(final_status > 0 and final_url and not blocked_reason),
        'blocked_reason': blocked_reason,
        'chain': chain,
        'final_url': final_url[:200],
        'final_status': final_status,
        'error': error,
        'raw_error': raw_error,
        'is_ssl_error': is_ssl_error,
        'is_edge_disconnect': is_edge_disconnect,
        'is_timeout': is_timeout,
        'body_snippet': body_snippet,
        'x_served_by': x_served_by,
    }


def _evaluate_scheme_probe(probe, clean, lander, mp_host, storefront_host):
    """Evaluates target compliance and CapRover failure signatures for a single scheme probe."""
    if not probe.get('responded'):
        return {
            'final_host': '',
            'final_path': '',
            'match': None,
            'caprover_unattached': False,
            'caprover_redirect_misconfig': False,
            'scheme_ok': False,
        }

    try:
        parsed = urllib.parse.urlparse(probe['final_url'])
        final_host = (parsed.hostname or '').lower().rstrip('.')
        final_path = (parsed.path or '').lower()
    except Exception:
        final_host, final_path = '', ''

    caprover_unattached = False
    caprover_redirect_misconfig = False
    if lander == 'sovereign':
        if 'nothing here yet :/' in (probe.get('body_snippet') or '').lower():
            caprover_unattached = True
        if storefront_host and storefront_host != clean:
            sf_hosts = {storefront_host, 'www.' + storefront_host}
            if final_host in sf_hosts:
                caprover_redirect_misconfig = True
            else:
                for hop in probe.get('chain') or []:
                    try:
                        hop_host = (urllib.parse.urlparse(hop.get('url') or '').hostname or '').lower().rstrip('.')
                    except Exception:
                        hop_host = ''
                    if hop_host in sf_hosts:
                        caprover_redirect_misconfig = True
                        break

    segs = [s for s in final_path.split('/') if s]
    match = None
    if lander != 'none':
        on_mp = bool(mp_host and (final_host == mp_host or final_host.endswith('.' + mp_host)))
        on_domain = (final_host == clean or final_host == 'www.' + clean)
        on_godaddy = (final_host.endswith('godaddy.com') and any(s == clean or s.startswith(clean) for s in segs))
        match = bool(on_mp or on_domain or on_godaddy)
        if caprover_unattached or caprover_redirect_misconfig:
            match = False

    status_code = int(probe.get('final_status') or 0)
    scheme_ok = bool(
        probe.get('responded')
        and not caprover_unattached
        and not caprover_redirect_misconfig
        and status_code != 404
        and status_code < 500
        and (lander == 'none' or match is True)
    )
    return {
        'final_host': final_host,
        'final_path': final_path,
        'match': match,
        'caprover_unattached': caprover_unattached,
        'caprover_redirect_misconfig': caprover_redirect_misconfig,
        'scheme_ok': scheme_ok,
    }


def _probe_technical_detail(clean, dns_ips, https_probe, http_probe):
    """Formats a concise single-string technical summary across DNS, HTTPS, and HTTP."""
    dns_part = f"DNS apex={','.join(dns_ips)}" if dns_ips else "DNS apex=none"
    if https_probe and https_probe.get('responded'):
        https_part = f"HTTPS={https_probe['final_status']} -> {https_probe['final_url']}"
    elif https_probe:
        https_part = f"HTTPS=ERR({https_probe.get('raw_error') or https_probe.get('error') or 'failed'})"
    else:
        https_part = "HTTPS=skipped"
    if http_probe and http_probe.get('responded'):
        http_part = f"HTTP={http_probe['final_status']} -> {http_probe['final_url']}"
    elif http_probe:
        http_part = f"HTTP=ERR({http_probe.get('raw_error') or http_probe.get('error') or 'failed'})"
    else:
        http_part = "HTTP=skipped"
    return f"domain={clean} | {dns_part} | {https_part} | {http_part}"


def _probes_payload(https_probe, http_probe):
    """Builds compact JSON telemetry for the HTTPS and HTTP probes."""
    out = {}
    for key, p in (('https', https_probe), ('http', http_probe)):
        if p is None:
            out[key] = {'responded': False, 'status': 0, 'final_url': '', 'chain': [], 'error': ''}
        else:
            out[key] = {
                'responded': bool(p.get('responded')),
                'status': int(p.get('final_status') or 0),
                'final_url': p.get('final_url') or '',
                'chain': p.get('chain') or [],
                'error': p.get('error') or '',
                'x_served_by': p.get('x_served_by') or '',
            }
    return out


@bp.route('/api/domain/<domain_name>/test_sales_lander', methods=['POST'])
def api_domain_test_sales_lander(domain_name):
    """Honest dual-protocol live redirect test (HTTPS + HTTP probed separately).
    Never emits COMPLIANT / verdict='ok' unless HTTPS itself succeeds with valid
    TLS and reaches the expected target."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400

    data = request.get_json(silent=True) or {}
    lander = (data.get('lander') or '').strip().lower()
    if lander not in SALES_LANDER_KEYS:
        lander = 'none'

    conn = get_db()
    try:
        row = conn.execute(
            "SELECT domain_name, sales_lander, registrar FROM domains WHERE domain_name = ?",
            (clean,)
        ).fetchone()
        sh_row = conn.execute(
            "SELECT status FROM sellerhub_sync WHERE lower(domain_name) = ?",
            (clean,)
        ).fetchone()
        sf_row = conn.execute(
            "SELECT value FROM app_settings WHERE key = ?",
            ('white_label_storefront_domain',)
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({'success': False, 'error': 'Domain not found in portfolio.db'}), 404

    saved_lander = (row['sales_lander'] or 'none').strip().lower() or 'none'
    registrar_raw = (row['registrar'] or '').strip()
    reg_low = registrar_raw.lower()
    sh_status = (sh_row['status'] or '').strip().lower() if sh_row else ''
    storefront_host = _normalize_host_setting(sf_row['value'] if sf_row else '')

    try:
        expected_url = _build_lander_redirect_url(lander, clean) if lander != 'none' else ''
    except Exception:
        expected_url = ''

    mp_host = {
        'atom': 'atom.com',
        'afternic': 'afternic.com',
        'sedo': 'sedo.com',
        'spaceship': 'spaceship.com',
        'sellerhub': 'spaceship.com',
        'dynadot': 'dynadot.com',
        'unstoppable': 'unstoppabledomains.com',
    }.get(lander, '')

    # Pre-flight 1: apex DNS resolution (A / AAAA)
    dns_ips, dns_err = _resolve_apex_dns_ips(clean)
    if not dns_ips:
        err_msg = f'DNS does not resolve yet for {clean} (no A/AAAA record at apex)'
        diag = {
            'code': 'dns_missing',
            'severity': 'error',
            'headline': f'DNS Missing: No A/AAAA Record at Apex for {clean}',
            'cause': (
                f'Apex DNS lookup for {clean} returned no A or AAAA records ({dns_err or "unresolved"}), '
                'so browsers cannot connect over HTTPS or HTTP.'
            ),
            'recommended_actions': [
                'Verify the authoritative nameservers and apex A/AAAA records in Actions -> Tab 1 (DNS Zone).',
                'Re-apply the Sales Page in Actions -> Tab 3 or wait for DNS propagation (usually 1 to 15 minutes).',
            ],
            'technical_detail': _probe_technical_detail(clean, [], None, None),
        }
        return jsonify({
            'success': True,
            'ok': False,
            'domain': clean,
            'registrar': registrar_raw,
            'lander': lander,
            'saved_lander': saved_lander,
            'expected_url': expected_url,
            'chain': [],
            'final_url': '',
            'final_status': 0,
            'final_host': '',
            'match': None,
            'verdict': 'error',
            'message': diag['headline'],
            'error': err_msg,
            'warning': None,
            'https_ok': False,
            'http_ok': False,
            'dns_ips': [],
            'probes': _probes_payload(None, None),
            'diagnosis': diag,
        })

    # Pre-flight 2: SSRF gate on the resolved apex host
    preflight_ssrf_failed = False
    try:
        _validate_probe_url(f'https://{clean}/')
    except ValueError:
        if _all_ips_global(dns_ips):
            try:
                _validate_probe_url(f'https://{clean}/')
            except ValueError:
                preflight_ssrf_failed = True
        else:
            preflight_ssrf_failed = True
    if preflight_ssrf_failed:
        err_msg = 'Blocked redirect to non-public target'
        diag = {
            'code': 'ssrf_blocked',
            'severity': 'error',
            'headline': 'Blocked Non-Public Target (SSRF Protection)',
            'cause': (
                f'DNS resolution for {clean} ({", ".join(dns_ips)}) points to a loopback, private, '
                'link-local, or reserved IP range blocked by SSRF protection.'
            ),
            'recommended_actions': [
                f'Update the apex A/AAAA records for {clean} to point to a public routable IPv4/IPv6 address.',
                'Re-run Test the Redirect once DNS propagates.',
            ],
            'technical_detail': _probe_technical_detail(clean, dns_ips, None, None),
        }
        return jsonify({
            'success': True,
            'ok': False,
            'domain': clean,
            'registrar': registrar_raw,
            'lander': lander,
            'saved_lander': saved_lander,
            'expected_url': expected_url,
            'chain': [],
            'final_url': '',
            'final_status': 0,
            'final_host': '',
            'match': None,
            'verdict': 'error',
            'message': diag['headline'],
            'error': err_msg,
            'warning': None,
            'https_ok': False,
            'http_ok': False,
            'dns_ips': dns_ips,
            'probes': _probes_payload(None, None),
            'diagnosis': diag,
        })

    # Dual-protocol independent probe: HTTPS and HTTP are both tested separately.
    https_probe = _probe_single_scheme('https', clean)
    http_probe = _probe_single_scheme('http', clean)

    https_eval = _evaluate_scheme_probe(https_probe, clean, lander, mp_host, storefront_host)
    http_eval = _evaluate_scheme_probe(http_probe, clean, lander, mp_host, storefront_host)

    all_err_text = ' | '.join(
        p.get('raw_error') or p.get('error') or ''
        for p in (https_probe, http_probe) if p
    ).lower()
    _sh_tls_tokens = (
        'remotedisconnected',
        'remote end closed connection',
        'tlsv1_alert_internal_error',
        'tlsv1 alert internal error',
        'sslv3_alert_handshake_failure',
        'err_empty_response',
    )
    spaceship_ssl_warning = None
    effective_spaceship = (lander in ('spaceship', 'sellerhub')) or (
        lander == 'none' and saved_lander in ('spaceship', 'sellerhub')
    )
    if effective_spaceship and any(tok in all_err_text for tok in _sh_tls_tokens):
        mirror_note = (
            f"Current SellerHub mirror status: '{sh_status}'."
            if sh_status else
            "No active SellerHub listing found in local mirror."
        )
        spaceship_ssl_warning = (
            "Spaceship edge rejected the TLS/HTTP handshake: Spaceship requires a verified SellerHub "
            "listing ('onsale') AND the \"For Sale Page\" toggle ON in the Spaceship SellerHub UI "
            "before issuing the SSL certificate and serving the lander "
            "(status 'onSale' alone is not enough, and this toggle is not exposed by Spaceship public "
            "REST v1 API - only controllable via the SellerHub UI or Spaceship MCP marketplace_listing_update "
            "with OAuth; otherwise browsers receive ERR_EMPTY_RESPONSE / TLS alert). "
            + mirror_note
            + " Or switch to Sovereign Lander (VPS, White-Label) (0% commission) as a 100% automatic HTTPS alternative."
        )

    non_sp_warning = None
    if lander in ('spaceship', 'sellerhub') and 'spaceship' not in reg_low:
        non_sp_warning = (
            "Note: Spaceship no longer has a permanent public page for this domain "
            "(marketplace pages disabled by Spaceship). The SellerHub listing stays active, "
            "but a direct payment link (valid 7 days) is generated in the Actions modal, "
            "tab 4 'Direct Checkout Link'."
        )

    def _merge_warnings(*parts):
        items = [w for w in parts if w]
        return " ".join(items) if items else None

    tech_detail = _probe_technical_detail(clean, dns_ips, https_probe, http_probe)
    probes_map = _probes_payload(https_probe, http_probe)

    def _resp_payload(
        *,
        ok,
        verdict,
        chain,
        final_url,
        final_status,
        final_host,
        match,
        https_ok,
        http_ok,
        error=None,
        warning=None,
        diagnosis,
    ):
        return jsonify({
            'success': True,
            'ok': bool(ok),
            'domain': clean,
            'registrar': registrar_raw,
            'lander': lander,
            'saved_lander': saved_lander,
            'expected_url': expected_url,
            'chain': chain,
            'final_url': final_url[:200],
            'final_status': final_status,
            'final_host': final_host,
            'match': match,
            'verdict': verdict,
            'message': diagnosis['headline'],
            'error': error,
            'warning': warning,
            'https_ok': bool(https_ok),
            'http_ok': bool(http_ok),
            'dns_ips': dns_ips,
            'probes': probes_map,
            'diagnosis': diagnosis,
        })

    # Priority 1: Non-public redirect hop blocked by SSRF policy
    if (
        (https_probe['blocked_reason'] == 'ssrf_blocked' or http_probe['blocked_reason'] == 'ssrf_blocked')
        and not https_eval['scheme_ok']
    ):
        diag = {
            'code': 'ssrf_blocked',
            'severity': 'error',
            'headline': 'Blocked Redirect to Non-Public Target (SSRF Protection)',
            'cause': (
                f'The redirect chain for {clean} resolved to a non-public, loopback, private, '
                'or metadata IP target blocked by SSRF protection.'
            ),
            'recommended_actions': [
                'Inspect the forwarding target configured at the registrar or in the DNS zone.',
                'Ensure every redirect hop resolves to a public hostname and IP address.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict='error', chain=[], final_url='', final_status=0,
            final_host='', match=None, https_ok=False, http_ok=http_eval['scheme_ok'],
            error='Blocked redirect to non-public target',
            warning=spaceship_ssl_warning, diagnosis=diag,
        )

    # Priority 2: Unresolved hostname along redirect hop
    if (
        (https_probe['blocked_reason'] == 'dns_missing' or http_probe['blocked_reason'] == 'dns_missing')
        and not https_eval['scheme_ok']
        and not http_eval['scheme_ok']
    ):
        hop_err = https_probe.get('error') or http_probe.get('error') or (
            f'DNS does not resolve yet for {clean} (no A/AAAA record at apex)'
        )
        diag = {
            'code': 'dns_missing',
            'severity': 'error',
            'headline': 'DNS Resolution Failed Along Redirect Chain',
            'cause': hop_err,
            'recommended_actions': [
                'Verify the apex A/AAAA records and redirect destination hostnames in Actions -> Tab 1.',
                'Wait for DNS propagation and re-run Test the Redirect.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict='error', chain=[], final_url='', final_status=0,
            final_host='', match=None, https_ok=False, http_ok=False,
            error=hop_err, warning=spaceship_ssl_warning, diagnosis=diag,
        )

    # Priority 3: CapRover default fallback page ("Nothing here yet :/") on Sovereign Lander
    cap_unattached_src = None
    if https_eval['caprover_unattached']:
        cap_unattached_src = (https_probe, https_eval)
    elif http_eval['caprover_unattached']:
        cap_unattached_src = (http_probe, http_eval)
    if cap_unattached_src:
        c_probe, c_eval = cap_unattached_src
        diag = {
            'code': 'caprover_unattached',
            'severity': 'error',
            'headline': 'CapRover Unattached: Default "Nothing here yet :/" Page Served',
            'cause': (
                f'DNS for {clean} reaches the Sovereign server, but CapRover App 2 (domain-lander-engine) '
                'does not have this domain attached yet and returned the default CapRover placeholder page.'
            ),
            'recommended_actions': [
                f'Attach {clean} and www.{clean} on CapRover App 2 (or run Configure CapRover v2 / re-apply Sovereign Lander in Actions Tab 3).',
                'Enable Let\'s Encrypt SSL for the custom domain on App 2, then re-run Test the Redirect.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict='caprover_unattached',
            chain=c_probe['chain'], final_url=c_probe['final_url'],
            final_status=c_probe['final_status'], final_host=c_eval['final_host'],
            match=False, https_ok=False, http_ok=False,
            error='CapRover returned "Nothing here yet :/"', diagnosis=diag,
        )

    # Priority 4: CapRover misconfigured "Redirect all domains to" -> storefront domain
    cap_redir_src = None
    if https_eval['caprover_redirect_misconfig']:
        cap_redir_src = (https_probe, https_eval)
    elif http_eval['caprover_redirect_misconfig']:
        cap_redir_src = (http_probe, http_eval)
    if cap_redir_src:
        c_probe, c_eval = cap_redir_src
        diag = {
            'code': 'caprover_redirect_misconfig',
            'severity': 'error',
            'headline': f'CapRover Misconfiguration: Redirects to Storefront ({storefront_host})',
            'cause': (
                f'{clean} is set to Sovereign Lander, but CapRover redirected traffic to the White-Label '
                f'storefront ({storefront_host}) instead of serving the per-domain sales page.'
            ),
            'recommended_actions': [
                'Open CapRover App 2 (domain-lander-engine) -> HTTP Settings and disable "Redirect all domains to".',
                f'Verify {clean} stays attached as a custom domain with SSL enabled, then re-run Test the Redirect.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict='caprover_redirect_misconfig',
            chain=c_probe['chain'], final_url=c_probe['final_url'],
            final_status=c_probe['final_status'], final_host=c_eval['final_host'],
            match=False, https_ok=False, http_ok=False,
            error=f'CapRover redirected Sovereign domain to storefront {storefront_host}',
            diagnosis=diag,
        )

    # Priority 5: HTTPS responded cleanly with valid TLS
    if https_probe['responded']:
        f_url = https_probe['final_url']
        f_status = https_probe['final_status']
        f_host = https_eval['final_host']
        match = https_eval['match']
        if lander == 'none':
            diag = {
                'code': 'no_lander',
                'severity': 'warning',
                'headline': f'No Sales Page Configured (none): HTTPS {f_status}',
                'cause': f'HTTPS reached {f_host or clean} (HTTP {f_status}), and no Sales Page target is configured in portfolio.db.',
                'recommended_actions': [
                    'Select and apply a Sales Page in Actions -> Tab 3 if you want visitors to see a for-sale lander.',
                ],
                'technical_detail': tech_detail,
            }
            return _resp_payload(
                ok=False, verdict='no_lander', chain=https_probe['chain'],
                final_url=f_url, final_status=f_status, final_host=f_host,
                match=None, https_ok=True, http_ok=http_eval['scheme_ok'],
                warning=spaceship_ssl_warning, diagnosis=diag,
            )

        if match and f_status == 404:
            diag = {
                'code': 'dead_page',
                'severity': 'error',
                'headline': f'DEAD PAGE (HTTP 404): {f_host or clean}',
                'cause': f'HTTPS reached the expected host ({f_host or clean}), but the destination returned HTTP 404 Not Found.',
                'recommended_actions': [
                    f'Verify the listing is active on {lander}, or switch to Sovereign Lander (VPS, White-Label) in Actions -> Tab 3.',
                    'If using Spaceship from another registrar, generate a Direct Checkout Link in Actions -> Tab 4.',
                ],
                'technical_detail': tech_detail,
            }
            return _resp_payload(
                ok=False, verdict='dead_page', chain=https_probe['chain'],
                final_url=f_url, final_status=f_status, final_host=f_host,
                match=match, https_ok=False, http_ok=http_eval['scheme_ok'],
                error=f'Destination returned HTTP 404 on {f_host or clean}',
                warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning), diagnosis=diag,
            )

        if match and f_status >= 500:
            diag = {
                'code': 'upstream_http_error',
                'severity': 'error',
                'headline': f'Upstream Error (HTTP {f_status}) on {f_host or clean}',
                'cause': f'HTTPS TLS handshake succeeded, but {f_host or clean} returned server error HTTP {f_status}.',
                'recommended_actions': [
                    'Wait briefly and re-run Test the Redirect.',
                    'Check Sovereign container health or marketplace status if the 5xx error persists.',
                ],
                'technical_detail': tech_detail,
            }
            return _resp_payload(
                ok=False, verdict='error', chain=https_probe['chain'],
                final_url=f_url, final_status=f_status, final_host=f_host,
                match=match, https_ok=False, http_ok=http_eval['scheme_ok'],
                error=f'Upstream HTTP {f_status} on {f_host or clean}',
                warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning), diagnosis=diag,
            )

        if match:
            anti_bot_note = ' (403 anti-bot challenge accepted on valid marketplace destination)' if f_status == 403 else ''
            diag = {
                'code': 'ok',
                'severity': 'ok',
                'headline': f'COMPLIANT: HTTPS serves the {lander} sales page ({f_host or clean})',
                'cause': f'HTTPS completed with valid TLS (HTTP {f_status}) and reached the expected {lander} target{anti_bot_note}.',
                'recommended_actions': [
                    'No action required: live HTTPS sales lander routing is healthy.',
                ],
                'technical_detail': tech_detail,
            }
            return _resp_payload(
                ok=True, verdict='ok', chain=https_probe['chain'],
                final_url=f_url, final_status=f_status, final_host=f_host,
                match=True, https_ok=True, http_ok=http_eval['scheme_ok'],
                warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning), diagnosis=diag,
            )

        diag = {
            'code': 'mismatch',
            'severity': 'error',
            'headline': f'MISMATCH: HTTPS Lands on {f_host or f_url} Instead of {lander}',
            'cause': (
                f'HTTPS responded (HTTP {f_status}) at {f_url}, which does not match expected '
                f'sales page target {expected_url or lander}.'
            ),
            'recommended_actions': [
                'Inspect apex A/CNAME/URL forwarding records in Actions -> Tab 1.',
                'Re-apply the desired Sales Page in Actions -> Tab 3.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict='mismatch', chain=https_probe['chain'],
            final_url=f_url, final_status=f_status, final_host=f_host,
            match=False, https_ok=False, http_ok=False,
            error=f'Expected {expected_url or lander}, got {f_url}',
            warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning), diagnosis=diag,
        )

    # Priority 6: HTTPS failed while HTTP succeeded -> NEVER return COMPLIANT / ok!
    if http_eval['scheme_ok']:
        f_url = http_probe['final_url']
        f_status = http_probe['final_status']
        f_host = http_eval['final_host']
        https_err = https_probe.get('error') or https_probe.get('raw_error') or 'HTTPS TLS handshake failed'
        is_http_only_reg = any(r in reg_low for r in ('namecheap', 'godaddy', 'dynadot'))

        if is_http_only_reg and lander != 'sovereign' and ('spaceship' not in reg_low):
            verdict = 'http_only'
            diag = {
                'code': 'http_only',
                'severity': 'warning',
                'headline': f'HTTP-Only Forwarding: {registrar_raw or "Registrar"} Redirects on HTTP, Fails on HTTPS',
                'cause': (
                    f'http://{clean}/ responded (HTTP {f_status} -> {f_host or f_url}), but https://{clean}/ failed ({https_err}). '
                    f'Registrar URL forwarding at {registrar_raw or "this registrar"} does not provide an HTTPS SSL certificate for the apex domain.'
                ),
                'recommended_actions': [
                    'Switch to Sovereign Lander (VPS, White-Label) in Actions -> Tab 3 for full Let\'s Encrypt HTTPS, 0% commission, and active PurelyMail Catch-All.',
                    'Or use explicit NS Takeover (Actions -> Tab 3) if you want marketplace-hosted HTTPS (this pauses Catch-All).',
                ],
                'technical_detail': tech_detail,
            }
        else:
            verdict = 'ssl_pending'
            if ('spaceship' in reg_low) or (lander in ('spaceship', 'sellerhub')):
                mirror_txt = (
                    f" Current SellerHub mirror status: '{sh_status}'."
                    if sh_status else ""
                )
                diag = {
                    'code': 'ssl_pending',
                    'severity': 'warning',
                    'headline': 'SSL Pending: HTTP Live, HTTPS Not Ready Yet (Spaceship SellerHub)',
                    'cause': (
                        f'http://{clean}/ responded (HTTP {f_status} -> {f_host or f_url}), while https://{clean}/ failed '
                        f'with TLS/SSL error (ERR_SSL_PROTOCOL_ERROR: {https_err}). The Spaceship SellerHub SSL certificate '
                        'is still being issued, or SellerHub status "onSale" alone is not enough because the "For Sale Page" '
                        'toggle must be ON in the Spaceship SellerHub UI (not exposed by Spaceship public REST v1 API; only '
                        'controllable via the SellerHub UI or Spaceship MCP marketplace_listing_update with OAuth). '
                        'If this domain previously used Sovereign Lander, browser HSTS caches force HTTPS and surface '
                        'ERR_SSL_PROTOCOL_ERROR until Spaceship SSL is active.'
                        + mirror_txt
                    ),
                    'recommended_actions': [
                        'Wait 10 to 30 minutes for Spaceship SellerHub SSL provisioning, then re-run Test the Redirect.',
                        'Verify that SellerHub status is "onSale" AND that the "For Sale Page" toggle is ON in the Spaceship SellerHub UI (not exposed by Spaceship public REST v1 API; only controllable via the SellerHub UI or Spaceship MCP marketplace_listing_update with OAuth).',
                        'Or switch to Sovereign Lander (VPS, White-Label) (0% commission) in Actions -> Tab 3 as a 100% automatic HTTPS alternative with CapRover Let\'s Encrypt SSL.',
                    ],
                    'technical_detail': tech_detail,
                }
            elif lander == 'sovereign':
                diag = {
                    'code': 'ssl_pending',
                    'severity': 'warning',
                    'headline': 'SSL Pending: Sovereign HTTP Live, CapRover HTTPS Certificate Pending',
                    'cause': (
                        f'http://{clean}/ reached the Sovereign lander (HTTP {f_status}), but https://{clean}/ failed ({https_err}). '
                        'CapRover Let\'s Encrypt SSL issuance has not completed yet for this domain.'
                    ),
                    'recommended_actions': [
                        'Wait 1 to 5 minutes and re-run Test the Redirect.',
                        'Re-apply Sovereign Lander in Actions -> Tab 3 (or click Force SSL on CapRover App 2) if HTTPS stays unavailable.',
                    ],
                    'technical_detail': tech_detail,
                }
            else:
                diag = {
                    'code': 'ssl_pending',
                    'severity': 'warning',
                    'headline': f'SSL Pending: HTTP Responds ({f_status}), HTTPS Failed',
                    'cause': (
                        f'http://{clean}/ succeeded (HTTP {f_status} -> {f_host or f_url}), whereas https://{clean}/ failed ({https_err}). '
                        'Visitors typing https:// or hitting HSTS will receive a browser SSL error.'
                    ),
                    'recommended_actions': [
                        'Wait for SSL provisioning if the domain was just switched and re-run Test the Redirect.',
                        'Or apply Sovereign Lander (VPS, White-Label) in Actions -> Tab 3 for managed Let\'s Encrypt HTTPS.',
                    ],
                    'technical_detail': tech_detail,
                }

        return _resp_payload(
            ok=False, verdict=verdict, chain=http_probe['chain'],
            final_url=f_url, final_status=f_status, final_host=f_host,
            match=False, https_ok=False, http_ok=True,
            error=https_err, warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning),
            diagnosis=diag,
        )

    # Priority 7: HTTPS failed AND HTTP responded with 404 / mismatch / 5xx / no_lander
    if http_probe['responded']:
        f_url = http_probe['final_url']
        f_status = http_probe['final_status']
        f_host = http_eval['final_host']
        https_err = https_probe.get('error') or https_probe.get('raw_error') or 'HTTPS failed'
        if lander == 'none':
            verdict = 'no_lander'
            code = 'no_lander'
            headline = f'No Sales Page (none): HTTP {f_status}, HTTPS Failed'
            cause = f'No Sales Page configured; http://{clean}/ returned HTTP {f_status} while https://{clean}/ failed ({https_err}).'
        elif http_eval['match'] and f_status == 404:
            verdict = 'dead_page'
            code = 'dead_page'
            headline = f'DEAD PAGE (HTTP 404) & HTTPS Failed: {f_host or clean}'
            cause = f'https://{clean}/ failed ({https_err}), and http://{clean}/ landed on HTTP 404 Not Found at {f_url}.'
        else:
            verdict = 'mismatch'
            code = 'mismatch'
            headline = f'MISMATCH on HTTP ({f_host or f_url}) & HTTPS Failed'
            cause = f'https://{clean}/ failed ({https_err}), and http://{clean}/ landed on {f_url} instead of {expected_url or lander}.'
        diag = {
            'code': code,
            'severity': 'error',
            'headline': headline,
            'cause': cause,
            'recommended_actions': [
                'Review the active DNS records in Actions -> Tab 1 and re-apply a Sales Page in Actions -> Tab 3.',
            ],
            'technical_detail': tech_detail,
        }
        return _resp_payload(
            ok=False, verdict=verdict, chain=http_probe['chain'],
            final_url=f_url, final_status=f_status, final_host=f_host,
            match=False, https_ok=False, http_ok=False,
            error=https_err, warning=_merge_warnings(spaceship_ssl_warning, non_sp_warning),
            diagnosis=diag,
        )

    # Priority 8: Both HTTPS and HTTP failed with zero HTTP responses
    comb_err = https_probe.get('error') or http_probe.get('error') or 'Connection failed on both HTTPS and HTTP'
    if (
        https_probe['is_edge_disconnect']
        or http_probe['is_edge_disconnect']
        or https_probe['is_ssl_error']
        or spaceship_ssl_warning
    ):
        diag_code = 'edge_rejected'
        diag_headline = 'Edge Rejected TLS/HTTP Handshake on Both HTTPS and HTTP'
        diag_cause = (
            spaceship_ssl_warning
            or f'The destination edge server closed the connection or rejected TLS on both https://{clean}/ and http://{clean}/ ({comb_err}).'
        )
        diag_actions = [
            'If using Spaceship SellerHub, status "onSale" alone is not enough: verify that the "For Sale Page" toggle is ON in the Spaceship SellerHub UI (not exposed by Spaceship public REST v1 API; only controllable via the SellerHub UI or Spaceship MCP marketplace_listing_update with OAuth) before enabling Spaceship URL forwarding.',
            'Or switch to Sovereign Lander (VPS, White-Label) (0% commission) in Actions -> Tab 3 as a 100% automatic HTTPS alternative served directly from your VPS.',
        ]
    elif https_probe['is_timeout'] or http_probe['is_timeout']:
        diag_code = 'probe_timeout'
        diag_headline = f'Connection Timed Out on Both HTTPS and HTTP for {clean}'
        diag_cause = f'Neither https://{clean}/ nor http://{clean}/ answered within the probe timeout ({comb_err}).'
        diag_actions = [
            'Confirm the target IP in Actions -> Tab 1 (DNS Zone) is reachable.',
            'Wait briefly and re-run Test the Redirect.',
        ]
    else:
        diag_code = 'probe_error'
        diag_headline = f'HTTPS and HTTP Probes Failed for {clean}'
        diag_cause = f'Both https://{clean}/ and http://{clean}/ failed to establish a working connection ({comb_err}).'
        diag_actions = [
            'Check the apex A/CNAME records in Actions -> Tab 1 and re-apply the Sales Page in Tab 3.',
        ]

    diag = {
        'code': diag_code,
        'severity': 'error',
        'headline': diag_headline,
        'cause': diag_cause,
        'recommended_actions': diag_actions,
        'technical_detail': tech_detail,
    }
    return _resp_payload(
        ok=False, verdict='error', chain=[], final_url='', final_status=0,
        final_host='', match=None, https_ok=False, http_ok=False,
        error=comb_err, warning=spaceship_ssl_warning, diagnosis=diag,
    )

