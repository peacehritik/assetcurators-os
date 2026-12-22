# -*- coding: utf-8 -*-
"""Blueprint mp_sync: sync/list/update family per marketplace (Afternic, SellerHub, Atom, Dynadot, Unstoppable Domains) - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
import json
from atom import AtomClient
from datetime import datetime
from registrars import RegistrarManager
from app import AFTERNIC, ATOM, CLOUDFLARE, DNS_PRESETS, SELLERHUB, UD_MARKET, _afternic_fields_from_request, _afternic_park_dns, _afternic_unpark_dns, _build_sedo_offer_url, _cloudflare_locked, _live_ns, _marketplace_txt, _mask_log_secrets, _mirror_afternic_domain, _mirror_atom_domain, _mirror_dynadot_domain, _mirror_sellerhub_domain, _mirror_unstoppable_domain, _parking_marketplace, _process_afternic_sales, _process_atom_sales, _process_sellerhub_sales, _sellerhub_dns_prep, _sellerhub_fields_from_request, _sellerhub_item_from_raw, _sellerhub_verify_status, _sync_ud_offers_to_leads, app, get_db, normalize_domain_name, notify_dns_event, row_to_dict

bp = Blueprint('mp_sync', __name__)

@bp.route('/api/sellerhub/checkout-link', methods=['POST'])
def api_sellerhub_checkout_link_alias():
    data = request.json or {}
    dom_name = normalize_domain_name(data.get('domain_name') or '')
    if not dom_name:
        return jsonify({'error': 'domain_name required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id, domain_name, buy_now_price FROM domains WHERE domain_name = ?", (dom_name,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        name = row['domain_name'].lower()
        sedo_link = _build_sedo_offer_url(name, conn=conn, check_offer_endpoint=False)
        base_price = float(data.get('base_price') or row['buy_now_price'] or 0) or None
        url = None
        vt = None
        if SELLERHUB.is_configured():
            try:
                r = SELLERHUB.create_checkout_link(name, base_price=base_price)
                url = (r or {}).get('url') if isinstance(r, dict) else None
                vt = (r or {}).get('validTill') if isinstance(r, dict) else None
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)[:200], 'sedo_partner_link': sedo_link}), 400
        return jsonify({
            'success': True,
            'domain': name,
            'url': url,
            'validTill': vt,
            'sedo_partner_link': sedo_link
        })
    finally:
        conn.close()


@bp.route('/api/afternic/status')
def api_afternic_status():
    return jsonify({'success': True, 'status': AFTERNIC.check_api_status()})


@bp.route('/api/afternic/sync', methods=['POST'])
def api_afternic_sync():
    """Read-only Afternic sync -> CRM: portfolio + 30-day stats + sales (nothing is written at Afternic)."""
    st = AFTERNIC.check_api_status()
    if st['status'] != 'ok':
        code = 400 if st['status'] in ('not_configured', 'invalid_key', 'forbidden') else 502
        return jsonify({'success': False, 'error': st.get('message', 'API Afternic unavailable'), 'status': st}), code
    conn = get_db()
    result = {'listed_count': 0, 'delisted_count': 0, 'unknown_domains': [], 'stats_domains': 0,
              'new_sales': [], 'errors': []}
    try:
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()

        # 1. Remote portfolio (read) - FAIL-CLOSED: a failed remote fetch aborts
        #    immediately with success:False and ZERO local writes (an empty or
        #    stale portfolio must never flip live listings to Inactive/Sold or
        #    drop the domains.marketplaces tokens).
        try:
            remote = AFTERNIC.list_all_domains()
        except Exception as e:
            return jsonify({'success': False, 'api_status': st,
                            'error': f'Afternic fetch failed - no local change: {str(e)[:200]}',
                            'errors': [f'fetch portfolio: {str(e)[:200]}']}), 502
        remote_names = set()
        for rd in remote:
            name = (rd.get('name') or '').lower()
            if not name:
                continue
            remote_names.add(name)
            row = cursor.execute('SELECT id FROM domains WHERE domain_name = ?', (name,)).fetchone()
            if not row:
                result['unknown_domains'].append(name)
                continue
            dom_id = row['id']
            _mirror_afternic_domain(cursor, dom_id, name, rd, now_iso)
            result['listed_count'] += 1

        # 2. Local Afternic listings absent from the API portfolio -> marked Delisted
        #    (except VENDUS domains: listing vanished = sold, marked 'Sold')
        manual = cursor.execute(
            "SELECT ml.id, ml.domain_id, d.domain_name, d.status FROM marketplace_listings ml "
            "JOIN domains d ON d.id = ml.domain_id WHERE ml.marketplace = 'Afternic'").fetchall()
        for ml in manual:
            if ml['domain_name'] in remote_names:
                continue
            disp_sold = 'Sold' if (ml['status'] or '') == 'Vendu' else 'Inactive'
            cursor.execute("UPDATE marketplace_listings SET listing_status = ? WHERE id = ?", (disp_sold, ml['id'],))
            cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (ml['domain_id'],)).fetchone()[0] or ''
            mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
            if 'afternic' in mkt:
                mkt.remove('afternic')
                cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), ml['domain_id']))
            result['delisted_count'] += 1

        conn.commit()

        # 3. 30-day stats (views/leads) for listed domains in the CRM (rate limit respected)
        #    -> VENDUS domains are excluded (no longer managed: no useless API call)
        sold_names = {r[0].lower() for r in cursor.execute(
            "SELECT domain_name FROM domains WHERE status = 'Vendu'").fetchall()}
        listed_rows = [r[0] for r in cursor.execute('SELECT domain_name FROM afternic_sync').fetchall()]
        for name in listed_rows:
            if name not in remote_names:
                continue
            if name in sold_names:
                continue
            try:
                views, leads = AFTERNIC.sum_stats(AFTERNIC.get_domain_stats(name, 30))
                cursor.execute('UPDATE afternic_sync SET views_30d = ?, leads_30d = ? WHERE domain_name = ?',
                               (views, leads, name))
                result['stats_domains'] += 1
            except Exception as e:
                result['errors'].append(f'stats {name}: {e}')

        # 4. Sales (last 90 days) -> domain_sales + Vendu + Telegram via the result
        try:
            sales_raw = AFTERNIC.get_sales(days_back=90)
            new_sales = _process_afternic_sales(conn, sales_raw, via='manual sync')
            result['new_sales'] = [{k: s.get(k) for k in ('transaction_id', 'domain_name', 'sale_type', 'price', 'sold_at', 'needs_auth')}
                                   for s in new_sales]
        except Exception as e:
            result['errors'].append(f'sales: {e}')

        conn.commit()
        return jsonify({'success': True, 'api_status': st, **result})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/afternic/list', methods=['POST'])
def api_afternic_list():
    """Creates the real Afternic listing (409 -> update). Optional: parking TXT+NS preparation."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "SOLD domain - Afternic listing/modification forbidden. "
                                     "Use 'Delist' to remove the Afternic listing."}), 400
        try:
            fields = _afternic_fields_from_request(data)
            fields['name'] = name
        except ValueError as ve:
            return jsonify({'success': False, 'error': str(ve)}), 400
        lp = fields.get('landing_page', 'SALES_TYPE')
        ist = fields.get('intake_style', 'BUYNOW')
        if lp == 'SALES_TYPE' and ist == 'BUYNOW' and fields.get('buynow_price') is None:
            return jsonify({'success': False, 'error': 'buynow_price required for a Buy It Now lander'}), 400
        now_iso = datetime.now().isoformat()
        steps = []
        mode = 'created'
        try:
            try:
                remote = AFTERNIC.create_listing(**fields)
            except RuntimeError as e:
                if '409' in str(e):
                    # Already listed on the Afternic side -> update instead of creating
                    mode = 'updated'
                    up = {k: v for k, v in fields.items() if k != 'name'}
                    remote = AFTERNIC.update_listing(name, **up) if up else AFTERNIC.get_domain(name)
                else:
                    raise
        except RuntimeError as e:
            code = 404 if '404' in str(e) else 400
            return jsonify({'success': False, 'error': str(e)}), code
        if remote is None:
            remote = AFTERNIC.get_domain(name)
        disp = _mirror_afternic_domain(cursor, domain_id, name, remote, now_iso)
        steps.append({'step': 'api_listing', 'status': 'ok',
                      'detail': f"Afternic listing {mode} — status {remote.get('listStatus') or disp}"})
        dns_report = None
        if data.get('with_parking'):
            dns_report = _afternic_park_dns(conn, domain, steps)
        conn.commit()
        _dl = None
        if any(s['status'] in ('manual', 'failed', 'warning') for s in steps):
            _dl = RegistrarManager.get_adapter(domain['registrar']).get_deep_link(name)
        notify_dns_event(f"Listing Afternic {mode} — {name}", name, steps, _dl)
        return jsonify({'success': True, 'mode': mode, 'list_status': remote.get('listStatus'),
                        'listing_display': disp, 'remote': remote, 'steps': steps, 'dns_prep': dns_report,
                        'deep_link': _dl,
                        'message': f'{name} {"updated" if mode == "updated" else "listed"} on Afternic'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/afternic/update', methods=['POST'])
def api_afternic_update():
    """Updates the real Afternic listing (PATCH - omitted fields do not change)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "SOLD domain - Afternic modification forbidden. "
                                     "Use 'Delist' to remove the Afternic listing."}), 400
        try:
            fields = _afternic_fields_from_request(data)
        except ValueError as ve:
            return jsonify({'success': False, 'error': str(ve)}), 400
        if not fields:
            return jsonify({'success': False, 'error': 'No field to update'}), 400
        now_iso = datetime.now().isoformat()
        try:
            remote = AFTERNIC.update_listing(name, **fields)
        except RuntimeError as e:
            code = 404 if '404' in str(e) else 400
            msg = str(e) + (" - the domain is not listed on Afternic (use 'List')" if '404' in str(e) else '')
            return jsonify({'success': False, 'error': msg}), code
        if remote is None:  # 204 No Content -> reload (recommended by the docs)
            remote = AFTERNIC.get_domain(name)
        disp = _mirror_afternic_domain(cursor, domain_id, name, remote, now_iso)
        conn.commit()
        return jsonify({'success': True, 'list_status': remote.get('listStatus'), 'listing_display': disp,
                        'remote': remote, 'message': f'{name} updated on Afternic'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/afternic/unlist', methods=['POST'])
def api_afternic_unlist():
    """Deletes the real Afternic listing (Lander-First / Delete-Second when on Afternic NS/lander)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    force = data.get('force') in (True, 1, '1', 'true')
    with_unparking = bool(data.get('with_unparking'))
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        steps = []
        cur_ns = [n.strip().lower().rstrip('.') for n in (domain.get('current_nameservers') or '').split(',') if n.strip()]
        on_afternic_ns = any(
            h == 'afternic.com' or h.endswith('.afternic.com') or h == 'dan.com' or h.endswith('.dan.com')
            for h in cur_ns
        )
        is_afternic_lander = str(domain.get('sales_lander') or '').strip().lower() == 'afternic'
        needs_lander_first = on_afternic_ns or is_afternic_lander

        # Lander-First: unpark/restore NS before deleting the Afternic listing
        if needs_lander_first or with_unparking:
            unpark_exc = False
            try:
                _afternic_unpark_dns(conn, domain, steps)
            except Exception as ue:
                unpark_exc = True
                steps.append({
                    'step': 'restore_base_ns',
                    'status': 'failed',
                    'detail': _mask_log_secrets(str(ue))[:200],
                })
            unpark_failed = unpark_exc or any(
                s.get('step') != 'txt_removed' and s.get('status') in ('failed', 'error', 'manual')
                for s in steps
            )
            if on_afternic_ns and not unpark_failed:
                ns_ok = any(
                    ('ns' in str(s.get('step') or '') or 'restore' in str(s.get('step') or ''))
                    and s.get('status') == 'ok'
                    for s in steps
                )
                if not ns_ok:
                    fresh = cursor.execute(
                        "SELECT current_nameservers FROM domains WHERE id = ?", (domain_id,)
                    ).fetchone()
                    fresh_ns = [
                        n.strip().lower().rstrip('.')
                        for n in ((fresh['current_nameservers'] if fresh else '') or '').split(',')
                        if n.strip()
                    ]
                    if any(
                        h == 'afternic.com' or h.endswith('.afternic.com') or h == 'dan.com' or h.endswith('.dan.com')
                        for h in fresh_ns
                    ):
                        unpark_failed = True
            if needs_lander_first and unpark_failed and not force:
                return jsonify({
                    'success': False,
                    'status': 409,
                    'code': 'lander_first_unpark_failed',
                    'error': (
                        f'Conflict (Lander-First): {name} still points to Afternic lander/nameservers '
                        'and unparking failed. Switch the sales lander or restore base nameservers first '
                        '(or pass force=true to override).'
                    ),
                    'steps': steps,
                }), 409

        # Delete-Second: remove the Afternic listing after unparking succeeded (or force=True)
        try:
            AFTERNIC.delete_listing(name)
        except RuntimeError as e:
            if '404' in str(e):
                steps.append({'step': 'api_unlist', 'status': 'skipped',
                              'detail': 'Already absent from the Afternic portfolio'})
            else:
                code = 422 if '422' in str(e) else 400
                return jsonify({'success': False, 'error': _mask_log_secrets(str(e)), 'steps': steps}), code
        else:
            steps.append({'step': 'api_unlist', 'status': 'ok', 'detail': 'Afternic listing removed'})
        # Local: mirror removed, listing set Inactive, marketplaces column cleaned
        cursor.execute("DELETE FROM afternic_sync WHERE domain_name = ?", (name,))
        cursor.execute("UPDATE marketplace_listings SET listing_status = 'Inactive' "
                       "WHERE domain_id = ? AND marketplace = 'Afternic'", (domain_id,))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (domain_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        if 'afternic' in mkt:
            mkt.remove('afternic')
            cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), domain_id))
        if is_afternic_lander:
            cursor.execute("UPDATE domains SET sales_lander = '', landing_page_url = '' WHERE id = ?", (domain_id,))
        conn.commit()
        _dl = None
        if any(s['status'] in ('manual', 'failed', 'warning') for s in steps):
            _dl = RegistrarManager.get_adapter(domain['registrar']).get_deep_link(name)
        notify_dns_event(f"Delisted Afternic - {name}", name, steps, _dl)
        return jsonify({'success': True, 'steps': steps, 'deep_link': _dl,
                        'message': f'{name} delisted from Afternic'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/afternic/verify', methods=['POST'])
def api_afternic_verify():
    """On-demand re-verification (READ-ONLY):
    - If the domain is on Cloudflare: verify the Afternic TXT is present on Cloudflare (NS locked).
    - Otherwise: verify parking NS + TXT at the registrar + status of the Afternic listing."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        _, is_on_cf = _cloudflare_locked(cursor, domain_id)
        adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
        steps = []
        preset_ns = DNS_PRESETS['afternic']['nameservers']
        report = {'ns': {'current': [], 'parking': preset_ns, 'on_parking': None},
                  'txt': {'host': None, 'value': None, 'present': None},
                  'listing': {'status': None, 'ft_status': None, 'verified': False},
                  'manual_actions': []}

        if is_on_cf:
            cur_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
            report['ns']['current'] = cur_ns
            report['ns']['on_parking'] = True
            steps.append({'step': 'ns_check', 'status': 'ok',
                          'detail': f'Domain on Cloudflare (NS locked: {", ".join(cur_ns)})'})
        else:
            cur_ns, api_status = _live_ns(domain, adapter)
            api_ok = api_status.get('status') == 'ok'
            report['ns']['current'] = cur_ns
            if cur_ns:
                report['ns']['on_parking'] = _parking_marketplace(cur_ns) == 'afternic'
                if report['ns']['on_parking']:
                    steps.append({'step': 'ns_check', 'status': 'ok',
                                  'detail': f'NS on the Afternic parking: {", ".join(cur_ns)}'})
                else:
                    steps.append({'step': 'ns_check', 'status': 'manual',
                                  'detail': f'NS ({", ".join(cur_ns)}) different from the Afternic parking'})
                    report['manual_actions'].append(f'Set the Afternic parking NS: {", ".join(preset_ns)} (registrar console).')
            else:
                steps.append({'step': 'ns_check', 'status': 'manual',
                              'detail': f"Current NS unreadable ({api_status.get('message', 'API unavailable')})"})
                report['manual_actions'].append(f'Check in the registrar console that the NS are: {", ".join(preset_ns)}.')

        txt = _marketplace_txt('afternic')
        if txt:
            report['txt']['host'] = txt['host']
            report['txt']['value'] = txt['value']
            if is_on_cf and CLOUDFLARE.is_configured():
                try:
                    report['txt']['present'] = CLOUDFLARE.has_txt_record(name, txt['host'], txt['value'])
                    steps.append({'step': 'txt_check', 'status': 'ok' if report['txt']['present'] else 'manual',
                                  'detail': f"TXT Cloudflare {txt['host']} " + ("in place" if report['txt']['present']
                                  else f"not found on Cloudflare: TXT {txt['host']} = \"{txt['value']}\"")})
                    if not report['txt']['present']:
                        report['manual_actions'].append(f'Add on Cloudflare: TXT {txt["host"]} = "{txt["value"]}"')
                except Exception as e:
                    steps.append({'step': 'txt_check', 'status': 'warning',
                                  'detail': f"Cloudflare read impossible: {str(e)[:120]}"})
            elif not is_on_cf and api_status.get('status') == 'ok' and hasattr(adapter, 'list_dns_records'):
                try:
                    recs = adapter.list_dns_records(name).get('records') or []
                    report['txt']['present'] = any(
                        str(r.get('type', '')).upper() == 'TXT'
                        and str(r.get('value') or r.get('content') or r.get('data') or '') == str(txt['value'])
                        for r in recs if isinstance(r, dict))
                    steps.append({'step': 'txt_check', 'status': 'ok' if report['txt']['present'] else 'manual',
                                  'detail': f"TXT {txt['host']} " + ("in place" if report['txt']['present']
                                  else f"not found - to add manually: TXT {txt['host']} = \"{txt['value']}\"")})
                    if not report['txt']['present']:
                        report['manual_actions'].append(f'Add manually: TXT {txt["host"]} = "{txt["value"]}" (registrar console).')
                except Exception as e:
                    steps.append({'step': 'txt_check', 'status': 'warning',
                                  'detail': f"Record read impossible: {str(e)[:120]}"})
            else:
                steps.append({'step': 'txt_check', 'status': 'manual',
                              'detail': f"TXT not verifiable via API - check manually: TXT {txt['host']} = {txt['value'][:60]}"})
                report['manual_actions'].append(f'Verify manually: TXT {txt["host"]} = "{txt["value"]}"')
        try:
            remote = AFTERNIC.get_domain(name)
            ls = (remote.get('listStatus') or '').upper()
            fts = (remote.get('fastTransferStatus') or '').upper()
            report['listing'] = {'status': ls or None, 'ft_status': fts or None, 'verified': ls == 'ACTIVE'}
            steps.append({'step': 'listing_status', 'status': 'ok' if ls == 'ACTIVE' else 'warning',
                          'detail': f"Listing status: {ls or '?'}"
                                    + (f' (FastTransfer: {fts})' if fts else '')
                                    + ('' if ls == 'ACTIVE' else ' - not ACTIVE yet')})
        except RuntimeError:
            report['manual_actions'].append("Domain absent from Afternic - list it via Lister on Afternic.")
        verified = report['listing']['verified']
        if report['listing']['status'] is None:
            msg = f'{name}: absent from Afternic - to list or to verify manually'
        elif verified and report['ns']['on_parking'] and report['txt']['present'] in (True, None):
            msg = f'{name}: Afternic configuration complete (listing ACTIVE + TXT verified)'
        else:
            msg = f'{name}: listing = {report["listing"]["status"]} - checks below'
        return jsonify({'success': True, 'domain': name, 'verified': verified,
                        'list_status': report['listing']['status'], 'ft_status': report['listing']['ft_status'],
                        'dns_prep': report, 'steps': steps, 'manual_actions': report['manual_actions'],
                        'deep_link': (RegistrarManager.get_adapter(domain.get('registrar') or '').get_deep_link(name)
                                      if report['manual_actions'] and not is_on_cf else None),
                        'message': msg})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/sellerhub/status')
def api_sellerhub_status():
    return jsonify({'success': True, 'status': SELLERHUB.check_api_status()})


@bp.route('/api/sellerhub/sync', methods=['POST'])
def api_sellerhub_sync():
    """Read-only SellerHub sync -> CRM: listings + sales (nothing is written at Spaceship).

    NB: the SellerHub API does not expose per-domain views/leads stats (unlike Afternic)."""
    st = SELLERHUB.check_api_status()
    if st['status'] != 'ok':
        code = 400 if st['status'] in ('not_configured', 'invalid_key', 'forbidden') else 502
        return jsonify({'success': False, 'error': st.get('message', 'API SellerHub unavailable'), 'status': st}), code
    conn = get_db()
    result = {'listed_count': 0, 'delisted_count': 0, 'unknown_domains': [], 'new_sales': [], 'errors': []}
    try:
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()

        # 1. Remote portfolio (read, pagination take=100) - FAIL-CLOSED: a
        #    failed remote fetch aborts immediately with success:False and ZERO
        #    local writes (a stale portfolio must never flip live listings to
        #    Inactive/Sold or drop the domains.marketplaces tokens).
        try:
            remote = SELLERHUB.list_all_listings()
        except Exception as e:
            return jsonify({'success': False, 'api_status': st,
                            'error': f'SellerHub fetch failed - no local change: {str(e)[:200]}',
                            'errors': [f'fetch portfolio: {str(e)[:200]}']}), 502
        remote_names = set()
        for item in remote:
            name = (item.get('domain_name') or '').lower()
            if not name:
                continue
            remote_names.add(name)
            row = cursor.execute('SELECT id FROM domains WHERE domain_name = ?', (name,)).fetchone()
            if not row:
                result['unknown_domains'].append(name)
                continue
            _mirror_sellerhub_domain(cursor, row['id'], name, item, now_iso)
            result['listed_count'] += 1

        # 2. Local Spaceship listings absent from the API portfolio -> marked Delisted
        #    (except VENDUS domains: listing vanished = sold, marked 'Sold')
        manual = cursor.execute(
            "SELECT ml.id, ml.domain_id, d.domain_name, d.status FROM marketplace_listings ml "
            "JOIN domains d ON d.id = ml.domain_id WHERE ml.marketplace = 'Spaceship'").fetchall()
        for ml in manual:
            if ml['domain_name'] in remote_names:
                continue
            disp_sold = 'Sold' if (ml['status'] or '') == 'Vendu' else 'Inactive'
            cursor.execute("UPDATE marketplace_listings SET listing_status = ? WHERE id = ?", (disp_sold, ml['id'],))
            cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (ml['domain_id'],)).fetchone()[0] or ''
            mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
            if 'spaceship' in mkt:
                mkt.remove('spaceship')
                cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), ml['domain_id']))
            result['delisted_count'] += 1

        conn.commit()

        # 3. Sales (last 90 days) -> domain_sales + Vendu
        try:
            sales_raw = SELLERHUB.list_sold(days_back=90)
            new_sales = _process_sellerhub_sales(conn, sales_raw, via='manual sync')
            result['new_sales'] = [{k: s.get(k) for k in ('sale_key', 'domain_name', 'sale_price', 'payout', 'source', 'sold_at')}
                                   for s in new_sales]
        except Exception as e:
            result['errors'].append(f'sales: {e}')

        conn.commit()
        return jsonify({'success': True, 'api_status': st, **result})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/atom/status')
def api_atom_status():
    return jsonify({'success': True, 'status': ATOM.check_api_status()})


@bp.route('/api/dynadot/sync-marketplace', methods=['POST'])
@bp.route('/api/dynadot/sync', methods=['POST'])
def api_dynadot_sync_marketplace():
    """Read-only Dynadot sync (native API3 + open marketplace / Other Registrar v2) -> CRM.

    Merges native Dynadot domains (isForSale == 'yes' via API3 list_domain) and external
    Other-Registrar listings (REST v2), preserving active native listings when syncing."""
    from registrars import DynadotAdapter
    adapter = DynadotAdapter()
    if not adapter.is_configured():
        return jsonify({'success': False, 'error': 'Dynadot is not configured in .env'}), 400
    v2_state = {}
    v2_err = None
    try:
        lst = adapter.get_other_registrar_listings()
        if lst.get('success'):
            v2_state = {d['domain_name']: d for d in lst.get('domains', [])}
        else:
            v2_err = lst.get('error', 'Fetch Dynadot v2 failed')
    except Exception as e:
        v2_err = f'Fetch Dynadot v2 failed: {str(e)[:200]}'

    native_state = {}
    native_err = None
    try:
        native_state = adapter.get_native_for_sale_listings()
    except Exception as e:
        native_err = f'Fetch Dynadot API3 native failed: {str(e)[:200]}'

    if v2_err and native_err:
        return jsonify({'success': False, 'error': f'{v2_err}; {native_err}'}), 502

    combined_state = dict(v2_state)
    for dom_k, nat_st in (native_state or {}).items():
        if dom_k not in combined_state:
            combined_state[dom_k] = dict(nat_st)

    conn = get_db()
    cursor = conn.cursor()
    result = {'listed_count': 0, 'non_liste_count': 0, 'dynadot_total': len(combined_state),
              'unknown_domains': [], 'errors': []}
    if v2_err:
        result['errors'].append(v2_err)
    if native_err:
        result['errors'].append(native_err)
    try:
        doms = cursor.execute("SELECT id, domain_name, buy_now_price FROM domains").fetchall()
        for row in doms:
            name = (row['domain_name'] or '').lower()
            state = combined_state.pop(name, None)
            if state is not None and state.get('native') and not state.get('price'):
                prev = cursor.execute(
                    "SELECT price FROM dynadot_sync WHERE lower(domain_name) = ?", (name,)
                ).fetchone()
                fallback_p = (prev['price'] if prev and prev['price'] else None) or row['buy_now_price'] or 0
                if fallback_p:
                    state['price'] = str(fallback_p)
            res = _mirror_dynadot_domain(cursor, row['id'], name, state)
            if res == 'listed':
                result['listed_count'] += 1
            else:
                result['non_liste_count'] += 1
        result['unknown_domains'] = sorted(combined_state.keys())
        conn.commit()
        result['success'] = True
        result['message'] = (f"Sync Dynadot OK: {result['listed_count']} listed, "
                             f"{result['non_liste_count']} not listed on {len(doms)} CRM domain(s)")
        return jsonify(result)
    except Exception as e:
        conn.rollback()
        result['success'] = False
        result['error'] = str(e)[:300]
        return jsonify(result), 500
    finally:
        conn.close()


@bp.route('/api/ud/sync-marketplace', methods=['POST'])
@bp.route('/api/ud/sync', methods=['POST'])
def api_ud_sync_marketplace():
    """Read-only Unstoppable sync (User API) -> CRM: UD account listings
    (batch ud_domain_get in groups of 50 CRM domains) -> ud_sync mirror +
    marketplace_listings (UD) + marketplaces column. Nothing is written at UD."""
    if not UD_MARKET.is_configured():
        return jsonify({'success': False, 'error': 'UNSTOPPABLE_API_KEY missing (ud_ key: Account Settings > Advanced > MCP API Key)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        doms = cursor.execute("SELECT id, domain_name FROM domains").fetchall()
        names = [(r['domain_name'] or '').strip().lower() for r in doms
                 if (r['domain_name'] or '').strip()]
        try:
            state = UD_MARKET.batch_get_domain_listings(names)
        except Exception as e:
            return jsonify({'success': False, 'error': f'Fetch Unstoppable User API failed: {str(e)[:200]}'}), 502
        # The read API (ud_domain_get) only covers the UD account portfolio:
        # external (no-transfer) listings are invisible to it. Mirrors recorded
        # by the CRM for such listings (raw source external_flow /
        # external_verified) must survive the sync instead of being wiped as
        # "not listed" - the only UD-side ways to drop them are the explicit
        # cancel endpoint or the cascade delist.
        external_names = set()
        try:
            for r in cursor.execute(
                    "SELECT domain_name, raw_json FROM ud_sync "
                    "WHERE listing_status IN ('pending_external', 'external')"):
                try:
                    _raw = json.loads(r['raw_json'] or '{}')
                except Exception:
                    _raw = {}
                if _raw.get('source') in ('external_flow', 'external_verified'):
                    external_names.add((r['domain_name'] or '').strip().lower())
        except Exception:
            external_names = set()
        listed_c = non_c = ext_c = 0
        for row in doms:
            name = (row['domain_name'] or '').lower()
            if state.get(name) is None and name in external_names:
                # External listing: invisible to the read API, keep the mirror.
                ext_c += 1
                continue
            res = _mirror_unstoppable_domain(cursor, row['id'], name, state.get(name))
            if res == 'listed':
                listed_c += 1
            else:
                non_c += 1
        conn.commit()
        # Idempotent sync of UD offers (read-only at UD, never a fatal failure).
        offers_res = _sync_ud_offers_to_leads(conn, UD_MARKET)
        conn.commit()
        return jsonify({'success': True, 'listed_count': listed_c, 'non_liste_count': non_c,
                        'external_kept': ext_c,
                        'ud_total': len(names),
                        'offers_synced': offers_res.get('offers_synced', 0),
                        'offers_total': offers_res.get('offers_total', 0),
                        'offers_error': offers_res.get('error'),
                        'message': f"Sync Unstoppable OK: {listed_c} listed, "
                                   f"{non_c} not listed on {len(doms)} CRM domain(s), "
                                   f"{ext_c} external mirror(s) kept, "
                                   f"{offers_res.get('offers_synced', 0)} new offer(s)"})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)[:300]}), 500
    finally:
        conn.close()


@bp.route('/api/ud/sync-offers', methods=['POST'])
def api_ud_sync_offers():
    """Idempotent sync of received Unstoppable offers (ud_offers_list, read-only
    at UD) to the leads table (source='unstoppable'). No write at UD."""
    if not UD_MARKET.is_configured():
        return jsonify({'success': False, 'error': 'UNSTOPPABLE_API_KEY missing (ud_ key: Account Settings > Advanced > MCP API Key)'}), 400
    conn = get_db()
    try:
        res = _sync_ud_offers_to_leads(conn, UD_MARKET)
        conn.commit()
        return jsonify({'success': True, 'offers_synced': res.get('offers_synced', 0),
                        'offers_total': res.get('offers_total', 0), 'error': res.get('error')})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': _mask_log_secrets(str(e)[:300])}), 500
    finally:
        conn.close()


@bp.route('/api/atom/sync', methods=['POST'])
def api_atom_sync():
    """Read-only Atom sync -> CRM: listed portfolio + sales (nothing is written at Atom)."""
    st = ATOM.check_api_status()
    if st['status'] != 'ok':
        code = 400 if st['status'] in ('not_configured', 'invalid_key') else 502
        return jsonify({'success': False, 'error': st.get('message', 'API Atom unavailable'), 'status': st}), code
    conn = get_db()
    result = {'listed_count': 0, 'delisted_count': 0, 'unknown_domains': [], 'new_sales': [], 'errors': []}
    try:
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        # Remote portfolio (read) - FAIL-CLOSED: a failed remote fetch aborts
        # immediately with success:False and ZERO local writes (a stale
        # portfolio must never flip live listings to Inactive/Sold or drop
        # the domains.marketplaces tokens).
        try:
            remote = ATOM.list_all_domains()
        except Exception as e:
            return jsonify({'success': False, 'api_status': st,
                            'error': f'Atom fetch failed - no local change: {str(e)[:200]}',
                            'errors': [f'fetch portfolio: {str(e)[:200]}']}), 502
        remote_names = set()
        for rd in remote:
            name = (rd.get('domain_name') or '').lower()
            if not name:
                continue
            remote_names.add(name)
            row = cursor.execute('SELECT id FROM domains WHERE domain_name = ?', (name,)).fetchone()
            if not row:
                result['unknown_domains'].append(name)
                continue
            _mirror_atom_domain(cursor, row['id'], name, rd, now_iso)
            result['listed_count'] += 1
        # Local Atom listings absent from the remote portfolio -> marked delisted
        manual = cursor.execute(
            "SELECT ml.id, ml.domain_id, d.domain_name, d.status FROM marketplace_listings ml "
            "JOIN domains d ON d.id = ml.domain_id WHERE ml.marketplace = 'Atom'").fetchall()
        for ml in manual:
            if ml['domain_name'] in remote_names:
                continue
            disp_sold = 'Sold' if (ml['status'] or '') == 'Vendu' else 'Inactive'
            cursor.execute("UPDATE marketplace_listings SET listing_status = ? WHERE id = ?", (disp_sold, ml['id']))
            cursor.execute("DELETE FROM atom_sync WHERE lower(domain_name) = ?", (ml['domain_name'].lower(),))
            cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (ml['domain_id'],)).fetchone()[0] or ''
            mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
            if 'atom' in mkt:
                mkt.remove('atom')
                cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), ml['domain_id']))
            result['delisted_count'] += 1
        # Purge any orphaned/ghost rows in atom_sync absent from Atom remote portfolio
        for arow in cursor.execute("SELECT domain_name FROM atom_sync").fetchall():
            aname = (arow['domain_name'] or '').strip().lower()
            if aname and aname not in remote_names:
                cursor.execute("DELETE FROM atom_sync WHERE lower(domain_name) = ?", (aname,))
        conn.commit()
        # Sales (full history - deduplicated) -> domain_sales + Vendu + Telegram
        try:
            sales_raw = ATOM.get_sales()
            new_sales = _process_atom_sales(conn, sales_raw, via='manual sync')
            result['new_sales'] = [{k: s.get(k) for k in ('sale_key', 'domain_name', 'sale_type', 'price', 'sold_at')}
                                   for s in new_sales]
        except Exception as e:
            result['errors'].append(f'sales: {e}')
        conn.commit()
        return jsonify({'success': True, 'api_status': st, **result})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/atom/list', methods=['POST'])
def api_atom_list():
    """Creates the real Atom listing (GET /add-domain). Standard = immediate live, Premium = coin + review."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "Domain SOLD - Atom listing forbidden. Use 'Delist' to remove a remaining listing."}), 400
        if not ATOM.is_configured():
            return jsonify({'success': False,
                            'error': 'ATOM_API_KEY / ATOM_USER_ID missing in .env'}), 400
        try:
            price = float(data.get('price'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'price (USD) required'}), 400
        if price <= 0:
            return jsonify({'success': False, 'error': 'price must be > 0'}), 400
        ltype = (data.get('listing_type') or 'standard').strip().lower()
        if ltype not in AtomClient.LISTING_TYPES:
            return jsonify({'success': False, 'error': f'invalid listing_type: {ltype} (standard | premium | geo)'}), 400
        try:
            res = ATOM.add_domain(name, price, ltype)
        except (RuntimeError, ValueError) as e:
            msg = str(e)
            if 'already' in msg.lower() or 'exist' in msg.lower():
                return jsonify({'success': False, 'already_listed': True,
                                'error': 'Already listed on Atom - use Price to update.'}), 409
            return jsonify({'success': False, 'error': msg}), 400
        now_iso = datetime.now().isoformat()
        rd = {'domain_name': name, 'status': 'Submitted', 'full_price': price,
              'selling_price': price, 'listing_type': ltype}
        try:
            rd = ATOM.get_domain_details(name) or rd
        except Exception:
            pass
        disp = _mirror_atom_domain(cursor, domain_id, name, rd, now_iso)
        conn.commit()
        notify_dns_event(f"Listing Atom {ltype} — {name}", name,
                         [{'step': 'api_listing', 'status': 'ok',
                           'detail': str((res or {}).get('message', 'ok'))}])
        return jsonify({'success': True, 'message': (res or {}).get('message'),
                        'list_status': disp,
                        'message_detail': f'{name} listed on Atom ({ltype}, {price} $)'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/atom/update', methods=['POST'])
def api_atom_update():
    """Updates the selling price of the Atom listing (GET /update-selling-price)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "Domain SOLD - Atom modification forbidden. Use 'Delist'."}), 400
        if not ATOM.is_configured():
            return jsonify({'success': False,
                            'error': 'ATOM_API_KEY / ATOM_USER_ID missing in .env'}), 400
        try:
            price = float(data.get('price'))
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'price (USD) required'}), 400
        if price <= 0:
            return jsonify({'success': False, 'error': 'price must be > 0'}), 400
        try:
            res = ATOM.update_selling_price(name, price)
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        try:
            rd = ATOM.get_domain_details(name)
            disp = _mirror_atom_domain(cursor, domain_id, name, rd, datetime.now().isoformat())
        except Exception:
            disp = 'Active'
        conn.commit()
        return jsonify({'success': True, 'message': (res or {}).get('message'), 'list_status': disp,
                        'message_detail': f'Atom price updated: {name} = {price} $'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/atom/unlist', methods=['POST'])
def api_atom_unlist():
    """Removes the Atom listing (GET /remove-domain) - Standard only.
    Premium: refused (30-day manual removal notice required on the Atom dashboard)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if not ATOM.is_configured():
            return jsonify({'success': False,
                            'error': 'ATOM_API_KEY / ATOM_USER_ID missing in .env'}), 400
        row = cursor.execute('SELECT listing_type FROM atom_sync WHERE domain_name = ?', (name,)).fetchone()
        ltype = (row['listing_type'] if row else '') or ''
        if 'premium' in ltype.lower():
            return jsonify({'success': False,
                            'error': 'Premium listing - API deletion not possible (30-day manual removal notice '
                                     "required on the Atom dashboard). Contact support@atom.com."}), 400
        res = None
        try:
            res = ATOM.remove_domain(name)
        except RuntimeError as e:
            msg = str(e)
            if '404' in msg or 'not found' in msg.lower() or 'no listing' in msg.lower():
                # No longer listed on the Atom side -> local cleanup only
                res = None
            else:
                return jsonify({'success': False, 'error': msg}), 400
        cursor.execute("DELETE FROM atom_sync WHERE lower(domain_name) = ?", (name,))
        cursor.execute("UPDATE marketplace_listings SET listing_status = 'Inactive' "
                       "WHERE domain_id = ? AND marketplace = 'Atom'", (domain_id,))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (domain_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        mkt.discard('atom')
        cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), domain_id))
        conn.commit()
        return jsonify({'success': True, 'message': (res or {}).get('message') if res else 'Listing already absent',
                        'message_detail': f'{name} delisted from Atom (or already absent)'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/atom/verify', methods=['POST'])
def api_atom_verify():
    """Triggers the DNS verification on the Atom side (GET /verify-dns) - read-only."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT domain_name FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if not ATOM.is_configured():
            return jsonify({'success': False,
                            'error': 'ATOM_API_KEY / ATOM_USER_ID missing in .env'}), 400
        try:
            res = ATOM.verify_dns(d['domain_name'].lower())
        except RuntimeError as e:
            return jsonify({'success': False, 'error': str(e)}), 400
        return jsonify({'success': True, 'result': res})
    finally:
        conn.close()


@bp.route('/api/sellerhub/list', methods=['POST'])
def api_sellerhub_list():
    """Creates the real SellerHub listing (409 -> update). Status 'verifying' -> ownership TXT."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "SOLD domain - SellerHub listing/modification forbidden. "
                                     "Use 'Delist' to remove the SellerHub listing."}), 400
        try:
            fields = _sellerhub_fields_from_request(data)
        except ValueError as ve:
            return jsonify({'success': False, 'error': str(ve)}), 400
        if fields.get('bin_price') is None:
            return jsonify({'success': False, 'error': 'buynow_price required to list on SellerHub (Buy It Now)'}), 400
        now_iso = datetime.now().isoformat()
        steps = []
        mode = 'created'
        bin_price = fields['bin_price']
        min_price = fields.get('min_price')
        try:
            try:
                remote_raw = SELLERHUB.create_listing(name, bin_price=bin_price, min_price=min_price,
                                                       description=fields.get('description'),
                                                       display_name=fields.get('display_name'))
            except RuntimeError as e:
                if '409' in str(e):
                    # Already listed on the Spaceship side -> update instead of creating
                    mode = 'updated'
                    remote_raw = SELLERHUB.update_listing(name, bin_price=bin_price, min_price=min_price,
                                                           description=fields.get('description'),
                                                           display_name=fields.get('display_name'))
                else:
                    raise
        except RuntimeError as e:
            code = 404 if '404' in str(e) else 400
            return jsonify({'success': False, 'error': str(e)}), code
        item = _sellerhub_item_from_raw(name, remote_raw, bin_price, min_price)
        if isinstance(remote_raw, dict) and not (remote_raw.get('name') or remote_raw.get('unicodeName')):
            try:
                item = SELLERHUB.get_listing(name)
            except RuntimeError:
                pass  # keep the synthetic fallback
        disp = _mirror_sellerhub_domain(cursor, domain_id, name, item, now_iso)
        steps.append({'step': 'listing', 'status': 'ok',
                      'detail': f"SellerHub listing {mode} — status {item.get('status') or disp}"})
        dns_report = None
        if data.get('with_dns_prep', True):
            dns_report = _sellerhub_dns_prep(conn, domain, steps)
            # Re-mirror with the fresh status (verified or not yet)
            try:
                item2 = SELLERHUB.get_listing(name)
                if item2 and item2.get('status'):
                    disp = _mirror_sellerhub_domain(cursor, domain_id, name, item2, datetime.now().isoformat())
                    item = item2
            except RuntimeError:
                pass
        conn.commit()
        _dl = None
        if any(s['status'] in ('manual', 'failed', 'warning') for s in steps):
            _dl = 'https://www.spaceship.com/application/domains/' + name
        notify_dns_event(f"Listing SellerHub {mode} — {name}", name, steps, _dl)
        return jsonify({'success': True, 'mode': mode, 'status': item.get('status'),
                        'listing_display': disp, 'remote': item.get('raw'), 'steps': steps,
                        'dns_prep': dns_report, 'deep_link': _dl,
                        'message': f'{name} {"updated" if mode == "updated" else "listed"} on SellerHub'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/sellerhub/update', methods=['POST'])
def api_sellerhub_update():
    """Updates the real SellerHub listing (PATCH - omitted fields do not change)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        if (domain.get('status') or '') == 'Vendu':
            return jsonify({'success': False,
                            'error': "SOLD domain - SellerHub modification forbidden. "
                                     "Use 'Delist' to remove the SellerHub listing."}), 400
        try:
            fields = _sellerhub_fields_from_request(data)
        except ValueError as ve:
            return jsonify({'success': False, 'error': str(ve)}), 400
        if not fields:
            return jsonify({'success': False,
                            'error': 'No field to update (buynow_price, min_offer, description, display_name)'}), 400
        now_iso = datetime.now().isoformat()
        try:
            remote_raw = SELLERHUB.update_listing(name, **fields)
        except RuntimeError as e:
            code = 404 if '404' in str(e) else 400
            msg = str(e) + (" - the domain is not listed on SellerHub (use 'List')" if '404' in str(e) else '')
            return jsonify({'success': False, 'error': msg}), code
        item = _sellerhub_item_from_raw(name, remote_raw, fields.get('bin_price'), fields.get('min_price'))
        try:
            fetched = SELLERHUB.get_listing(name)
            if fetched:
                item = fetched
        except RuntimeError:
            pass  # PATCH response already usable
        disp = _mirror_sellerhub_domain(cursor, domain_id, name, item, now_iso)
        conn.commit()
        return jsonify({'success': True, 'status': item.get('status'), 'listing_display': disp,
                        'remote': item.get('raw'),
                        'message': f'{name} updated on SellerHub'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/sellerhub/unlist', methods=['POST'])
def api_sellerhub_unlist():
    """Deletes the real SellerHub listing (still allowed on a sold domain - the sale is already processed)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        steps = []
        try:
            SELLERHUB.delete_listing(name)
        except RuntimeError as e:
            if '404' in str(e):
                steps.append({'step': 'listing_removed', 'status': 'skipped',
                              'detail': 'Already absent from SellerHub'})
            else:
                code = 422 if '422' in str(e) else 400
                return jsonify({'success': False, 'error': str(e), 'steps': steps}), code
        else:
            steps.append({'step': 'listing_removed', 'status': 'ok', 'detail': 'SellerHub listing removed'})
        # Local: mirror removed, listing set Inactive, marketplaces column cleaned
        cursor.execute("DELETE FROM sellerhub_sync WHERE domain_name = ?", (name,))
        cursor.execute("UPDATE marketplace_listings SET listing_status = 'Inactive' "
                       "WHERE domain_id = ? AND marketplace = 'Spaceship'", (domain_id,))
        cur_mkt = cursor.execute('SELECT marketplaces FROM domains WHERE id = ?', (domain_id,)).fetchone()[0] or ''
        mkt = set(m.strip() for m in cur_mkt.split(',') if m.strip())
        if 'spaceship' in mkt:
            mkt.remove('spaceship')
            cursor.execute('UPDATE domains SET marketplaces = ? WHERE id = ?', (','.join(sorted(mkt)), domain_id))
        conn.commit()
        notify_dns_event(f"Delisted SellerHub — {name}", name, steps,
                         'https://www.spaceship.com/application/domains/' + name)
        return jsonify({'success': True, 'steps': steps,
                        'message': f'{name} delisted from SellerHub'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/sellerhub/verify', methods=['POST'])
def api_sellerhub_verify():
    """On-demand re-verification (READ-ONLY): NS in default position? TXT in place?
    Listing verified or not yet? - 'always sync to know where we stand'."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        name = domain['domain_name'].lower()
        steps = []
        report = _sellerhub_verify_status(conn, domain, steps)
        verified = report['listing']['verified']
        if verified:
            msg = f'{name}: listing VERIFIED on SellerHub ✅'
        elif report['listing']['status'] == 'verifying':
            msg = f'{name}: listing verification in progress ⏳ (NS + TXT checked below)'
        elif report['listing']['status'] is None:
            msg = f'{name}: absent from SellerHub — to list or verify manually'
        else:
            msg = f'{name}: listing status = {report["listing"]["status"]}'
        return jsonify({'success': True, 'domain': name, 'verified': verified,
                        'listing_status': report['listing']['status'],
                        'dns_prep': report, 'steps': steps,
                        'manual_actions': report['manual_actions'],
                        'deep_link': 'https://www.spaceship.com/application/domains/' + name,
                        'message': msg})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()

