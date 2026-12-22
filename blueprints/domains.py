# -*- coding: utf-8 -*-
"""Blueprint domains: collection CRUD, ns-lock, full update, price history, active DNS, verify truth, lander, check existing, deal links, auth code, security, advanced marketplace - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from cloudflare import CloudflareClient
from datetime import datetime, timezone
from registrars import RegistrarManager
from app import AFTERNIC, ATOM, CLOUDFLARE, DNRATER, HUB_DYNADOT, SALES_LANDER_COMMISSION_NOTES, SALES_LANDER_KEYS, SEDO, SELLERHUB, _MARKETPLACE_KEYS, _alerts_last_seen, _apply_sales_lander_for_domain, _atom_premium_lock_error, _build_sedo_offer_url, _calibrate_prices, _cascade_delist_everywhere, _cf_lock_error, _cf_ns_change_blocked, _detect_ns_lander_provider, _enqueue_pending_delist, _finalize_or_retry_delist, _cloudflare_locked, _get_financial_defaults, _get_txt_overview, _https_lander_badge, _is_atom_nameserver_set, _is_atom_premium_active, _JobRejectedError, _job_rejected_response, _job_start, _load_enriched_portfolio_from_db, _norm_ns_set, _ns_locked_error, _record_price_history, _resolve_sales_lander_display, _resolve_txt_push_route, _restore_to_base_ns, _run_lander_set_single, _run_omni_alignment, _run_truth_verification, _validate_price_invariant, _omni_alignment_fingerprint, app, audit_dns, get_db, normalize_domain_name, row_to_dict
from blueprints.portfolio import api_add_domain

bp = Blueprint('domains', __name__)

@bp.route('/api/domains', methods=['GET', 'POST'])
def api_domains_collection():
    if request.method == 'POST':
        return api_add_domain()
    conn = get_db()
    try:
        domains, sync_counts, alerts = _load_enriched_portfolio_from_db(conn, _alerts_last_seen(conn))
        return jsonify({
            'success': True,
            'domains': domains,
            'total': len(domains),
            'sync_counts': sync_counts,
            'alerts': alerts
        })
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/ns-lock', methods=['POST'])
def api_domain_toggle_ns_lock(domain_name):
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    data = request.json or {}
    ns_locked = 1 if data.get('ns_locked') in (1, True, '1', 'true') else 0
    records_unlocked = 1 if data.get('records_unlocked') in (1, True, '1', 'true') else 0
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id, registrar, current_nameservers FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        # Cloudflare zones default to ns_locked=1 on initial discovery, and
        # the operator may explicitly lock (1) or unlock (0) nameservers.
        # records_unlocked independently gates manual A/CNAME/MX/AAAA/TXT.
        _, is_cf = _cloudflare_locked(cursor, row['id'])
        cursor.execute("UPDATE domains SET ns_locked = ?, records_unlocked = ? WHERE id = ?", (ns_locked, records_unlocked, row['id']))
        audit_dns(conn, row['id'], 'ns_lock_updated', row['registrar'] or 'System',
                  {'ns_locked': ns_locked, 'records_unlocked': records_unlocked, 'is_cloudflare': bool(is_cf), 'ns': row['current_nameservers']}, 'success')
        conn.commit()
        return jsonify({'success': True, 'domain': clean, 'ns_locked': ns_locked, 'records_unlocked': records_unlocked, 'is_cloudflare': bool(is_cf)})
    finally:
        conn.close()


@bp.route('/api/domains/bulk-ns-lock', methods=['POST'])
def api_domains_bulk_ns_lock():
    data = request.json or {}
    names = data.get('domains') or []
    ns_locked = 1 if data.get('ns_locked') in (1, True, '1', 'true') else 0
    records_unlocked = 1 if data.get('records_unlocked') in (1, True, '1', 'true') else 0
    allow_cf_unlock = data.get('allow_cloudflare_unlock') in (1, True, '1', 'true')
    conn = get_db()
    try:
        cursor = conn.cursor()
        updated = 0
        skipped_cloudflare = 0
        for raw in names:
            clean = normalize_domain_name(raw)
            if not clean:
                continue
            row = cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (clean,)).fetchone()
            if not row:
                continue
            # Guardrail: bulk unlock of Cloudflare domains requires explicit
            # allow_cloudflare_unlock=true; otherwise CF domains are skipped.
            _, is_cf = _cloudflare_locked(cursor, row['id'])
            if is_cf and ns_locked == 0 and not allow_cf_unlock:
                skipped_cloudflare += 1
                continue
            cursor.execute("UPDATE domains SET ns_locked = ?, records_unlocked = ? WHERE domain_name = ?",
                           (ns_locked, records_unlocked, clean))
            updated += 1
        conn.commit()
        resp = {'success': True, 'updated': updated, 'ns_locked': ns_locked}
        if skipped_cloudflare:
            resp['skipped_cloudflare'] = skipped_cloudflare
        return jsonify(resp)
    finally:
        conn.close()


@bp.route('/api/domains/<int:domain_id>/restore_ns', methods=['POST'])
def api_domain_restore_ns(domain_id):
    """One-click rollback: restores the saved base Nameservers (un-parking).
    Strictly forbidden on Cloudflare domains (strict protection rule)."""
    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        _cf_name, _ns_blk, _ns_reason = _cf_ns_change_blocked(cursor, domain_id)
        if _ns_blk:
            if _ns_reason in ('cf_locked', 'cf_unverified'):
                return _cf_lock_error(_cf_name)
            return _ns_locked_error(domain['domain_name'])
        base_list = [n.strip() for n in (domain.get('base_nameservers') or '').split(',') if n.strip()]
        if _is_atom_premium_active(cursor, domain['domain_name']) and not _is_atom_nameserver_set(base_list):
            return _atom_premium_lock_error(domain['domain_name'])
        adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
        api_status = (adapter.check_api_status() if (adapter and adapter.is_configured())
                      else {'status': 'not_configured', 'message': 'Registrar API not connected'})
        cur_ns_before = [n.strip() for n in (domain.get('current_nameservers') or '').split(',') if n.strip()]
        was_ns_mp = _detect_ns_lander_provider(cur_ns_before, domain.get('registrar') or '')
        steps = []
        ok, new_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
        if ok and was_ns_mp and (domain.get('sales_lander') or '').strip().lower() == was_ns_mp:
            cursor.execute("UPDATE domains SET sales_lander = '', landing_page_url = '' WHERE id = ?", (domain_id,))
        audit_dns(conn, domain_id, 'ns_restore_requested', domain.get('registrar') or 'User',
                  {'note': note, 'ns': new_ns, 'was_ns_mp': was_ns_mp}, 'success' if ok else 'pending')
        conn.commit()
        updated_r = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        updated_dom = row_to_dict(updated_r) if updated_r else domain
        disp = _resolve_sales_lander_display(updated_dom)
        ca_status = str(updated_dom.get('catchall_status') or '').strip()
        catchall_restore_note = (
            'Registrar base nameservers restored. You can now re-enable or re-verify PurelyMail Catch-All in Tab 1.'
            if ok and ca_status == 'Disabled' else ''
        )
        return jsonify({
            'success': bool(ok),
            'note': note,
            'nameservers': new_ns,
            'steps': steps,
            'base_nameservers': updated_dom.get('base_nameservers') or '',
            'current_nameservers': updated_dom.get('current_nameservers') or '',
            'catchall_status': ca_status,
            'catchall_restore_note': catchall_restore_note,
            **disp,
        })
    finally:
        conn.close()


def _domain_full_update_core(conn, clean, data):
    """Shared save core of POST /update and POST /save-and-align (BATCH-ALN-1):
    one function = one behavior. All validation + the single commit live here.
    Returns (status_code, body, meta): meta is None on validation failure
    (nothing was written), otherwise {'row_id', 'parsed_prices', 'status_val'}.
    The caller owns the connection (and its cursor usage stays local)."""
    cursor = conn.cursor()
    row = cursor.execute(
        "SELECT id, status, min_offer, floor_price, buy_now_price, target_price, "
        "dnrater_bin_usd, dnrater_note "
        "FROM domains WHERE domain_name = ?", (clean,)
    ).fetchone()
    if not row:
        return 404, {'error': 'Domain not found'}, None

    # Cloudflare guard: never allow an active sales_lander on a CF domain
    # (page served by CF). Operator ns_locked (0 or 1) is respected.
    _, is_cf = _cloudflare_locked(cursor, row['id'])
    if is_cf:
        if 'sales_lander' in data and data['sales_lander'] is not None:
            if str(data['sales_lander']).strip().lower() not in ('', 'none'):
                return 403, {'error': 'Cloudflare domain: cannot set an active sales_lander (sales page served by Cloudflare)'}, None

    # Clean price conversion (ValueError -> 400 instead of 500)
    parsed_prices = {}
    for field in ('min_offer', 'floor_price', 'buy_now_price', 'target_price'):
        if field in data and data[field] is not None:
            try:
                parsed_prices[field] = float(data[field])
            except (TypeError, ValueError):
                return 400, {'error': f'{field} must be a number'}, None

    # BATCH-2: manual DNRater BIN estimate (0 network, saved via Save).
    # '' / None = do not overwrite; a number in (0, 10_000_000] persists
    # dnrater_bin_usd + dnrater_estimated_at (UTC) + dnrater_note =
    # 'Manual Estimate' in the SAME transaction as the rest of the update.
    dnr_manual_val = None
    if 'dnrater_bin_usd' in data and data['dnrater_bin_usd'] is not None:
        _dnr_raw = data['dnrater_bin_usd']
        if not (isinstance(_dnr_raw, str) and _dnr_raw.strip() == ''):
            try:
                _dnr_f = float(_dnr_raw)
            except (TypeError, ValueError):
                return 400, {'error': 'dnrater_bin_usd must be a number'}, None
            if not (0 < _dnr_f <= 10_000_000):
                return 400, {'error': 'dnrater_bin_usd must be between $1 and $10,000,000'}, None
            dnr_manual_val = round(_dnr_f, 2)

    # Status validation (DB enums never invented)
    status_val = None
    if 'status' in data and data['status'] is not None:
        status_val = str(data['status']).strip()
        if status_val not in ('Actif', 'Vendu', 'Expiré'):
            return 400, {'error': "Invalid status (must be one of: Actif, Vendu, Expiré)"}, None

    # Financial invariant: provided values merged with the values already in DB
    merged = {
        'min_offer': parsed_prices.get('min_offer', row['min_offer']),
        'floor_price': parsed_prices.get('floor_price', row['floor_price']),
        'buy_now_price': parsed_prices.get('buy_now_price', row['buy_now_price']),
        'target_price': parsed_prices.get('target_price', row['target_price']),
    }
    ok_inv, inv_msg = _validate_price_invariant(
        merged['min_offer'], merged['floor_price'], merged['buy_now_price'], merged['target_price'])
    if not ok_inv:
        return 400, {'error': inv_msg}, None

    upds = []
    params = []
    for field in ('min_offer', 'floor_price', 'buy_now_price', 'target_price'):
        if field in parsed_prices:
            upds.append(f"{field} = ?")
            params.append(parsed_prices[field])

    if 'display_name' in data and data['display_name'] is not None:
        dn_val = str(data['display_name']).strip()
        if dn_val and dn_val.lower() != clean:
            return 400, {'error': 'display_name must match domain casing (only case can differ)'}, None
        # An empty string clears the display_name in DB (previously an empty was ignored)
        upds.append("display_name = ?")
        params.append(dn_val)

    if 'folder' in data and data['folder'] is not None:
        f_val = str(data['folder']).strip()
        if len(f_val) > 100:
            return 400, {'error': 'folder max 100 characters'}, None
        upds.append("folder = ?")
        params.append(f_val)

    if 'category' in data and data['category'] is not None:
        upds.append("category = ?")
        params.append(str(data['category']).strip())

    if 'jev_decision' in data and data['jev_decision'] is not None:
        jd_val = str(data['jev_decision']).strip().upper()
        if jd_val not in ('RENEW', 'REVIEW', 'DROP', 'N/A'):
            return 400, {'error': 'jev_decision must be one of: RENEW, REVIEW, DROP, N/A'}, None
        upds.append("jev_decision = ?")
        params.append(jd_val)

    if 'notes' in data and data['notes'] is not None:
        upds.append("notes = ?")
        params.append(str(data['notes']).strip())

    for bool_field in ('ns_locked', 'records_unlocked'):
        if bool_field in data and data[bool_field] is not None:
            upds.append(f"{bool_field} = ?")
            params.append(1 if data[bool_field] in (1, True, '1', 'true') else 0)
    if 'sales_lander' in data and data['sales_lander'] is not None:
        # Strict validation against SALES_LANDER_KEYS (no more guessing)
        sl_val = str(data['sales_lander']).strip().lower()
        if sl_val not in SALES_LANDER_KEYS:
            return 400, {'error': 'Invalid sales_lander (must be one of: {})'.format(', '.join(SALES_LANDER_KEYS))}, None
        upds.append("sales_lander = ?")
        params.append(sl_val)
    if status_val is not None:
        upds.append("status = ?")
        params.append(status_val)

    if dnr_manual_val is not None:
        _cur_dnr_val = row['dnrater_bin_usd']
        _cur_dnr_note = row['dnrater_note']
        _unchanged_dnr = (
            _cur_dnr_val is not None
            and abs(float(_cur_dnr_val) - dnr_manual_val) < 0.005
            and bool(_cur_dnr_note)
        )
        if not _unchanged_dnr:
            upds.append("dnrater_bin_usd = ?")
            params.append(dnr_manual_val)
            upds.append("dnrater_estimated_at = ?")
            params.append(datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'))
            upds.append("dnrater_note = ?")
            params.append('Manual Estimate')

    if parsed_prices:
        _record_price_history(
            conn, row['id'], clean,
            {f: row[f] for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price')},
            parsed_prices)

    _sold = status_val == 'Vendu' and row['status'] != 'Vendu'
    delist_pending = False
    if upds:
        params.append(row['id'])
        cursor.execute(f"UPDATE domains SET {', '.join(upds)} WHERE id = ?", params)
        # CON-F3: durable delist intent in the SAME transaction as the
        # status change (a crash between commit and cascade must not lose
        # the delist of a freshly sold domain).
        if _sold:
            _enqueue_pending_delist(conn, row['id'], clean, reason='status_sold')
        conn.commit()
        if _sold:
            rep = _finalize_or_retry_delist(conn, row['id'], clean, reason='status_sold',
                                            delete_local_domain=False)
            delist_pending = bool(rep.get('pending_retry'))
    meta = {'row_id': row['id'], 'parsed_prices': parsed_prices, 'status_val': status_val,
            'previous_status': row['status']}
    _resp = {'success': True, 'domain': clean}
    if _sold:
        meta['delist_pending'] = delist_pending
        _resp['delist_pending'] = delist_pending
    return 200, _resp, meta


@bp.route('/api/domains/<domain_name>/update', methods=['POST'])
def api_domain_full_update(domain_name):
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        status_code, body, _meta = _domain_full_update_core(conn, clean, data)
        return jsonify(body), status_code
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/save-and-align', methods=['POST'])
def api_domain_save_and_align(domain_name):
    """Save & Align 6 Marketplaces - ONE server-orchestrated request
    (BATCH-ALN-1): the prices are saved and the alignment job is registered
    within the SAME request, so a browser refresh can no longer land between
    the two. The external marketplace work then runs in a server worker and
    survives any browser navigation.

    Responses:
      202 + job_id            - saved, alignment started;
      409 + existing_job_id   - saved, an identical alignment is already
                                running (attach to it, never start a second);
      200 + alignment
      : 'not_started'         - saved, but the server queue is full - the
                                alignment did NOT start (explicit state,
                                safe retry available);
      200 + alignment
      : 'skipped'             - saved as Vendu: a sold domain is NEVER
                                re-listed on marketplaces;
      4xx                     - validation failed, nothing was saved."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        status_code, body, meta = _domain_full_update_core(conn, clean, data)
        if meta is None:
            return jsonify(body), status_code
        if (meta['status_val'] == 'Vendu'
                and meta['previous_status'] != 'Vendu'):
            # The save (incl. the sold-cascade delist) is done; a sold domain
            # must never be re-listed on marketplaces - say so, honestly.
            return jsonify({'success': True, 'saved': True, 'domain': clean,
                            'alignment': 'skipped',
                            'message': 'Your changes have been saved. The domain is '
                                       'marked sold - marketplaces were delisted and '
                                       'no alignment is run for sold domains.'}), 200
        # Fresh merged prices (what the alignment job will push).
        row = conn.execute(
            "SELECT min_offer, floor_price, buy_now_price, target_price "
            "FROM domains WHERE id = ?", (meta['row_id'],)).fetchone()
        mps = [str(m).lower().strip() for m in (data.get('marketplaces') or _MARKETPLACE_KEYS)
               if str(m).strip()]
        prices = {'buy_now': row['buy_now_price'], 'min': row['min_offer'],
                  'floor': row['floor_price'], 'target': row['target_price']}
        fp = _omni_alignment_fingerprint(
            clean, mps, row['buy_now_price'], row['min_offer'], row['floor_price'],
            enable_catchall=bool(data.get('enable_catchall', False)))
        try:
            job_id = _job_start(
                _run_omni_alignment, clean, mps,
                row['buy_now_price'], row['min_offer'], row['floor_price'],
                bool(data.get('enable_catchall', False)),
                job_type='omni_alignment', fingerprint=fp, domain=clean,
                with_job=True)
        except _JobRejectedError as e:
            if e.code == 'duplicate_job':
                # P2 409 contract (same fields as every other dedup'd
                # operation) + the honest save state: the prices ARE saved,
                # the caller must attach to the existing job.
                d = {'success': False, 'error': e.code, 'message': e.message,
                     'saved': True, 'alignment': 'already_running',
                     'existing_job_id': (e.existing or {}).get('id'),
                     'existing_job_status': (e.existing or {}).get('status'),
                     'existing_job_type': (e.existing or {}).get('job_type'),
                     'existing_job_started_at': (e.existing or {}).get('started_at')}
                d['message'] = ('Your changes have been saved. This alignment is '
                                'already running - you do not need to start it again.')
                return jsonify(d), 409
            # queue_full: the save is durable; the alignment simply did not start.
            return jsonify({'success': True, 'saved': True, 'domain': clean,
                            'alignment': 'not_started', 'reason': 'server_busy',
                            'prices': prices,
                            'message': 'Your changes have been saved. The alignment '
                                       'could not start because the server is busy. '
                                       'You can safely start it again.'}), 200
        return jsonify({'success': True, 'saved': True, 'domain': clean,
                        'alignment': 'started', 'job_id': job_id,
                        'prices': prices, 'marketplaces': sorted(mps),
                        'message': 'Your changes have been saved. The marketplace '
                                   'alignment has started and continues on the '
                                   'server even if you refresh or leave the page.'}), 202
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/price-history', methods=['GET'])
def api_domain_price_history(domain_name):
    """History of the 4 domain prices (descending order, max 100 rows)."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        rows = cursor.execute(
            "SELECT id, domain_id, domain_name, field_name, old_value, new_value, source, changed_at "
            "FROM domain_price_history WHERE domain_name = ? ORDER BY id DESC LIMIT 100",
            (clean,)
        ).fetchall()
        return jsonify({'success': True, 'domain': clean,
                        'history': [row_to_dict(r) for r in rows]})
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/dns', methods=['GET', 'POST', 'DELETE'])
def api_domain_active_ns_dns(domain_name):
    """Reads and writes DNS records directly on the active Nameservers (Cloudflare or Registrar)
    NEVER replacing the Nameservers."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        _, is_on_cf = _cloudflare_locked(cursor, domain['id'])

        # GET: read records + ground truth on NS (live vs DB)
        if request.method == 'GET':
            db_ns_str = (domain.get('current_nameservers') or '').strip()
            checked_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            if is_on_cf and CLOUDFLARE.is_configured():
                zone = CLOUDFLARE.find_zone(clean)
                if zone:
                    try:
                        records = [CloudflareClient.normalize_record(r) for r in CLOUDFLARE.list_records(zone['id'])]
                    except Exception as e:
                        # Upstream API error (HTTP 4xx/timeout) -> clean 200 + warning, never a 500
                        return jsonify({'success': False, 'records': [], 'provider': 'Cloudflare API',
                                        'warning': str(e)[:180]})
                    return jsonify({'success': True, 'records': records, 'provider': 'Cloudflare API',
                                    'message': None, 'live_nameservers': None,
                                    'db_nameservers': db_ns_str or None, 'ns_desync': False,
                                    'checked_at': checked_at})
            _route_g, _route_prov_g, _ = _resolve_txt_push_route(cursor, domain['id'], domain.get('registrar') or '')
            adapter = RegistrarManager.get_adapter(_route_prov_g) if _route_prov_g else RegistrarManager.get_adapter(domain['registrar'])
            if _route_g == 'registrar' and adapter is not None and adapter.is_configured() and hasattr(adapter, 'list_dns_records'):
                live_ns_list = None
                try:
                    info = adapter.get_domain_info(clean)
                    if info.get('success'):
                        cand = [str(n).strip().lower() for n in (info.get('nameservers') or []) if str(n).strip()]
                        if 1 <= len(cand) <= 8 and all('.' in c and ' ' not in c for c in cand):
                            live_ns_list = cand
                except Exception:
                    live_ns_list = None
                try:
                    res = adapter.list_dns_records(clean)
                except Exception as e:
                    # Upstream API error (e.g. HTTP 418 Unstoppable Domains / timeout)
                    # -> clean 200 + warning instead of a 500 with a 19-line traceback
                    return jsonify({'success': False, 'records': [], 'provider': adapter.name,
                                    'warning': str(e)[:180]})
                if isinstance(res, dict) and (res.get('success') is False or res.get('mode') == 'MANUAL_ASSISTED'):
                    return jsonify({
                        'success': False,
                        'records': [],
                        'provider': adapter.name,
                        'mode': res.get('mode'),
                        'warning': res.get('error') or res.get('message') or 'Manual DNS management required',
                        'live_nameservers': ','.join(live_ns_list) if live_ns_list else None,
                        'db_nameservers': db_ns_str or None,
                        'ns_desync': bool(live_ns_list and db_ns_str and _norm_ns_set(live_ns_list) != _norm_ns_set(db_ns_str)),
                        'checked_at': checked_at,
                    })
                return jsonify({
                    'success': True,
                    'records': res.get('records') or [],
                    'provider': adapter.name,
                    'message': res.get('dns_status') or res.get('message') or None,
                    'live_nameservers': ','.join(live_ns_list) if live_ns_list else None,
                    'db_nameservers': db_ns_str or None,
                    'ns_desync': bool(live_ns_list and db_ns_str and _norm_ns_set(live_ns_list) != _norm_ns_set(db_ns_str)),
                    'checked_at': checked_at,
                })
            return jsonify({'success': False, 'records': [],
                            'provider': (adapter.name if adapter else 'Not connected') or 'Not connected',
                            'mode': 'MANUAL_ASSISTED',
                            'warning': f"Active DNS route for {clean} is not connected via API (manual DNS required).",
                            'message': None, 'live_nameservers': None,
                            'db_nameservers': db_ns_str or None, 'ns_desync': False,
                            'checked_at': checked_at})

        # Strict server-side verification of the ns_locked and records_unlocked columns of portfolio.db
        ns_locked_flag = int(domain.get('ns_locked') or 0) == 1 or is_on_cf
        recs_unlocked_flag = int(domain.get('records_unlocked') or 0) == 1

        # POST: add record
        if request.method == 'POST':
            data = request.json or {}
            rtype = (data.get('type') or 'TXT').upper()
            if rtype not in ('TXT', 'CNAME', 'A', 'MX', 'AAAA', 'NS'):
                return jsonify({'error': f"Unsupported record type: {rtype} (allowed: TXT, CNAME, A, MX, AAAA, NS)"}), 400
            host = data.get('host', '@')
            val = data.get('value', '')
            ttl = int(data.get('ttl', 300))
            if not val:
                return jsonify({'error': 'Record value required'}), 400

            if rtype != 'TXT' and ns_locked_flag and not recs_unlocked_flag:
                return jsonify({
                    'error': f"Domain locked in portfolio.db: only TXT records are allowed while records_unlocked is not active on {clean}."
                }), 403

            if is_on_cf:
                # NS records are strictly locked on a CF zone (delegation is
                # managed on Cloudflare) - even with records_unlocked=1.
                if rtype == 'NS':
                    return jsonify({
                        'error': f"NS records are strictly locked on {clean} (Cloudflare zone delegation)."
                    }), 403
                if not CLOUDFLARE.is_configured():
                    return jsonify({'error': 'Cloudflare API not configured in .env'}), 400
                zone = CLOUDFLARE.find_zone(clean)
                if not zone:
                    return jsonify({'error': 'Cloudflare zone not found'}), 404
                full_name = CLOUDFLARE._qualify_record_name(clean, host)
                rec = CLOUDFLARE.add_record(zone['id'], rtype, full_name, val, proxied=False, ttl=ttl)
                audit_dns(conn, domain['id'], 'dns_record_added', 'Cloudflare', {'type': rtype, 'host': host, 'value': val}, 'success')
                return jsonify({'success': True, 'record': rec, 'provider': 'Cloudflare API'})

            _route_p, _route_prov_p, _ = _resolve_txt_push_route(cursor, domain['id'], domain.get('registrar') or '')
            if _route_p != 'registrar' or not _route_prov_p:
                return jsonify({
                    'success': False,
                    'mode': 'MANUAL_ASSISTED',
                    'error': f"Active DNS route for {clean} is manual (no configured API adapter for current nameservers)."
                }), 400
            adapter = RegistrarManager.get_adapter(_route_prov_p)
            if not adapter or not adapter.is_configured() or not hasattr(adapter, 'add_dns_record'):
                return jsonify({
                    'success': False,
                    'mode': 'MANUAL_ASSISTED',
                    'error': f"DNS provider API ({_route_prov_p}) not configured in .env"
                }), 400
            try:
                res = adapter.add_dns_record(clean, rtype, host, val, ttl)
            except Exception as e:
                audit_dns(conn, domain['id'], 'dns_record_added', adapter.name, {'type': rtype, 'host': host, 'value': val, 'error': str(e)[:120]}, 'error')
                conn.commit()
                return jsonify({'success': False, 'error': str(e)[:180], 'provider': adapter.name}), 502
            if not isinstance(res, dict) or res.get('success') is False or res.get('mode') == 'MANUAL_ASSISTED':
                err_msg = (res.get('error') or res.get('message') or f'{adapter.name} requires manual DNS entry') if isinstance(res, dict) else 'DNS write rejected'
                audit_dns(conn, domain['id'], 'dns_record_added', adapter.name, {'type': rtype, 'host': host, 'value': val, 'error': err_msg[:120]}, 'error')
                conn.commit()
                return jsonify({
                    'success': False,
                    'error': err_msg,
                    'mode': res.get('mode') if isinstance(res, dict) else None,
                    'provider': adapter.name,
                }), 400
            audit_dns(conn, domain['id'], 'dns_record_added', adapter.name, {'type': rtype, 'host': host, 'value': val}, 'success')
            conn.commit()
            return jsonify({'success': True, 'record': res, 'provider': adapter.name})

        # DELETE: removal
        if request.method == 'DELETE':
            data = request.json or {}
            rtype = (data.get('type') or 'TXT').upper()
            host = data.get('host', '@')
            val = str(data.get('value') or '')

            # Same lock as POST: non-TXT forbidden while records_unlocked is not active
            if rtype != 'TXT' and ns_locked_flag and not recs_unlocked_flag:
                return jsonify({
                    'error': f"Domain locked in portfolio.db: only TXT records can be deleted while records_unlocked is not active on {clean}."
                }), 403

            # NS records are strictly locked on a CF zone (delegation is
            # managed on Cloudflare) - even with records_unlocked=1.
            if rtype == 'NS' and is_on_cf:
                return jsonify({
                    'error': f"NS records are strictly locked on {clean} (Cloudflare zone delegation)."
                }), 403

            if is_on_cf and CLOUDFLARE.is_configured():
                removed = False
                if rtype == 'TXT':
                    CLOUDFLARE.remove_txt_record(clean, host, val)
                    removed = True
                else:
                    zone = CLOUDFLARE.find_zone(clean)
                    if not zone:
                        return jsonify({'error': 'Cloudflare zone not found'}), 404
                    full_name = CLOUDFLARE._qualify_record_name(clean, host).lower()
                    try:
                        cf_records = CLOUDFLARE.list_records(zone['id'], record_type=rtype)
                    except Exception as e:
                        return jsonify({'success': False, 'error': f"Cloudflare list_records: {str(e)[:150]}"}), 502
                    for r in (cf_records or []):
                        try:
                            r_id = r.get('id')
                            r_name = str(r.get('name') or '').lower()
                            r_data = str(r.get('content') or r.get('data') or '')
                            match_name = (r_name == full_name)
                            match_val = (r_data == val) or (
                                rtype == 'MX' and r_data.split(' ', 1)[-1] == val)
                            if r_id and match_name and match_val:
                                CLOUDFLARE.delete_record(zone['id'], r_id)
                                removed = True
                        except Exception:
                            continue
                audit_dns(conn, domain['id'], 'dns_record_deleted', 'Cloudflare',
                          {'type': rtype, 'host': host, 'value': val}, 'success')
                conn.commit()
                return jsonify({'success': True, 'removed': removed, 'provider': 'Cloudflare API'})
            _route_d, _route_prov_d, _ = _resolve_txt_push_route(cursor, domain['id'], domain.get('registrar') or '')
            if _route_d != 'registrar' or not _route_prov_d:
                return jsonify({
                    'success': False,
                    'mode': 'MANUAL_ASSISTED',
                    'error': f"Active DNS route for {clean} is manual (no configured API adapter for current nameservers)."
                }), 400
            adapter = RegistrarManager.get_adapter(_route_prov_d)
            if adapter and adapter.is_configured() and hasattr(adapter, 'remove_dns_record'):
                try:
                    res = adapter.remove_dns_record(clean, rtype, host, val)
                except Exception as e:
                    audit_dns(conn, domain['id'], 'dns_record_deleted', adapter.name,
                              {'type': rtype, 'host': host, 'value': val, 'error': str(e)[:120]}, 'error')
                    conn.commit()
                    return jsonify({'success': False, 'error': str(e)[:180], 'provider': adapter.name}), 502
                if not isinstance(res, dict) or res.get('success') is False or res.get('mode') == 'MANUAL_ASSISTED':
                    err_msg = (res.get('error') or res.get('message') or f'{adapter.name} requires manual DNS removal') if isinstance(res, dict) else 'DNS delete rejected'
                    audit_dns(conn, domain['id'], 'dns_record_deleted', adapter.name,
                              {'type': rtype, 'host': host, 'value': val, 'error': err_msg[:120]}, 'error')
                    conn.commit()
                    return jsonify({
                        'success': False,
                        'error': err_msg,
                        'mode': res.get('mode') if isinstance(res, dict) else None,
                        'provider': adapter.name,
                    }), 400
                audit_dns(conn, domain['id'], 'dns_record_deleted', adapter.name,
                          {'type': rtype, 'host': host, 'value': val}, 'success')
                conn.commit()
                return jsonify({'success': True, 'removed': bool((res or {}).get('removed', True)),
                                'provider': adapter.name})
            return jsonify({
                'success': False,
                'removed': False,
                'mode': 'MANUAL_ASSISTED',
                'error': f"DNS provider API ({_route_prov_d}) not configured or does not support record deletion."
            }), 400
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/verify_truth', methods=['POST'])
def api_domain_verify_truth(domain_name):
    """Ground truth: live verification (real NS, Catch-All DNS, Sales Page) +
    automatic correction of portfolio.db on drift (dns_audit_logs trace)."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        report = _run_truth_verification(conn, domain)
        return jsonify({'success': True, 'report': report})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:300]}), 500
    finally:
        conn.close()


def _dnrater_usage_note(res):
    """Short clean summary stored in domains.dnrater_note (no secret material)."""
    du, dl = res.get('daily_used'), res.get('daily_limit')
    if du is not None and dl is not None:
        return f"DNRater API (daily: {du}/{dl})"
    if res.get('network'):
        return f"DNRater x402 ({res['network']})"
    return "DNRater API"


def _bin_apply_to_matrix(cursor, row, clean, bin_val, conn):
    """BATCH-2: one-click calibration (apply_to_matrix). Recomputes the
    canonical 4-price matrix from the (manual or DNRater) BIN -
    min_offer <= floor_price <= target_price <= buy_now_price - and persists
    it in the SAME transaction as the dnrater_* columns, with a
    domain_price_history trace (source='bin_estimate').
    Returns the calibrated prices dict, or None when calibration is not
    possible. The caller commits."""
    cal = _calibrate_prices(bin_val)
    if not cal or cal[0] is None:
        return None
    tgt, flr, min_o = cal
    new_prices = {
        'min_offer': min_o, 'floor_price': flr, 'target_price': tgt,
        'buy_now_price': round(float(bin_val), 2),
    }
    _record_price_history(
        conn, row['id'], clean,
        {f: row[f] for f in ('min_offer', 'floor_price', 'buy_now_price', 'target_price')},
        new_prices, source='bin_estimate')
    cursor.execute(
        "UPDATE domains SET min_offer = ?, floor_price = ?, target_price = ?, buy_now_price = ? "
        "WHERE id = ?",
        (new_prices['min_offer'], new_prices['floor_price'],
         new_prices['target_price'], new_prices['buy_now_price'], row['id']))
    return new_prices


@bp.route('/api/domains/<domain_name>/bin-estimate', methods=['POST'])
def api_domain_bin_estimate(domain_name):
    """On-demand DNRater BIN valuation (30 DNRater coins per lookup).

    Strictly on demand: never called at boot, on a cron, or during a sync.
    Optional JSON body: payment_tx (USDC x402 transaction hash) and
    payment_network (base|solana) for the x402 payment flow.
    On success the result is persisted in domains (dnrater_bin_usd /
    dnrater_estimated_at / dnrater_note); on failure the previously stored
    estimate is never touched.

    BATCH-2: manual entry - {"manual_bin": 2400} (or manual_bin_usd) skips
    DNRater entirely: ZERO network, ZERO coins, ALL TLDs accepted, value
    validated in (0, 10_000_000] (else 400 INVALID_MANUAL_BIN) and persisted
    immediately; apply_to_matrix=True recalibrates the 4-price matrix in the
    SAME transaction and returns calibrated_prices.
    """
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    data = request.get_json(silent=True) or {}
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute(
            "SELECT id, min_offer, floor_price, buy_now_price, target_price, "
            "dnrater_bin_usd, dnrater_note FROM domains WHERE domain_name = ?", (clean,)
        ).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404

        # BATCH-2: manual BIN entry (all TLDs, 0 network, 0 coins)
        manual_raw = data.get('manual_bin', data.get('manual_bin_usd'))
        if manual_raw is not None and str(manual_raw).strip() != '':
            try:
                mval = float(manual_raw)
            except (TypeError, ValueError):
                return jsonify({
                    'success': False, 'domain_name': clean,
                    'error_code': 'INVALID_MANUAL_BIN',
                    'error': 'Manual BIN estimate must be a number between $1 and $10,000,000.'}), 400
            if not (0 < mval <= 10_000_000):
                return jsonify({
                    'success': False, 'domain_name': clean,
                    'error_code': 'INVALID_MANUAL_BIN',
                    'error': 'Manual BIN estimate must be a number between $1 and $10,000,000.'}), 400
            mval_r = round(mval, 2)
            now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            existing_bin = row['dnrater_bin_usd']
            existing_note = row['dnrater_note']
            if (data.get('preserve_note') and existing_bin is not None
                    and abs(float(existing_bin) - mval_r) < 0.005 and existing_note):
                note = str(existing_note)[:120]
            else:
                note = str(data.get('note') or 'Manual Estimate').strip()[:120]
            cursor.execute(
                "UPDATE domains SET dnrater_bin_usd = ?, dnrater_estimated_at = ?, dnrater_note = ? "
                "WHERE id = ?", (mval_r, now_utc, note, row['id']))
            calibrated = _bin_apply_to_matrix(cursor, row, clean, mval_r, conn) \
                if data.get('apply_to_matrix') else None
            conn.commit()
            resp = {
                'success': True,
                'domain': clean,
                'domain_name': clean,
                'source': 'manual',
                'recommended_bin': mval_r,
                'dnrater_bin_usd': mval_r,
                'dnrater_estimated_at': now_utc,
                'dnrater_note': note,
            }
            if calibrated is not None:
                resp['calibrated_prices'] = calibrated
            return jsonify(resp)

        res = DNRATER.appraise(clean, payment_tx=data.get('payment_tx'),
                               payment_network=data.get('payment_network'))
        if res.get('success'):
            now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
            note = _dnrater_usage_note(res)
            bin_usd = float(res['recommended_bin'])
            cursor.execute(
                "UPDATE domains SET dnrater_bin_usd = ?, dnrater_estimated_at = ?, dnrater_note = ? "
                "WHERE id = ?", (bin_usd, now_utc, note, row['id']))
            # BATCH-2: the API click auto-saves in DB (as before) and can
            # additionally calibrate the 4-price matrix in the same commit.
            calibrated = _bin_apply_to_matrix(cursor, row, clean, bin_usd, conn) \
                if data.get('apply_to_matrix') else None
            conn.commit()
            resp = {
                'success': True,
                'domain_name': clean,
                'dnrater_bin_usd': bin_usd,
                'dnrater_estimated_at': now_utc,
                'dnrater_note': note,
                'recommended_bin': bin_usd,
                'source': 'dnrater',
                'usage': {
                    'daily_used': res.get('daily_used'),
                    'daily_limit': res.get('daily_limit'),
                    'daily_remaining': res.get('daily_remaining'),
                    'coins_remaining': res.get('coins_remaining'),
                },
                'x402': res.get('x402'),
            }
            if calibrated is not None:
                resp['calibrated_prices'] = calibrated
            return jsonify(resp)
        http_code = res.get('status_code') or 502
        if res.get('error_code') == 'TEST_MODE_BLOCKED' or http_code == 401:
            http_code = 503
        elif http_code == 200:
            http_code = 502  # 200 is reserved for a successful valuation
        return jsonify({
            'success': False,
            'domain_name': clean,
            'error_code': res.get('error_code'),
            'error': res.get('error'),
            'x402': res.get('x402'),
        }), http_code
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/push-verify-txt', methods=['POST'])
def api_domain_push_verify_txt(domain_name):
    """Pushes ONLY the configured verification TXTs (marketplaces
    + custom, via _get_txt_overview = cfg:*/UI priority then .env) on the domain -
    Cloudflare API when the domain is on CF, otherwise Registrar DNS. No more
    omni listing (delisting+TXT); explicit dns_audit_logs trace."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        _, is_cf = _cloudflare_locked(cursor, domain['id'])

        # Configured TXTs (marketplaces + custom) - only the ones already set up
        ov = _get_txt_overview(conn)
        txts = []
        mp_txts = ov.get('marketplace_txts') or {}
        for mp in _MARKETPLACE_KEYS:
            info = mp_txts.get(mp) or {}
            if info.get('configured'):
                txts.append({'mp': mp, 'host': (info.get('host') or '@'), 'value': info.get('value')})
        for c in ov.get('custom_txts') or []:
            if c.get('host') and c.get('value'):
                txts.append({'mp': 'custom_{}'.format(c['host']), 'host': c['host'], 'value': c['value']})

        push_details = []
        pushed_count = 0
        if is_cf:
            if not CLOUDFLARE.is_configured():
                return jsonify({'success': False, 'error': 'Cloudflare API not configured in .env'}), 400
            for rec in txts:
                try:
                    CLOUDFLARE.ensure_txt_record(clean, rec['host'], rec['value'], 300)
                    pushed_count += 1
                    push_details.append({'mp': rec['mp'], 'status': 'ok', 'route': 'cloudflare'})
                except Exception as e:
                    push_details.append({'mp': rec['mp'], 'status': 'error', 'route': 'cloudflare', 'error': str(e)[:120]})
        else:
            # NS-aware route: the authoritative DNS provider (actual
            # nameservers) wins over the domains.registrar label (e.g. UD
            # label + Spaceship nameservers -> push via Spaceship).
            _route, route_provider, _action = _resolve_txt_push_route(
                cursor, domain['id'], domain.get('registrar') or '')
            adapter = RegistrarManager.get_adapter(route_provider) if route_provider else None
            if (route_provider and adapter is not None and adapter.is_configured()
                    and hasattr(adapter, 'add_dns_record')):
                for rec in txts:
                    try:
                        adapter.add_dns_record(clean, 'TXT', rec['host'], rec['value'], 300)
                        pushed_count += 1
                        push_details.append({'mp': rec['mp'], 'status': 'ok', 'route': 'registrar'})
                    except Exception as e:
                        push_details.append({'mp': rec['mp'], 'status': 'error', 'route': 'registrar', 'error': str(e)[:120]})
            else:
                for rec in txts:
                    push_details.append({'mp': rec['mp'], 'status': 'manual', 'route': 'manual'})

        audit_dns(conn, domain['id'], 'push_verify_txt',
                  'Cloudflare' if is_cf else (domain.get('registrar') or 'System'),
                  {'pushed': pushed_count, 'total': len(txts), 'on_cloudflare': is_cf},
                  'SUCCESS' if pushed_count == len(txts) and txts else ('PARTIAL' if pushed_count else 'SKIPPED'))
        return jsonify({'success': True, 'domain_name': clean, 'on_cloudflare': is_cf,
                        'pushed_count': pushed_count, 'results': push_details})
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/lander', methods=['POST'])
def api_domain_set_lander(domain_name):
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'error': 'Invalid domain name'}), 400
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
    domain = None
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        _, is_cf = _cloudflare_locked(cursor, domain['id'])
        if is_cf:
            cf_blk = True
            if strategy == 'ns_takeover':
                _, cf_blk, _ = _cf_ns_change_blocked(cursor, domain['id'])
            if cf_blk:
                cf_err = f'Forbidden: {clean} is on Cloudflare (active website, sales lander forbidden).'
                cf_step = [{'step': 'cloudflare_guard', 'status': 'failed', 'detail': cf_err}]
                return jsonify({
                    'success': False,
                    'status': 403,
                    'error': cf_err,
                    'domain': clean,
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
                err_payload = {
                    'success': False,
                    'status': code,
                    'error': res.get('error'),
                    'domain': clean,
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
                }
                if res.get('code'):
                    err_payload['code'] = res['code']
                return jsonify(err_payload), code
            resp_ok = {
                'success': True,
                'domain': clean,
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
            }
            for _k in ('catchall_status', 'base_nameservers', 'current_nameservers'):
                if _k in res:
                    resp_ok[_k] = res[_k]
            return jsonify(resp_ok)
    finally:
        conn.close()
    fp = 'lander_set:%s:%s:%s' % (clean, lander, strategy)
    try:
        job_id = _job_start(
            _run_lander_set_single, clean, lander, strategy, allow_ns_change,
            job_type='lander_set', fingerprint=fp, domain=clean)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({
        'success': True,
        'async': True,
        'job_id': job_id,
        'domain': clean,
        'lander': lander,
        'strategy': strategy,
        'commission_note': SALES_LANDER_COMMISSION_NOTES.get(lander, ''),
        'message': f'Sales Page update started for {clean}',
    }), 202


@bp.route('/api/domains/check_existing', methods=['POST'])
def api_domains_check_existing():
    """Read-only - anti-duplicate for the bulk lot preview.
    POST {"names": ["a.com", ...]} -> {"existing": [...], "new": [...]}"""
    data = request.get_json() or {}
    names = data.get('names') or []
    cleaned = []
    for n in list(names)[:200]:
        dn = normalize_domain_name(str(n))
        if dn and dn not in cleaned:
            cleaned.append(dn)
    existing = set()
    if cleaned:
        conn = get_db()
        try:
            cursor = conn.cursor()
            for i in range(0, len(cleaned), 500):
                chunk = cleaned[i:i + 500]
                q = "SELECT domain_name FROM domains WHERE domain_name IN (%s)" % ",".join("?" * len(chunk))
                existing.update(r[0] for r in cursor.execute(q, chunk).fetchall())
        finally:
            conn.close()
    return jsonify({'success': True, 'existing': sorted(existing),
                    'new': [n for n in cleaned if n not in existing]})


@bp.route('/api/domains/<int:domain_id>/deal_links')
def api_domain_deal_links(domain_id):
    """Domain payment links (4 platforms) with dynamic SEDO_CAMPAIGN_ID / SEDO_PARTNER_ID."""
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        name = domain['domain_name'].lower()
        checkout = None
        checkout_err = None
        if SELLERHUB.is_configured():
            try:
                r = SELLERHUB.create_checkout_link(
                    name,
                    base_price=float(domain.get('buy_now_price') or 0) or None)
                checkout = {'url': (r or {}).get('url'), 'validTill': (r or {}).get('validTill')}
            except Exception as e:
                checkout_err = str(e)[:200]
        price = float(domain.get('buy_now_price') or 0) or None
        sh = checkout or {}
        sedo_check_url = _build_sedo_offer_url(name, conn=conn, check_offer_endpoint=True)
        sedo_commerce_url = _build_sedo_offer_url(name, conn=conn, check_offer_endpoint=False)
        links = {
            'sellerhub': {
                'title': 'Spaceship SellerHub Checkout (5%)',
                'commission': '5%',
                'url': sh.get('url'),
                'valid_till': sh.get('validTill'),
                'type': 'api_generated',
                'error': checkout_err,
            },
            'sedo': {
                'title': 'Sedo Partner Deal (3% - 5%)',
                'commission': '3% - 5% (transfer)',
                'url': sedo_check_url,
                'type': 'partner_link',
            },
            'atom': {
                'title': 'Atom Direct Page (7.5%) / AtomPay (4.5%)',
                'commission': '4.5% via AtomPay / 7.5% direct',
                'url': 'https://www.atom.com/name/%s' % name,
                'atompay_info': 'For the flat 4.5%: create the escrow link in Atom > AtomPay (buyer details required).',
                'type': 'direct_page',
            },
            'afternic': {
                'title': 'Afternic / GoDaddy Direct (5% Custom Link)',
                'commission': '5% (min $15) via Custom Checkout',
                'url': 'https://www.afternic.com/forsale/%s' % name,
                'godaddy_custom_info': 'For the 5% GoDaddy link (valid 7 days): Afternic > Portfolio > "..." > Create Custom Checkout Link.',
                'type': 'direct_page',
            },
        }
        return jsonify({
            'success': True,
            'domain': name,
            'domain_name': name,
            'price': price,
            'links': links,
            'sellerhub_checkout': checkout,
            'sellerhub_checkout_error': checkout_err,
            'sedo_partner_link': sedo_commerce_url,
            'https_lander_badge': _https_lander_badge(domain),
            'landing_page_url': domain.get('landing_page_url') or None,
        })
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/auth-code', methods=['POST'])
def api_domain_fetch_auth_code(domain_name):
    """Fetches the EPP / Auth Code from the registrar (with optional unlock)
    and can forward it directly to Afternic when a transaction_id is provided."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400
    data = request.json or {}
    unlock_first = bool(data.get('unlock_first', True))
    afternic_tx_id = (data.get('afternic_transaction_id') or '').strip()

    conn = get_db()
    try:
        row = conn.execute("SELECT id, domain_name, registrar FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found in portfolio.db'}), 404
        adapter = RegistrarManager.get_adapter(row['registrar'])
        if not adapter.is_configured():
            return jsonify({'success': False, 'error': f"Registrar {row['registrar']} not configured in .env"}), 400

        steps = []
        if unlock_first:
            try:
                ul_res = adapter.set_transfer_lock(clean, is_locked=False)
                if isinstance(ul_res, dict) and ul_res.get('success') and ul_res.get('mode') != 'MANUAL_ASSISTED':
                    conn.execute("UPDATE domains SET transfer_locked = 0 WHERE id = ?", (row['id'],))
                    steps.append({'step': 'unlock_transfer', 'status': 'ok', 'detail': 'Transfer lock disabled at the registrar'})
                else:
                    ul_err = (ul_res.get('error') or ul_res.get('message')) if isinstance(ul_res, dict) else None
                    steps.append({'step': 'unlock_transfer', 'status': 'warning',
                                  'detail': ul_err or 'Transfer unlock not confirmed by registrar'})
            except Exception as e:
                steps.append({'step': 'unlock_transfer', 'status': 'warning', 'detail': str(e)[:120]})

        auth_res = adapter.get_auth_code(clean)
        auth_code = (auth_res or {}).get('auth_code')
        if not isinstance(auth_res, dict) or not auth_res.get('success') or not auth_code:
            return jsonify({
                'success': False,
                'error': (auth_res.get('error') if isinstance(auth_res, dict) else None) or 'EPP code not available via API for this registrar',
                'steps': steps
            }), 400

        steps.append({'step': 'fetch_auth_code', 'status': 'ok', 'detail': f"EPP code retrieved from {adapter.name}"})

        afternic_forwarded = False
        if afternic_tx_id:
            if AFTERNIC.is_configured():
                try:
                    AFTERNIC.submit_sale_auth_code(afternic_tx_id, auth_code)
                    afternic_forwarded = True
                    steps.append({'step': 'afternic_submit_epp', 'status': 'ok', 'detail': f"EPP code sent to Afternic (tx {afternic_tx_id})"})
                except Exception as e:
                    steps.append({'step': 'afternic_submit_epp', 'status': 'failed', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'afternic_submit_epp', 'status': 'failed',
                              'detail': 'Afternic API not configured - EPP code was NOT forwarded'})

        warn_steps = [s for s in steps if s.get('status') in ('warning', 'failed')]
        partial = bool(warn_steps)
        warnings = [s.get('detail') for s in warn_steps if s.get('detail')]

        audit_dns(conn, row['id'], 'auth_code_retrieved', adapter.name,
                  {'unlocked': unlock_first, 'afternic_tx': afternic_tx_id or None,
                   'afternic_forwarded': afternic_forwarded, 'warnings': warnings},
                  'partial' if partial else 'success')
        conn.commit()
        return jsonify({
            'success': True,
            'partial': partial,
            'warnings': warnings,
            'afternic_forwarded': afternic_forwarded,
            'domain': clean,
            'registrar': adapter.name,
            'auth_code': auth_code,
            'expires': auth_res.get('expires'),
            'steps': steps
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/registrar-security', methods=['POST'])
def api_domain_registrar_security(domain_name):
    """Enables or disables Transfer Lock and Auto-Renew directly via the registrar API and updates portfolio.db."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400
    data = request.json or {}
    conn = get_db()
    try:
        row = conn.execute("SELECT id, registrar, transfer_locked, auto_renew FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found in portfolio.db'}), 404
        adapter = RegistrarManager.get_adapter(row['registrar'])
        if not adapter.is_configured():
            return jsonify({'success': False, 'error': f"Registrar {row['registrar']} not configured in .env"}), 400

        has_lock = 'transfer_locked' in data and data['transfer_locked'] is not None
        has_ar = 'auto_renew' in data and data['auto_renew'] is not None
        if not has_lock and not has_ar:
            return jsonify({'success': False, 'error': 'transfer_locked or auto_renew required'}), 400

        results = {}
        succeeded = []
        errors = []
        if has_lock:
            want_lock = bool(data['transfer_locked'] in (1, True, '1', 'true'))
            try:
                r_lock = adapter.set_transfer_lock(clean, is_locked=want_lock)
            except Exception as exc:
                r_lock = {'success': False, 'error': str(exc)[:180]}
            if isinstance(r_lock, dict) and r_lock.get('success') and r_lock.get('mode') != 'MANUAL_ASSISTED':
                conn.execute("UPDATE domains SET transfer_locked = ? WHERE id = ?", (1 if want_lock else 0, row['id']))
                results['transfer_locked'] = want_lock
                succeeded.append('transfer_locked')
            else:
                err_l = ((r_lock.get('error') or r_lock.get('message')) if isinstance(r_lock, dict) else None) or 'Transfer lock update failed'
                results['transfer_lock_error'] = err_l
                errors.append(f"Transfer Lock: {err_l}")

        if has_ar:
            want_ar = bool(data['auto_renew'] in (1, True, '1', 'true'))
            try:
                r_ar = adapter.set_auto_renew(clean, auto_renew=want_ar)
            except Exception as exc:
                r_ar = {'success': False, 'error': str(exc)[:180]}
            if isinstance(r_ar, dict) and r_ar.get('success') and r_ar.get('mode') != 'MANUAL_ASSISTED':
                conn.execute("UPDATE domains SET auto_renew = ? WHERE id = ?", (1 if want_ar else 0, row['id']))
                results['auto_renew'] = want_ar
                succeeded.append('auto_renew')
            else:
                err_a = ((r_ar.get('error') or r_ar.get('message')) if isinstance(r_ar, dict) else None) or 'Auto-renew update failed'
                results['auto_renew_error'] = err_a
                errors.append(f"Auto-Renew: {err_a}")

        if errors and not succeeded:
            audit_dns(conn, row['id'], 'registrar_security_updated', adapter.name, results, 'error')
            conn.commit()
            return jsonify({
                'success': False,
                'partial': False,
                'domain': clean,
                'registrar': adapter.name,
                'error': '; '.join(errors),
                'errors': errors,
                **results,
            }), 400

        partial = bool(errors and succeeded)
        audit_dns(conn, row['id'], 'registrar_security_updated', adapter.name, results, 'partial' if partial else 'success')
        conn.commit()
        resp_sec = {
            'success': True,
            'partial': partial,
            'domain': clean,
            'registrar': adapter.name,
            'errors': errors,
            **results,
        }
        if partial:
            resp_sec['warning'] = '; '.join(errors)
        return jsonify(resp_sec)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()


@bp.route('/api/domains/<domain_name>/advanced-marketplace', methods=['POST'])
def api_domain_advanced_marketplace(domain_name):
    """Configures in 1 click the advanced marketplace options:
      - Lease-to-Own (LTO) on Afternic v3 and Dynadot v2 (2 to 60 months)
      - Sedo parking Master Keywords (SetKeyword)
      - Promotional discount, Category and Description on Atom."""
    clean = normalize_domain_name(domain_name)
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400
    data = request.json or {}
    conn = get_db()
    try:
        row = conn.execute("SELECT * FROM domains WHERE domain_name = ?", (clean,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found in portfolio.db'}), 404
        d = row_to_dict(row)
        price_bin = float(d.get('buy_now_price') or d.get('target_price') or _get_financial_defaults(conn)['defaultBuyNowUsd'])
        price_min = float(d.get('min_offer') or 0) or None
        steps = []

        # 1. Lease-to-Own (LTO) on Afternic + Dynadot v2
        if 'lto_enabled' in data and data['lto_enabled'] is not None:
            lto_on = bool(data['lto_enabled'] in (1, True, '1', 'true'))
            lto_months = max(2, min(int(data.get('lto_months') or 24), 60))
            if AFTERNIC.is_configured():
                try:
                    AFTERNIC.configure_lease_to_own(clean, enabled=lto_on, max_lease_period=lto_months, buynow_price=price_bin)
                    steps.append({'step': 'afternic_lto', 'status': 'ok', 'detail': f"Afternic LTO {'enabled' if lto_on else 'disabled'} (max {lto_months} months)"})
                except Exception as e:
                    steps.append({'step': 'afternic_lto', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'afternic_lto', 'status': 'warning', 'detail': 'Afternic API not configured'})
            is_native_dy = (d.get('registrar') or '').strip().lower() == 'dynadot'
            if is_native_dy:
                dy_ad = RegistrarManager.get_adapter('Dynadot')
                if dy_ad.is_configured() and hasattr(dy_ad, 'set_for_sale'):
                    try:
                        dy_ad.set_for_sale(
                            clean,
                            price_bin,
                            min_offer_price=price_min,
                            installment='Yes' if lto_on else None,
                            maximum_installments=min(lto_months, 12) if lto_on else None,
                        )
                        steps.append({'step': 'dynadot_lto', 'status': 'ok',
                                      'detail': f"Dynadot native Installments {'enabled' if lto_on else 'disabled'} ({min(lto_months, 12)} months)"})
                    except Exception as e:
                        steps.append({'step': 'dynadot_lto', 'status': 'warning', 'detail': str(e)[:140]})
                else:
                    steps.append({'step': 'dynadot_lto', 'status': 'warning', 'detail': 'Dynadot API3 not configured'})
            elif HUB_DYNADOT.is_configured():
                try:
                    HUB_DYNADOT.configure_lease_to_own(clean, price_usd=price_bin, enabled=lto_on, max_installments=min(lto_months, 36), min_offer_price=price_min)
                    steps.append({'step': 'dynadot_lto', 'status': 'ok', 'detail': f"Dynadot Installments {'enabled' if lto_on else 'disabled'} ({min(lto_months, 36)} months)"})
                except Exception as e:
                    steps.append({'step': 'dynadot_lto', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'dynadot_lto', 'status': 'warning', 'detail': 'Dynadot v2 API not configured'})

        # 2. Sedo Master Keywords (SetKeyword)
        sedo_kw = (data.get('sedo_keyword') or '').strip()
        if sedo_kw:
            if SEDO.is_configured():
                try:
                    SEDO.set_keywords(clean, sedo_kw, language=data.get('sedo_language') or 'en')
                    steps.append({'step': 'sedo_keyword', 'status': 'ok', 'detail': f"Sedo SetKeyword applied: {sedo_kw}"})
                except Exception as e:
                    steps.append({'step': 'sedo_keyword', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'sedo_keyword', 'status': 'warning', 'detail': 'Sedo API not configured'})

        # 3. Atom: Category, Description & promotional discount
        atom_cat = (data.get('atom_category') or '').strip()
        if atom_cat:
            if ATOM.is_configured():
                try:
                    ATOM.assign_primary_category(clean, atom_cat)
                    conn.execute("UPDATE domains SET category = ? WHERE id = ?", (atom_cat, d['id']))
                    steps.append({'step': 'atom_category', 'status': 'ok', 'detail': f"Atom category assigned: {atom_cat}"})
                except Exception as e:
                    steps.append({'step': 'atom_category', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'atom_category', 'status': 'warning', 'detail': 'Atom API not configured'})

        atom_disc = data.get('atom_discount_pct')
        if atom_disc is not None and str(atom_disc).strip() != '':
            if ATOM.is_configured():
                try:
                    ATOM.add_discount(clean, discount_percentage=float(atom_disc))
                    steps.append({'step': 'atom_discount', 'status': 'ok', 'detail': f"Atom discount applied: -{atom_disc}%"})
                except Exception as e:
                    steps.append({'step': 'atom_discount', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'atom_discount', 'status': 'warning', 'detail': 'Atom API not configured'})

        atom_desc = (data.get('atom_description') or '').strip()
        if atom_desc:
            if ATOM.is_configured():
                try:
                    ATOM.update_description(clean, atom_desc)
                    steps.append({'step': 'atom_description', 'status': 'ok', 'detail': 'Atom description updated'})
                except Exception as e:
                    steps.append({'step': 'atom_description', 'status': 'warning', 'detail': str(e)[:140]})
            else:
                steps.append({'step': 'atom_description', 'status': 'warning', 'detail': 'Atom API not configured'})

        if not steps:
            return jsonify({'success': False, 'domain': clean, 'steps': [], 'error': 'No marketplace options specified'}), 400

        ok_steps = [s for s in steps if s.get('status') == 'ok']
        err_steps = [s for s in steps if s.get('status') in ('warning', 'failed', 'error')]
        err_msgs = [s.get('detail') or s.get('step') for s in err_steps]
        if err_steps and not ok_steps:
            audit_dns(conn, d['id'], 'advanced_marketplace_options', 'Marketplaces', {'steps': steps}, 'error')
            conn.commit()
            return jsonify({
                'success': False,
                'partial': False,
                'domain': clean,
                'steps': steps,
                'errors': err_msgs,
                'error': '; '.join(err_msgs),
            }), 400

        partial = bool(err_steps and ok_steps)
        audit_dns(conn, d['id'], 'advanced_marketplace_options', 'Marketplaces', {'steps': steps}, 'partial' if partial else 'success')
        conn.commit()
        resp_adv = {
            'success': True,
            'partial': partial,
            'domain': clean,
            'steps': steps,
            'errors': err_msgs,
        }
        if partial:
            resp_adv['warning'] = '; '.join(err_msgs)
        return jsonify(resp_adv)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()

