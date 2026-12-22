# -*- coding: utf-8 -*-
"""Blueprint marketplaces: central hub, park/unpark, fix price drift, Sedo, omni-list, market sales - hub routes moved from app.py (verbatim bodies)."""

from flask import Response, jsonify, request
from flask import Blueprint
from afternic import _to_usd
from datetime import date
from registrars import RegistrarManager, UnstoppableOutsideAccountError
from sedo import SedoClient
import re
from app import AFTERNIC, ATOM, CLOUDFLARE, DNS_PRESETS, HUB_DYNADOT, MARKETPLACE_DISPLAY, MARKETPLACE_KEYS, MARKET_PLATFORMS, MARKET_SOURCES, SEDO, SELLERHUB, UD_MARKET, _build_sedo_offer_url, _cloudflare_locked, _get_financial_defaults, _get_sedo_campaign_id, _hub_active_base, _hub_response, _hub_row, _job_start, _JobRejectedError, _job_rejected_response, _live_ns, _marketplace_txt, _mirror_dynadot_domain, _mirror_sedo_domain, _mirror_unstoppable_domain, _omni_alignment_fingerprint, _omni_list_single_domain, _parking_marketplace, _push_ns, _restore_to_base_ns, _run_fix_price_drift, _run_omni_alignment, _run_omni_bulk_list, app, audit_dns, get_db, normalize_domain_name, notify_dns_event, row_to_dict, send_error_alert

bp = Blueprint('marketplaces', __name__)

# Local mirror / listing / token map per marketplace key (same mapping as the
# cascade engine in app.py): used for the honest local cleanup after a CONFIRMED
# remote removal (hub Sedo / Dynadot delete, park/unpark).
_MP_MIRROR_TBL = {'afternic': 'afternic_sync', 'spaceship': 'sellerhub_sync',
                  'sellerhub': 'sellerhub_sync', 'atom': 'atom_sync', 'sedo': 'sedo_sync',
                  'dynadot': 'dynadot_sync', 'unstoppable': 'ud_sync'}
_MP_DISPLAY_TBL = {'afternic': 'Afternic', 'spaceship': 'Spaceship', 'sellerhub': 'Spaceship',
                   'atom': 'Atom', 'sedo': 'Sedo', 'dynadot': 'Dynadot', 'unstoppable': 'Unstoppable'}
_MP_TOKEN_TBL = {'afternic': 'afternic', 'spaceship': 'spaceship', 'sellerhub': 'spaceship',
                 'atom': 'atom', 'sedo': 'sedo', 'dynadot': 'dynadot', 'unstoppable': 'unstoppable'}


def _mp_local_cleanup(conn, domain_id, name, mp_key):
    """Honest local cleanup after a CONFIRMED remote removal: deletes the
    mirror row, the marketplace_listings row and drops the marketplaces token.
    Best-effort per step, never raises. Returns the per-step report."""
    rep = {}
    tbl = _MP_MIRROR_TBL.get(mp_key)
    if tbl:
        try:
            c = conn.execute("DELETE FROM %s WHERE domain_name = ?" % tbl, (name,))
            rep['mirror'] = 'ok' if c.rowcount else 'absent'
        except Exception as e:
            rep['mirror'] = f'error: {str(e)[:100]}'
    disp = _MP_DISPLAY_TBL.get(mp_key, mp_key)
    try:
        c = conn.execute("DELETE FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?",
                         (domain_id, disp))
        rep['listing'] = 'ok' if c.rowcount else 'absent'
    except Exception as e:
        rep['listing'] = f'error: {str(e)[:100]}'
    tok = _MP_TOKEN_TBL.get(mp_key, mp_key)
    try:
        row = conn.execute("SELECT marketplaces FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if row:
            mkt = set(m.strip() for m in (row[0] or '').split(',') if m.strip())
            if tok in mkt:
                mkt.discard(tok)
                conn.execute("UPDATE domains SET marketplaces = ? WHERE id = ?",
                             (','.join(sorted(mkt)), domain_id))
        rep['token'] = 'ok' if row else 'absent'
    except Exception as e:
        rep['token'] = f'error: {str(e)[:100]}'
    try:
        conn.commit()
    except Exception:
        pass
    return rep

@bp.route('/api/marketplace/park/<int:domain_id>', methods=['POST'])
def api_marketplace_park(domain_id):
    """
    Full park flow (1-click):
      - If the domain is on Cloudflare (green dot / NS *.ns.cloudflare.com):
        1) Nameservers are STRICTLY LOCKED (no restore and no parking NS).
        2) The marketplace TXT verification record is pushed directly via the Cloudflare API.
        3) The listing is created/updated in the CRM (and via the Dynadot API if mp == 'dynadot').
      - Otherwise (domain on a standard registrar):
        1) Restore base NS if parked on another marketplace
        2) Add marketplace TXT verification record via Registrar API
        3) Create/update listing row
        4) Apply marketplace parking NS (optional: 'park_ns' false = prepare only)
    """
    data = request.json or {}
    mp = (data.get('marketplace') or '').lower()
    if mp not in MARKETPLACE_KEYS:
        return jsonify({'error': f'Unknown marketplace: {mp}'}), 400
    price = data.get('price')
    try:
        price = float(price) if price not in (None, '') else None
    except Exception:
        price = None
    do_park_ns = bool(data.get('park_ns', True))
    listing_only = (mp not in DNS_PRESETS)

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        domain_name = domain['domain_name']
        _, is_on_cf = _cloudflare_locked(cursor, domain_id)
        adapter = RegistrarManager.get_adapter(domain['registrar'])
        api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}
        steps = []
        mp_display = MARKETPLACE_DISPLAY.get(mp, mp)

        # --- Step 1 : restore base NS if needed (NEVER on Cloudflare domains) ---
        if is_on_cf:
            steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                          'detail': 'Domain on Cloudflare (active website): Nameservers locked'})
        elif listing_only:
            steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                          'detail': 'Spaceship listing: no external parking NS (registrar console)'})
        else:
            cur_ns, api_status = _live_ns(domain, adapter)
            parked = _parking_marketplace(cur_ns)
            base_ns = [ns.strip() for ns in (domain.get('base_nameservers') or '').split(',') if ns.strip()]
            need_restore = bool(parked) or (bool(base_ns) and bool(cur_ns)
                                            and {n.lower() for n in cur_ns} != {n.lower() for n in base_ns})
            if need_restore:
                ok, new_base, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
                if not ok:
                    if 'unstoppable' in (domain.get('registrar') or '').lower():
                        return jsonify({'success': False, 'error': 'Unable to restore base nameservers (external UD zone)',
                                        'steps': steps, 'deep_link': adapter.get_deep_link(domain_name)}), 500
                    if steps:
                        steps[-1]['status'] = 'warning'
                        steps[-1]['detail'] = (str(steps[-1].get('detail', '')) +
                                               ' - local zone: the TXT can still be pushed via the API.')[:300]
            else:
                steps.append({'step': 'restore_base_ns', 'status': 'skipped', 'detail': 'NS already in base position'})

        # --- Step 2 : TXT verification record (via Cloudflare API if on CF, else via Registrar API) ---
        txt = _marketplace_txt(mp)
        if txt:
            if is_on_cf:
                if CLOUDFLARE.is_configured():
                    try:
                        cf_res = CLOUDFLARE.ensure_txt_record(domain_name, txt['host'], txt['value'], 300)
                        steps.append({'step': 'txt_verification', 'status': 'ok',
                                      'detail': f'TXT {txt["host"]} = "{txt["value"][:40]}" ' +
                                                ('already present on Cloudflare' if cf_res.get('already_present') else 'added via Cloudflare API')})
                    except Exception as e:
                        err = str(e)
                        steps.append({'step': 'txt_verification', 'status': 'failed', 'detail': f'Cloudflare TXT: {err[:200]}'})
                        return jsonify({'success': False, 'error': f'Push TXT to Cloudflare failed: {err[:120]}', 'steps': steps}), 500
                else:
                    steps.append({'step': 'txt_verification', 'status': 'manual',
                                  'detail': f'Cloudflare not configured in .env: add TXT {txt["host"]} = "{txt["value"]}" on Cloudflare'})
            elif api_status.get('status') == 'ok':
                try:
                    adapter.add_dns_record(domain_name, 'TXT', txt['host'], txt['value'], 300)
                    steps.append({'step': 'txt_verification', 'status': 'ok',
                                  'detail': f'TXT {txt["host"]} = "{txt["value"][:40]}" pushed via API {domain["registrar"]}'})
                except Exception as e:
                    err = str(e)
                    steps.append({'step': 'txt_verification', 'status': 'failed', 'detail': err[:200]})
                    send_error_alert(f'TXT verification push failed - {domain_name}',
                                     f'Marketplace: {mp}\nError: {err}')
                    return jsonify({'success': False, 'error': f'Push TXT failed: {err[:120]}', 'steps': steps}), 500
            else:
                steps.append({'step': 'txt_verification', 'status': 'manual',
                              'detail': f'To add manually: TXT {txt["host"]} = "{txt["value"]}" ({api_status.get("message", "API not connected")})'})
        else:
            steps.append({'step': 'txt_verification', 'status': 'skipped',
                          'detail': f'Not configured in .env ({mp.upper()}_VERIFY_TXT_VALUE) - to fill in the marketplace dashboard'})

        # --- Step 3 : listing row (+ API Dynadot set_for_sale si applicable) ---
        if mp == 'dynadot' and price and (domain.get('registrar') or '').lower() == 'dynadot' and api_status.get('status') == 'ok' and hasattr(adapter, 'set_for_sale'):
            try:
                adapter.set_for_sale(domain_name, price)
            except Exception as dyn_err:
                steps.append({'step': 'dynadot_api_sale', 'status': 'warning',
                              'detail': f'API Dynadot set_for_sale: {str(dyn_err)[:140]}'})

        cursor.execute("SELECT id FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?", (domain_id, mp_display))
        existing = cursor.fetchone()
        if existing:
            cursor.execute("UPDATE marketplace_listings SET listing_price = COALESCE(?, listing_price), listing_status = 'Active' WHERE id = ?",
                           (price, existing['id']))
        else:
            cursor.execute("INSERT INTO marketplace_listings (domain_id, marketplace, listing_price, listing_status, listed_date) VALUES (?, ?, ?, 'Active', ?)",
                           (domain_id, mp_display, price, date.today().isoformat()))
        steps.append({'step': 'listing', 'status': 'ok',
                      'detail': f'Listing {mp_display} ' + ('updated' if existing else 'created') + (f' at ${price:,.0f}' if price else '')})

        # --- Step 4 : parking NS (NEVER on Cloudflare domains) ---
        if is_on_cf:
            steps.append({'step': 'parking_ns', 'status': 'skipped',
                          'detail': 'Domain on Cloudflare: Cloudflare Nameservers kept (NS change forbidden)'})
            final_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        elif listing_only:
            steps.append({'step': 'parking_ns', 'status': 'skipped',
                          'detail': 'Spaceship: parking is managed in the registrar console'})
            final_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        elif do_park_ns:
            preset_ns = DNS_PRESETS[mp]['nameservers']
            pushed, _err = _push_ns(domain, adapter, preset_ns, api_status, steps, 'parking_ns')
            final_ns = preset_ns if (pushed or api_status.get('status') != 'ok') else [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        else:
            steps.append({'step': 'parking_ns', 'status': 'skipped',
                          'detail': 'Preparation mode: TXT in place, parking NS to activate after verification'})
            final_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]

        cursor.execute("UPDATE domains SET current_nameservers = ?, dns_configured = 1 WHERE id = ?", (",".join(final_ns), domain_id))
        mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
        # "unstoppable" = external listing (TXT) without parking NS: the token must
        # be added here (the native UD flow does it via _mirror_unstoppable_domain).
        if (do_park_ns and not listing_only) or is_on_cf or mp == 'unstoppable':
            mkt.add(mp)
        cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?", (",".join(sorted(mkt)), domain_id))
        conn.commit()
        audit_dns(conn, domain_id, 'marketplace_park', 'Cloudflare' if is_on_cf else domain['registrar'],
                  {'marketplace': mp, 'price': price, 'park_ns': False if is_on_cf else do_park_ns, 'txt': bool(txt), 'ns': final_ns}, 'success')
        _dl = adapter.get_deep_link(domain_name) if any(s['status'] in ('manual', 'failed', 'warning') for s in steps) else None
        _suffix = ' (TXT via Cloudflare, NS locked)' if is_on_cf else (' + Parking NS active' if do_park_ns and not listing_only else (' (registrar console)' if listing_only else ' (preparation mode)'))
        notify_dns_event(f"Listed on {mp_display}{_suffix}", domain_name, steps, _dl)
        return jsonify({
            'success': True,
            'marketplace': mp,
            'nameservers': final_ns,
            'steps': steps,
            'message': f'{domain_name} listed on {mp_display}' + _suffix,
            'deep_link': _dl
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        send_error_alert(f'Server error park - domain #{domain_id}', traceback.format_exc()[:1500])
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/marketplace/unpark/<int:domain_id>', methods=['POST'])
def api_marketplace_unpark(domain_id):
    """
    Unpark flow: remove the listing, remove the marketplace TXT record (via Cloudflare if on CF, else Registrar),
    restore base NS (only if not on Cloudflare), update the marketplaces column.
    """
    data = request.json or {}
    mp = (data.get('marketplace') or '').lower()
    if mp not in MARKETPLACE_KEYS:
        return jsonify({'error': f'Unknown marketplace: {mp}'}), 400
    delete_txt = bool(data.get('delete_txt', True))

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(d)
        domain_name = domain['domain_name']
        _, is_on_cf = _cloudflare_locked(cursor, domain_id)
        adapter = RegistrarManager.get_adapter(domain['registrar'])
        api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}
        steps = []
        mp_display = MARKETPLACE_DISPLAY.get(mp, mp)

        # --- Step 1 : remove listing ---
        cursor.execute("DELETE FROM marketplace_listings WHERE domain_id = ? AND marketplace = ?", (domain_id, mp_display))
        removed = cursor.rowcount > 0
        steps.append({'step': 'listing_removed', 'status': 'ok' if removed else 'skipped',
                      'detail': f'Listing {mp_display} removed' if removed else f'No {mp_display} listing to remove'})

        # --- Step 1b : mirror table cleanup (honest local state after unlist) ---
        _mtbl = _MP_MIRROR_TBL.get(mp)
        if _mtbl:
            try:
                cursor.execute("DELETE FROM %s WHERE domain_name = ?" % _mtbl, (domain_name,))
                steps.append({'step': 'mirror_cleaned', 'status': 'ok' if cursor.rowcount else 'skipped',
                              'detail': f'{_mtbl} mirror cleaned' if cursor.rowcount
                              else f'No {_mtbl} mirror to clean'})
            except Exception as e:
                steps.append({'step': 'mirror_cleaned', 'status': 'manual',
                              'detail': f'Mirror cleanup failed: {str(e)[:100]}'})

        # --- Step 2 : remove TXT verification record (via Cloudflare if on CF, else Registrar) ---
        txt = _marketplace_txt(mp)
        if txt and delete_txt:
            if is_on_cf and CLOUDFLARE.is_configured():
                try:
                    CLOUDFLARE.remove_txt_record(domain_name, txt['host'], txt['value'])
                    steps.append({'step': 'txt_removed', 'status': 'ok',
                                  'detail': f'TXT {txt["host"]} removed from Cloudflare via API'})
                except Exception as e:
                    steps.append({'step': 'txt_removed', 'status': 'manual',
                                  'detail': f'To remove manually on Cloudflare: TXT {txt["host"]} = "{txt["value"]}" ({str(e)[:100]})'})
            elif not is_on_cf and api_status.get('status') == 'ok' and hasattr(adapter, 'remove_dns_record'):
                try:
                    adapter.remove_dns_record(domain_name, 'TXT', txt['host'], txt['value'])
                    steps.append({'step': 'txt_removed', 'status': 'ok',
                                  'detail': f'TXT {txt["host"]} removed from the zone via API'})
                except Exception as e:
                    steps.append({'step': 'txt_removed', 'status': 'manual',
                                  'detail': f'To remove manually: TXT {txt["host"]} = "{txt["value"]}" ({str(e)[:100]})'})
            else:
                steps.append({'step': 'txt_removed', 'status': 'manual',
                              'detail': f'To remove manually in the console: TXT {txt["host"]} = "{txt["value"]}"'})
        else:
            steps.append({'step': 'txt_removed', 'status': 'skipped', 'detail': 'No TXT configured to remove'})

        # --- Step 2b: dynamic SellerHub verification TXT (best-effort, the
        # Spaceship verification value is per-listing and not always in .env) ---
        if mp in ('spaceship', 'sellerhub') and delete_txt and SELLERHUB.is_configured():
            try:
                sh_txts, _ = SELLERHUB.get_verification_records(domain_name)
            except Exception:
                sh_txts = []
            for h, v in (sh_txts or []):
                if not v:
                    continue
                host = h or '@'
                removed_sh = False
                if is_on_cf and CLOUDFLARE.is_configured():
                    try:
                        CLOUDFLARE.remove_txt_record(domain_name, host, v)
                        removed_sh = True
                    except Exception:
                        removed_sh = False
                elif not is_on_cf and api_status.get('status') == 'ok' and hasattr(adapter, 'remove_dns_record'):
                    try:
                        adapter.remove_dns_record(domain_name, 'TXT', host, v)
                        removed_sh = True
                    except Exception:
                        removed_sh = False
                steps.append({'step': 'txt_removed_sellerhub', 'status': 'ok' if removed_sh else 'manual',
                              'detail': f'SellerHub TXT {host} removed from the zone' if removed_sh
                              else f'To remove manually: TXT {host} = "{v}"'})

        # --- Step 3 : restore base NS (skip if on Cloudflare or not parked on a parking preset) ---
        if is_on_cf:
            steps.append({'step': 'restore_base_ns', 'status': 'skipped',
                          'detail': 'Domain on Cloudflare: Nameservers locked'})
        else:
            cur_ns, api_status = _live_ns(domain, adapter)
            if _parking_marketplace(cur_ns):
                _restore_to_base_ns(conn, domain, adapter, api_status, steps)
            else:
                steps.append({'step': 'restore_base_ns', 'status': 'skipped', 'detail': 'NS not parked - nothing to restore'})

        # --- Update marketplaces column ---
        mkt = [m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip() and m.strip() != mp]
        cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?", (",".join(mkt), domain_id))
        conn.commit()
        audit_dns(conn, domain_id, 'marketplace_unpark', 'Cloudflare' if is_on_cf else domain['registrar'],
                  {'marketplace': mp, 'delete_txt': delete_txt}, 'success')
        _dl = adapter.get_deep_link(domain_name) if any(s['status'] in ('manual', 'failed') for s in steps) else None
        notify_dns_event(f"Removed from {mp_display}", domain_name, steps, _dl)
        return jsonify({
            'success': True,
            'marketplace': mp,
            'steps': steps,
            'message': f'{domain_name} removed from {mp_display}',
            'deep_link': _dl
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        send_error_alert(f'Server error unpark - domain #{domain_id}', traceback.format_exc()[:1500])
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/omni-list', methods=['POST'])
def api_omni_list_generic():
    """Server-side marketplace alignment - ASYNCHRONOUS (BATCH-ALN-1).

    The operation runs in a server worker, NOT in the browser's HTTP request:
    a page reload / navigation after the 202 acknowledgement can no longer
    abort the marketplace writes. Responses:
      202 Accepted + job_id - the alignment started (track /api/jobs/<id>);
      409 Conflict + existing_job_id - an identical alignment (same domain,
          same saved prices, same target marketplaces) is already running:
          the caller must ATTACH to the existing job, never start a second
          one (P2 fingerprint dedup, shared with /save-and-align);
      429 Too Many Requests - the server queue is full (legacy P2 contract)."""
    data = request.json or {}
    dom_name = normalize_domain_name(data.get('domain_name') or '')
    if not dom_name:
        return jsonify({'error': 'domain_name required'}), 400
    conn = get_db()
    try:
        row = conn.execute("SELECT id FROM domains WHERE domain_name = ?",
                           (dom_name,)).fetchone()
    finally:
        conn.close()
    if not row:
        return jsonify({'error': 'Domain not found'}), 404
    if 'marketplaces' in data and data.get('marketplaces') is not None:
        raw_mps = data.get('marketplaces')
        if not isinstance(raw_mps, list):
            return jsonify({'success': False, 'error': 'marketplaces must be an array'}), 400
        mps = [str(m).lower().strip() for m in raw_mps if str(m).strip()]
        if not mps:
            return jsonify({'success': False, 'error': 'Select at least one marketplace'}), 400
    else:
        mps = list(MARKETPLACE_KEYS)
    buy_now = data.get('buy_now_price')
    min_offer = data.get('min_offer')
    floor_price = data.get('floor_price')
    enable_catchall = bool(data.get('enable_catchall', False))
    fp = _omni_alignment_fingerprint(
        dom_name, mps, buy_now, min_offer, floor_price, enable_catchall)
    try:
        job_id = _job_start(
            _run_omni_alignment, dom_name, mps, buy_now, min_offer, floor_price,
            enable_catchall,
            job_type='omni_alignment', fingerprint=fp, domain=dom_name, with_job=True)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({
        'success': True, 'async': True, 'job_id': job_id, 'domain': dom_name,
        'marketplaces': sorted(mps),
        'message': 'Marketplace alignment started - it continues on the server '
                   'even if you close or refresh the page. Track it with '
                   'GET /api/jobs/<job_id>.'
    }), 202


@bp.route('/api/market_sales', methods=['GET'])
def api_market_sales_list():
    """List of public sales + statistics (total, average, by source)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        rows = cursor.execute("""
            SELECT id, domain_name, sale_price, platform, source, domainer, notes, sale_date
            FROM market_sales ORDER BY id DESC LIMIT 500
        """).fetchall()
        stats = cursor.execute("""
            SELECT COUNT(*), COALESCE(SUM(sale_price), 0),
                   SUM(CASE WHEN source = 'namebio' THEN 1 ELSE 0 END),
                   SUM(CASE WHEN source = 'web' THEN 1 ELSE 0 END)
            FROM market_sales
        """).fetchone()
        count = stats[0] or 0
        total = stats[1] or 0
        return jsonify({
            'success': True,
            'sales': [dict(r) for r in rows],
            'stats': {
                'count': count,
                'total_value': round(total, 2),
                'avg_price': round(total / count, 2) if count else 0,
                'by_source': {'namebio': stats[2] or 0, 'web': stats[3] or 0},
            },
            'platforms': list(MARKET_PLATFORMS),
        })
    finally:
        conn.close()


@bp.route('/api/market_sales', methods=['POST'])
def api_market_sales_add():
    """Adds a public sale: domain + price required, optional platform,
    source namebio|web, automatic date = today."""
    data = request.get_json(silent=True) or {}
    name = (data.get('domain') or '').strip().lower()
    if not re.fullmatch(r'[a-z0-9.-]+', name) or '.' not in name \
            or name.startswith('.') or name.endswith('.'):
        return jsonify({'success': False, 'error': 'Invalid domain name.'}), 400
    try:
        price = float(data.get('sale_price'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'Invalid sale price.'}), 400
    if price <= 0 or price > 100_000_000:
        return jsonify({'success': False, 'error': 'Sale price must be positive.'}), 400
    source = (data.get('source') or '').strip().lower()
    if source not in MARKET_SOURCES:
        return jsonify({'success': False, 'error': "Source required: 'namebio' or 'web'."}), 400
    platform = (data.get('platform') or '').strip() or None
    domainer = (data.get('domainer') or '').strip() or None
    notes = (data.get('notes') or '').strip() or None
    sale_date = date.today().isoformat()  # automatic date
    conn = get_db()
    try:
        cursor = conn.cursor()
        dup = cursor.execute(
            "SELECT id FROM market_sales WHERE domain_name = ? AND sale_price = ?",
            (name, price)).fetchone()
        if dup:
            return jsonify({'success': False,
                            'error': 'This sale (same domain + same price) is already recorded.'}), 409
        cursor.execute("""
            INSERT INTO market_sales (domain_name, sale_price, platform, source, domainer, notes, sale_date)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (name, price, platform, source, domainer, notes, sale_date))
        conn.commit()
        return jsonify({'success': True, 'id': cursor.lastrowid, 'sale_date': sale_date})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/market_sales', methods=['DELETE'])
def api_market_sales_delete():
    data = request.get_json(silent=True) or {}
    sid = data.get('id')
    conn = get_db()
    try:
        n = conn.execute("DELETE FROM market_sales WHERE id = ?", (sid,)).rowcount
        conn.commit()
        if not n:
            return jsonify({'success': False, 'error': 'Sale not found.'}), 404
        return jsonify({'success': True})
    finally:
        conn.close()


@bp.route('/api/market_sales/export_csv', methods=['GET'])
def api_market_sales_export_csv():
    """CSV export of the Public Sales section (UTF-8 BOM for Excel)."""
    import csv as _csv
    from io import StringIO
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT sale_date, domain_name, sale_price, platform, source, domainer, notes
            FROM market_sales ORDER BY sale_date DESC, id DESC
        """).fetchall()
    finally:
        conn.close()
    buf = StringIO()
    buf.write('\ufeff')
    writer = _csv.writer(buf)
    writer.writerow(['date', 'domain', 'price_usd', 'platform', 'source', 'domainer', 'notes'])
    for r in rows:
        writer.writerow([r[0], r[1], f"{r[2]:.2f}", r[3] or '', r[4], r[5] or '', r[6] or ''])
    return Response(buf.getvalue(), mimetype='text/csv',
                    headers={'Content-Disposition':
                             'attachment; filename="market-sales-' + date.today().isoformat() + '.csv"'})


@bp.route('/api/marketplace/fix_price_drift', methods=['POST'])
def api_marketplace_fix_price_drift():
    """Fix Price Drift (Align All to CRM) - asynchronous (returns job_id,
    tracked via GET /api/jobs/<job_id>)."""
    data = request.get_json(silent=True) or {}
    ids = None
    if data.get('domain_ids'):
        ids = []
        for i in list(data.get('domain_ids') or [])[:50]:
            try:
                ids.append(int(i))
            except (TypeError, ValueError):
                continue
        if not ids:
            return jsonify({'error': 'domain_ids must contain integers'}), 400
    # P2: identity = 'all' (no scope) or the same order-independent set of ids.
    fp = 'fix_price_drift:' + ('all' if ids is None else ','.join(str(i) for i in sorted(ids)))
    try:
        job_id = _job_start(_run_fix_price_drift, ids, job_type='fix_price_drift', fingerprint=fp)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({'success': True, 'async': True, 'job_id': job_id})


@bp.route('/api/marketplace/discover_untracked', methods=['GET'])
def api_marketplace_discover_untracked():
    """Listed domains absent from portfolio.db: local *_sync mirrors (always),
    + remote APIs of the 5 marketplaces with ?live=1 (best-effort per connector)."""
    live = request.args.get('live') == '1'
    conn = get_db()
    try:
        existing = {str(r[0]).lower() for r in
                    conn.execute("SELECT domain_name FROM domains").fetchall()}
    finally:
        conn.close()
    found, errors = {}, []

    def _add(name, price, mp, origin):
        name = str(name or '').strip().lower()
        if not name or name in existing:
            return
        e = found.setdefault(name, {'domain_name': name,
                                    'tld': '.' + name.split('.')[-1],
                                    'price': None, 'marketplaces': [], 'sources': []})
        try:
            price = float(price)
        except (TypeError, ValueError):
            price = None
        if price is not None and (e['price'] is None or price > e['price']):
            e['price'] = price
        if mp and mp not in e['marketplaces']:
            e['marketplaces'].append(mp)
        if origin and origin not in e['sources']:
            e['sources'].append(origin)

    conn = get_db()
    try:
        cur = conn.cursor()
        for r in cur.execute("SELECT domain_name, buynow_price FROM afternic_sync").fetchall():
            _add(r[0], _to_usd(r[1]), 'afternic', 'mirror')
        for r in cur.execute("SELECT domain_name, bin_price FROM sellerhub_sync").fetchall():
            _add(r[0], r[1], 'spaceship', 'mirror')
        for r in cur.execute("SELECT domain_name, selling_price FROM atom_sync").fetchall():
            _add(r[0], r[1], 'atom', 'mirror')
        for r in cur.execute("SELECT domain_name, price, for_sale FROM sedo_sync").fetchall():
            if str(r[2] or '').strip().upper() in ('Y', '1', 'TRUE', 'YES'):
                _add(r[0], r[1], 'sedo', 'mirror')
        for r in cur.execute(
                "SELECT domain_name, price, for_sale_type FROM dynadot_sync").fetchall():
            if str(r[2] or '').strip().lower() in ('buy now', 'buy now (bin)',
                                                   'make offer', 'make offer (bin)'):
                _add(r[0], r[1], 'dynadot', 'mirror')
        for r in cur.execute("SELECT domain_name, price, min_offer FROM ud_sync").fetchall():
            if (r[1] or 0) > 0 or (r[2] or 0) > 0:
                _add(r[0], r[1], 'unstoppable', 'mirror')
    finally:
        conn.close()

    if live:
        try:
            if AFTERNIC.is_configured():
                for item in AFTERNIC.list_all_domains() or []:
                    if not isinstance(item, dict):
                        continue
                    _add(item.get('domainName') or item.get('domain_name'),
                         _to_usd(item.get('buynowPrice')), 'afternic', 'api')
        except Exception as e:
            errors.append({'marketplace': 'afternic', 'error': str(e)[:140]})
        try:
            if SELLERHUB.is_configured():
                for item in SELLERHUB.list_all_listings() or []:
                    if not isinstance(item, dict):
                        continue
                    _add(item.get('domain_name'), item.get('bin_price'), 'spaceship', 'api')
        except Exception as e:
            errors.append({'marketplace': 'spaceship', 'error': str(e)[:140]})
        try:
            if ATOM.is_configured():
                for item in ATOM.list_all_domains() or []:
                    if not isinstance(item, dict):
                        continue
                    _add(item.get('domain') or item.get('domain_name') or item.get('name'),
                         item.get('selling_price') or item.get('price'), 'atom', 'api')
        except Exception as e:
            errors.append({'marketplace': 'atom', 'error': str(e)[:140]})
        try:
            if SEDO.is_configured():
                for dom, info in (SEDO.list_all_domains() or {}).items():
                    _add(dom, (info or {}).get('price'), 'sedo', 'api')
        except Exception as e:
            errors.append({'marketplace': 'sedo', 'error': str(e)[:140]})
        try:
            _dyn = HUB_DYNADOT if 'HUB_DYNADOT' in globals() else None
            if _dyn is not None and _dyn.is_configured():
                page = 1
                while page <= 20:
                    data = _dyn.list_other_registrar_domains(page=page, page_size=100) or {}
                    body = data.get('data') if isinstance(data, dict) else None
                    body = body if isinstance(body, dict) else {}
                    page_items = (body.get('items') or body.get('domains')
                                  or body.get('data') or [])
                    if not isinstance(page_items, list):
                        page_items = []
                    for it in page_items:
                        if not isinstance(it, dict):
                            continue
                        _add(it.get('domain') or it.get('domain_name') or it.get('name'),
                             it.get('price') or it.get('bin_price'), 'dynadot', 'api')
                    if len(page_items) < 100:
                        break
                    page += 1
        except Exception as e:
            errors.append({'marketplace': 'dynadot', 'error': str(e)[:140]})
        try:
            if UD_MARKET.is_configured():
                for item in UD_MARKET.list_portfolio_listings() or []:
                    lst = item.get('listing')
                    if lst:
                        _add(item.get('domain_name'),
                             lst.get('price_usd') or lst.get('min_offer_usd'),
                             'unstoppable', 'api')
        except Exception as e:
            errors.append({'marketplace': 'unstoppable', 'error': str(e)[:140]})

    items = sorted(found.values(), key=lambda x: x['domain_name'])
    return jsonify({'success': True, 'found': items, 'total': len(items),
                    'live': live, 'errors': errors})


@bp.route('/api/sedo/status')
def api_sedo_status():
    return jsonify({'success': True, 'status': SEDO.check_api_status()})


@bp.route('/api/sedo/sync', methods=['POST'])
def api_sedo_sync():
    """Read-only Sedo sync (DomainList) -> CRM: mirror of the live state (forsale + price) in
    marketplace_listings (Sedo) + marketplaces column. forsale active + price -> Active (listed);
    otherwise -> 'Non-listed'. Nothing is written at Sedo (to push the CRM to Sedo: /api/sedo/push)."""
    st = SEDO.check_api_status()
    if not SEDO.is_configured():
        return jsonify({
            'success': False, 'api_status': st, 'listed_count': 0, 'non_liste_count': 0,
            'error': 'Sedo API not configured (SEDO_SIGN_KEY) — read-only sync impossible',
            'message': st.get('message', 'Sedo not configured')
        }), 400
    try:
        remote = SEDO.list_all_domains()
    except Exception as e:
        return jsonify({'success': False, 'api_status': st, 'error': f'Fetch Sedo failed: {str(e)[:200]}'}), 502
    conn = get_db()
    cursor = conn.cursor()
    result = {'listed_count': 0, 'non_liste_count': 0, 'sedo_total': len(remote),
              'unknown_domains': [], 'errors': []}
    try:
        doms = cursor.execute("SELECT id, domain_name FROM domains").fetchall()
        for row in doms:
            name = (row['domain_name'] or '').lower()
            state = remote.pop(name, None)
            res = _mirror_sedo_domain(cursor, row['id'], name, state, result['errors'])
            if res == 'listed':
                result['listed_count'] += 1
            else:
                result['non_liste_count'] += 1
        result['unknown_domains'] = sorted(remote.keys())
        conn.commit()
        result['api_status'] = st
        if result['errors']:
            result['success'] = False
            result['error'] = 'sedo_sync mirror write failed (table partially up to date): ' + result['errors'][0]
            result['message'] = (f"Partial Sedo sync: {result['listed_count']} listed, "
                                 f"{result['non_liste_count']} not listed - {len(result['errors'])} mirror write error(s)")
        else:
            result['success'] = True
            result['message'] = (f"Sedo sync OK: {result['listed_count']} listed, "
                                 f"{result['non_liste_count']} not listed on {len(doms)} CRM domain(s)")
        return jsonify(result)
    except Exception as e:
        conn.rollback()
        result['success'] = False
        result['error'] = str(e)[:300]
        return jsonify(result), 500
    finally:
        conn.close()


@bp.route('/api/sedo/push', methods=['POST'])
def api_sedo_push():
    """Pushes the Sedo domains listed in the CRM TO Sedo (API write, price upsert).
    Separate from the read-only Sync /api/sedo/sync (which only mirrors the live state)."""
    if not SEDO.is_configured():
        return jsonify({'success': False, 'error': 'Sedo API not configured (SEDO_SIGN_KEY)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        sedo_rows = cursor.execute(
            "SELECT ml.id, ml.domain_id, ml.listing_price, ml.listing_status, d.domain_name, d.buy_now_price "
            "FROM marketplace_listings ml JOIN domains d ON d.id = ml.domain_id "
            "WHERE ml.marketplace = 'Sedo' AND d.status != 'Vendu'"
        ).fetchall()
        synced_api = 0
        errors = []
        default_bin = _get_financial_defaults(conn)['defaultBuyNowUsd']
        for r in sedo_rows:
            price = r['listing_price'] or r['buy_now_price'] or default_bin
            try:
                SEDO.upsert_domain(r['domain_name'], price)
                synced_api += 1
            except Exception as e:
                errors.append(f"{r['domain_name']}: {str(e)[:100]}")
        return jsonify({
            'success': True, 'sedo_listed_local': len(sedo_rows), 'sedo_pushed_api': synced_api,
            'errors': errors,
            'message': f"Sedo: {len(sedo_rows)} domain(s) listed in the CRM, {synced_api} pushed via API"
        })
    finally:
        conn.close()


@bp.route('/api/sedo/export_bulk_csv')
@bp.route('/api/sedo/export-csv')
def api_sedo_export_bulk_csv():
    """Exports all active domains in the official Sedo Bulk Importer CSV format."""
    conn = get_db()
    try:
        rows = conn.execute("SELECT * FROM domains WHERE status != 'Vendu' ORDER BY domain_name ASC").fetchall()
        domains = [row_to_dict(r) for r in rows]
    finally:
        conn.close()
    csv_content = SedoClient.build_bulk_csv(domains)
    return Response(
        csv_content.encode('utf-8-sig'),
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename="sedo-bulk-import-{date.today().isoformat()}.csv"'}
    )


# ---------- HUB AFTERNIC ----------
@bp.route('/api/hub/afternic')
def api_hub_afternic():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM afternic_sync").fetchall()}
        domains = []
        active_c = pend_c = views_t = leads_t = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            st = (s.get('list_status') or '').upper()
            listed = bool(s) and st not in ('', 'DELISTED', 'REMOVED')
            is_active = st == 'ACTIVE'
            if is_active:
                active_c += 1
            if listed and not is_active:
                pend_c += 1
            views_t += int(s.get('views_30d') or 0)
            leads_t += int(s.get('leads_30d') or 0)
            domains.append(_hub_row(d, listed, s.get('buynow_price'), {
                'list_status': s.get('list_status') or '', 'is_active': is_active,
                'minbid_price': s.get('minbid_price'), 'floor_price': s.get('floor_price'),
                'intake_style': s.get('intake_style') or '', 'landing_page': s.get('landing_page') or '',
                'views_30d': s.get('views_30d') or 0, 'leads_30d': s.get('leads_30d') or 0,
                'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('afternic', domains, {'active': active_c, 'pending': pend_c,
                                                    'views_30d_total': views_t, 'leads_30d_total': leads_t})
    finally:
        conn.close()


# ---------- HUB SELLERHUB (Spaceship) ----------
@bp.route('/api/hub/sellerhub')
def api_hub_sellerhub():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM sellerhub_sync").fetchall()}
        domains = []
        onsale_c = verifying_c = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            st = (s.get('status') or '').lower()
            listed = bool(s) and st not in ('', 'delisted')
            is_onsale = st == 'onsale'
            is_verifying = st in ('verifying', 'pending')
            if is_onsale:
                onsale_c += 1
            if is_verifying:
                verifying_c += 1
            domains.append(_hub_row(d, listed, s.get('bin_price'), {
                'status': s.get('status') or '', 'is_onsale': is_onsale, 'is_verifying': is_verifying,
                'display_name': s.get('display_name') or '', 'description': s.get('description') or '',
                'bin_price_enabled': bool(s.get('bin_price_enabled')), 'min_price': s.get('min_price'),
                'min_price_enabled': bool(s.get('min_price_enabled')),
                'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('sellerhub', domains, {'onsale': onsale_c, 'verifying': verifying_c})
    finally:
        conn.close()


# ---------- HUB ATOM ----------
@bp.route('/api/hub/atom')
def api_hub_atom():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM atom_sync").fetchall()}
        domains = []
        active_c = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            st = (s.get('status') or '').lower()
            listed = bool(s) and st not in ('', 'removed', 'delisted')
            is_active = any(k in st for k in ('active', 'live', 'published', 'approved'))
            if is_active:
                active_c += 1
            domains.append(_hub_row(d, listed, s.get('selling_price'), {
                'status': s.get('status') or '', 'is_active': is_active,
                'listing_id': s.get('listing_id'), 'full_price': s.get('full_price'),
                'category': s.get('category') or '', 'listing_type': s.get('listing_type') or '',
                'description': s.get('description') or '', 'raw_json': s.get('raw_json') or '',
                'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('atom', domains, {'active': active_c})
    finally:
        conn.close()


# ---------- HUB SEDO ----------
@bp.route('/api/hub/sedo')
def api_hub_sedo():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM sedo_sync").fetchall()}
        domains = []
        forsale_c = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            fs = (s.get('for_sale') or '').upper()
            listed = bool(s) and fs in ('Y', '1', 'TRUE', 'YES')
            if listed:
                forsale_c += 1
            domains.append(_hub_row(d, listed, s.get('price'), {
                'for_sale': s.get('for_sale') or '', 'is_forsale': listed,
                'min_price': s.get('min_price'), 'fixed_price': bool(s.get('fixed_price', 1)),
                'currency': s.get('currency') or 'USD',
                'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('sedo', domains, {'forsale': forsale_c})
    finally:
        conn.close()


# ---------- HUB DYNADOT ----------
@bp.route('/api/hub/dynadot')
def api_hub_dynadot():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM dynadot_sync").fetchall()}
        domains = []
        verified_c = buy_now_c = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            fst = (s.get('for_sale_type') or '').lower()
            vst = (s.get('verify_status') or '').lower()
            listed = bool(s) and fst in ('buy now', 'buy now (bin)', 'make offer', 'make offer (bin)')
            is_verified = vst == 'verified'
            is_buy_now = 'buy now' in fst
            if is_verified:
                verified_c += 1
            if is_buy_now:
                buy_now_c += 1
            domains.append(_hub_row(d, listed, s.get('price'), {
                'verify_status': s.get('verify_status') or '', 'is_verified': is_verified,
                'for_sale_type': s.get('for_sale_type') or '', 'is_buy_now': is_buy_now,
                'min_offer': s.get('min_offer'), 'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('dynadot', domains, {'verified': verified_c, 'buy_now': buy_now_c})
    finally:
        conn.close()


# ---------- HUB UNSTOPPABLE ----------
@bp.route('/api/hub/unstoppable')
def api_hub_unstoppable():
    conn = get_db()
    try:
        cursor = conn.cursor()
        base = _hub_active_base(cursor)
        sync = {(r['domain_name'] or '').lower(): row_to_dict(r)
                for r in cursor.execute("SELECT * FROM ud_sync").fetchall()}
        domains = []
        active_c = 0
        for d in base:
            s = sync.get(d['domain_name'].lower()) or {}
            st = (s.get('listing_status') or '').lower()
            price = s.get('price')
            listed = bool(s) and ((price is not None and price > 0)
                                  or (s.get('min_offer') is not None and s.get('min_offer') > 0))
            is_active = listed and st in ('', 'open', 'active', 'listed', 'live', 'published', 'approved')
            if is_active:
                active_c += 1
            domains.append(_hub_row(d, listed, price if (price or 0) > 0 else None, {
                'listing_id': s.get('listing_id'), 'listing_status': s.get('listing_status') or '',
                'is_active': is_active, 'min_offer': s.get('min_offer'),
                'last_synced_at': s.get('last_synced_at') or ''}))
        return _hub_response('unstoppable', domains, {'active': active_c})
    finally:
        conn.close()


# ---------- HUB-SPECIFIC ACTIONS ----------
@bp.route('/api/hub/sellerhub/checkout', methods=['POST'])
def api_hub_sellerhub_checkout():
    """Generates a direct SellerHub checkout link (POST /v1/sellerhub/checkout-links)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    if not SELLERHUB.is_configured():
        return jsonify({'success': False, 'error': 'SellerHub not configured'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, buy_now_price FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        base_price = float(data.get('base_price') or d['buy_now_price'] or 0) or None
        try:
            r = SELLERHUB.create_checkout_link(name, base_price=base_price)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        url = (r or {}).get('url') if isinstance(r, dict) else None
        vt = (r or {}).get('validTill') if isinstance(r, dict) else None
        return jsonify({'success': True, 'domain': name, 'url': url, 'validTill': vt, 'raw': r,
                        'message': f"Checkout link {name} generated"})
    finally:
        conn.close()


@bp.route('/api/hub/sedo/partner_link', methods=['POST'])
def api_hub_sedo_partner_link():
    """Generates the direct Sedo Partner offer link by reading SEDO_CAMPAIGN_ID / SEDO_PARTNER_ID from .env or app_settings."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        campaign_id = (data.get('campaign_id') or '').strip() or _get_sedo_campaign_id(conn)
        link = _build_sedo_offer_url(name, explicit_cid=campaign_id, conn=conn, check_offer_endpoint=False)
        return jsonify({'success': True, 'domain': name, 'link': link, 'campaign_id': campaign_id,
                        'message': f"Sedo Partner offer link for {name}"})
    finally:
        conn.close()


@bp.route('/api/hub/sedo/delete', methods=['POST'])
def api_hub_sedo_delete():
    """Removes a domain from Sedo parking (API delete_domain)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    if not SEDO.is_configured():
        return jsonify({'success': False, 'error': 'Sedo not configured'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        try:
            r = SEDO.delete_domain(name)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        # Remote delete CONFIRMED -> honest local cleanup (sedo_sync mirror +
        # marketplace_listings row + domains.marketplaces token).
        local = _mp_local_cleanup(conn, domain_id, name, 'sedo')
        audit_dns(conn, domain_id, 'hub_sedo_delete', 'Sedo',
                  {'domain': name, 'local_cleanup': local}, 'success')
        return jsonify({'success': True, 'domain': name, 'raw': r, 'local_cleanup': local,
                        'message': f"{name} removed from Sedo"})
    finally:
        conn.close()


@bp.route('/api/hub/sedo/push', methods=['POST'])
def api_hub_sedo_push_one():
    """Pushes a single domain to Sedo (upsert_domain: Price + Min Price + Fixed Price, language 'en')."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    price = data.get('price')
    if not domain_id or price is None:
        return jsonify({'success': False, 'error': 'domain_id + price required'}), 400
    if not SEDO.is_configured():
        return jsonify({'success': False, 'error': 'Sedo not configured'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, status FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if (d['status'] or '') == 'Vendu':
            return jsonify({'success': False, 'error': 'SOLD domain - Sedo modification forbidden'}), 400
        name = d['domain_name'].lower()
        min_price = data.get('min_price')
        fixed_price = bool(data.get('fixed_price', True))
        try:
            r = SEDO.upsert_domain(name, float(price),
                                   min_price_usd=float(min_price) if min_price not in (None, '') else None,
                                   fixed_price=fixed_price)
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        return jsonify({'success': True, 'domain': name, 'raw': r,
                        'message': f"{name} pushed to Sedo (${price}, "
                                   f"{'Buy Now' if fixed_price else 'Make Offer'})"})
    finally:
        conn.close()


@bp.route('/api/hub/dynadot/price', methods=['POST'])
def api_hub_dynadot_price():
    """Sets the Buy Now + Min Offer price on Dynadot (API3 set_for_sale for native, v2 for external)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    buy_now = data.get('buy_now_price')
    if not domain_id or buy_now is None:
        return jsonify({'success': False, 'error': 'domain_id + buy_now_price required'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, registrar FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        min_offer = data.get('min_offer_price')
        is_native = (d['registrar'] or '').strip().lower() == 'dynadot'
        if is_native:
            adapter = RegistrarManager.get_adapter('Dynadot')
            if not adapter.is_configured() or not hasattr(adapter, 'set_for_sale'):
                return jsonify({'success': False, 'error': 'Dynadot API3 not configured'}), 400
            try:
                r = adapter.set_for_sale(
                    name,
                    float(buy_now),
                    min_offer_price=float(min_offer) if min_offer not in (None, '') else None,
                )
                _mirror_dynadot_domain(conn.cursor(), domain_id, name, {
                    'for_sale_type': 'Buy Now',
                    'price': str(float(buy_now)),
                    'min_offer_price': float(min_offer) if min_offer not in (None, '') else None,
                    'verify_status': 'verified',
                })
                conn.commit()
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)[:200]}), 500
            return jsonify({'success': True, 'domain': name, 'native': True, 'raw': r,
                            'message': f"Price {name} fixed at ${buy_now} on Dynadot (native API3)"})
        if not HUB_DYNADOT.is_configured():
            return jsonify({'success': False, 'error': 'Dynadot v2 not configured'}), 400
        try:
            r = HUB_DYNADOT.set_listing_price(name, float(buy_now),
                                              min_offer_price=float(min_offer) if min_offer is not None else None)
            _mirror_dynadot_domain(conn.cursor(), domain_id, name, {
                'for_sale_type': 'Buy Now',
                'price': str(float(buy_now)),
                'min_offer_price': float(min_offer) if min_offer is not None else None,
            })
            conn.commit()
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        return jsonify({'success': True, 'domain': name, 'raw': r,
                        'message': f"Price {name} fixed at ${buy_now} on Dynadot"})
    finally:
        conn.close()


@bp.route('/api/hub/dynadot/verify', methods=['POST'])
def api_hub_dynadot_verify():
    """Verifies the Dynadot TXT of an external domain (or reports native status)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, registrar FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        if (d['registrar'] or '').strip().lower() == 'dynadot':
            return jsonify({'success': True, 'domain': name, 'native': True,
                            'message': f"{name} is a native Dynadot domain (no Other-Registrar TXT verification required)"})
        if not HUB_DYNADOT.is_configured():
            return jsonify({'success': False, 'error': 'Dynadot v2 not configured'}), 400
        try:
            r = HUB_DYNADOT.verify_other_registrar_domains([name])
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        return jsonify({'success': True, 'domain': name, 'raw': r,
                        'message': f"Verification of {name} started on Dynadot"})
    finally:
        conn.close()


@bp.route('/api/hub/dynadot/delete', methods=['POST'])
def api_hub_dynadot_delete():
    """Removes a domain from Dynadot marketplace (API3 disable_for_sale for native, v2 for external)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, registrar FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        is_native = (d['registrar'] or '').strip().lower() == 'dynadot'
        if is_native:
            adapter = RegistrarManager.get_adapter('Dynadot')
            if not adapter.is_configured() or not hasattr(adapter, 'disable_for_sale'):
                return jsonify({'success': False, 'error': 'Dynadot API3 not configured'}), 400
            try:
                r = adapter.disable_for_sale(name)
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)[:200]}), 500
        else:
            if not HUB_DYNADOT.is_configured():
                return jsonify({'success': False, 'error': 'Dynadot v2 not configured'}), 400
            try:
                r = HUB_DYNADOT.delete_other_registrar_domain(name)
            except Exception as e:
                return jsonify({'success': False, 'error': str(e)[:200]}), 500
        # Remote delete CONFIRMED -> honest local cleanup (dynadot_sync mirror +
        # marketplace_listings row + domains.marketplaces token).
        local = _mp_local_cleanup(conn, domain_id, name, 'dynadot')
        audit_dns(conn, domain_id, 'hub_dynadot_delete', 'Dynadot',
                  {'domain': name, 'native': is_native, 'local_cleanup': local}, 'success')
        return jsonify({'success': True, 'domain': name, 'native': is_native, 'raw': r, 'local_cleanup': local,
                        'message': f"{name} removed from Dynadot"})
    finally:
        conn.close()


@bp.route('/api/hub/dynadot/import', methods=['POST'])
def api_hub_dynadot_import():
    """Adds an external domain to the Dynadot other-registrar (or reports native status)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    conn = get_db()
    try:
        d = conn.execute("SELECT domain_name, registrar FROM domains WHERE id=?", (domain_id,)).fetchone()
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = d['domain_name'].lower()
        if (d['registrar'] or '').strip().lower() == 'dynadot':
            return jsonify({'success': True, 'domain': name, 'native': True,
                            'message': f"{name} is a native Dynadot domain (no Other-Registrar import required)"})
        if not HUB_DYNADOT.is_configured():
            return jsonify({'success': False, 'error': 'Dynadot v2 not configured'}), 400
        try:
            r = HUB_DYNADOT.add_other_registrar_domains([name])
        except Exception as e:
            return jsonify({'success': False, 'error': str(e)[:200]}), 500
        return jsonify({'success': True, 'domain': name, 'raw': r,
                        'message': f"{name} added on Dynadot (to verify afterwards)"})
    finally:
        conn.close()


# ---------- HUB UNSTOPPABLE : ACTIONS ----------
@bp.route('/api/hub/unstoppable/price', methods=['POST'])
def api_hub_unstoppable_price():
    """Updates the price of a UD listing (or creates the listing if the domain
    is already in the UD account but not listed)."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    if not UD_MARKET.is_configured():
        return jsonify({'success': False, 'error': 'UNSTOPPABLE_API_KEY missing'}), 400
    try:
        price = float(data.get('buy_now_price') or data.get('price') or 0)
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'invalid buy_now_price'}), 400
    min_offer = data.get('min_offer_price')
    try:
        min_offer = float(min_offer) if min_offer else None
    except (TypeError, ValueError):
        min_offer = None
    if price <= 0 and not min_offer:
        return jsonify({'success': False, 'error': 'buy_now_price or min_offer_price required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id, domain_name FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = (row['domain_name'] or '').lower()
        try:
            listing = UD_MARKET.get_domain_listing(name)
            if listing is not None and listing.get('id') is not None:
                UD_MARKET.update_marketplace_listing(listing['id'], price_usd=price,
                                                     min_offer_usd=min_offer)
            else:
                UD_MARKET.create_marketplace_listing(name, price, min_offer_usd=min_offer)
            try:
                listing = UD_MARKET.get_domain_listing(name)
            except Exception:
                listing = {'id': None, 'status': 'active', 'price_usd': price,
                           'min_offer_usd': min_offer, 'active': True, 'raw': {}}
            _mirror_unstoppable_domain(cursor, row['id'], name, listing)
            conn.commit()
            return jsonify({'success': True, 'domain': name,
                            'message': f"Unstoppable: {name} listed at ${price:,.0f}"})
        except Exception as e:
            try:
                conn.rollback()
            except Exception:
                pass
            return jsonify({'success': False, 'error': str(e)[:200]}), 502
    finally:
        conn.close()


@bp.route('/api/hub/unstoppable/cancel', methods=['POST'])
def api_hub_unstoppable_cancel():
    """Cancels the UD listing of a domain (ud_listing_cancel) + mirror cleanup.

    HONEST HANDLING: a domain OUTSIDE the UD account (external no-transfer /
    lazy listing) has no API listing id to cancel - the endpoint must NOT
    answer a false 'cancelled' nor wipe the local mirror. It then returns
    status='manual' (manual_required=True) with the manual-removal
    instructions + a one-use magic link when available. force_local=true
    (or confirm_manual_removed=true) cleans the local rows only after the
    user confirms the manual removal on the Unstoppable website."""
    data = request.json or {}
    domain_id = data.get('domain_id')
    if not domain_id:
        return jsonify({'success': False, 'error': 'domain_id required'}), 400
    force_local = bool(data.get('force_local') or data.get('confirm_manual_removed'))
    if not UD_MARKET.is_configured():
        return jsonify({'success': False, 'error': 'UNSTOPPABLE_API_KEY missing'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id, domain_name FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        name = (row['domain_name'] or '').lower()
        # Local state first: external lazy listings live in ud_sync
        # (pending_external / external) and/or marketplace_listings 'Unstoppable'.
        ud_row = cursor.execute(
            "SELECT 1 FROM ud_sync WHERE domain_name = ?", (name,)).fetchone()
        ml_row = cursor.execute(
            "SELECT listing_status FROM marketplace_listings WHERE domain_id = ? AND marketplace = 'Unstoppable'",
            (row['id'],)).fetchone()
        has_local = bool(ud_row) or bool(ml_row and str(ml_row['listing_status'] or '').lower()
                                       in ('active', 'open', 'listed', 'live', 'pending'))
        try:
            if force_local:
                # Explicit user confirmation: the remote listing was already
                # removed manually on Unstoppable -> local cleanup only.
                _mirror_unstoppable_domain(cursor, row['id'], name, None)
                conn.commit()
                return jsonify({'success': True, 'domain': name, 'status': 'force_local',
                                'message': f"Unstoppable local records cleaned for {name} (force_local)"})
            listing = UD_MARKET.get_domain_listing(name)
        except UnstoppableOutsideAccountError:
            if not has_local:
                # Outside the account + no local record: nothing to cancel and
                # nothing to clean - honest 'absent', no false 'cancelled'.
                return jsonify({'success': True, 'domain': name, 'status': 'outside_account',
                                'message': (f"Unstoppable: {name} is outside the account - "
                                            f"no local listing record, nothing to cancel.")})
            # External / unmanaged listing with a live local record: the API
            # cancellation is impossible. Keep the local mirror untouched and
            # answer an explicit manual action (magic link best-effort, never
            # logged).
            magic_url = None
            try:
                au = UD_MARKET._action("ud_authenticated_url_get", {"path": "/list"}, timeout=15)
                if isinstance(au, dict) and au.get("url"):
                    magic_url = str(au["url"])
            except Exception:
                magic_url = None
            return jsonify({
                'success': False, 'status': 'manual', 'manual_required': True, 'domain': name,
                'magic_url': magic_url,
                'error': ('External/unmanaged Unstoppable listing cannot be cancelled via API automatically. '
                          'Remove it in your Unstoppable dashboard (or pass force_local=true after manual removal).'),
                'message': (f"Manual removal required for {name}: open the Unstoppable dashboard "
                            f"(magic link if provided) > Domains > {name} > Marketplace, cancel the "
                            f"listing there, then re-run with force_local=true to clean the CRM.")
            })
        except Exception as e:
            # Network / auth / other API errors: surface them, local rows untouched.
            return jsonify({'success': False, 'error': str(e)[:200]}), 502
        if listing is not None and listing.get('id') is not None:
            try:
                UD_MARKET.cancel_marketplace_listing(listing['id'])
            except RuntimeError as e:
                # The live get just proved the domain is in the account: a
                # cancel refusal saying the listing is already gone is a
                # genuine 'already absent' (race) -> proceed to local cleanup.
                cmsg = str(e).lower()
                if not any(k in cmsg for k in
                           ('not found', 'not listed', 'introuvable', "n'existe pas",
                            'already cancelled', 'no listing')):
                    return jsonify({'success': False, 'error': str(e)[:200]}), 502
            _mirror_unstoppable_domain(cursor, row['id'], name, None)
            conn.commit()
            return jsonify({'success': True, 'domain': name,
                            'message': f"Unstoppable listing cancelled for {name}"})
        # Domain in the account with no active (cancellable) listing: the API
        # confirms there is nothing to cancel -> clean the stale local mirror.
        if has_local:
            _mirror_unstoppable_domain(cursor, row['id'], name, None)
            conn.commit()
            return jsonify({'success': True, 'domain': name, 'status': 'already_absent',
                            'message': f"Unstoppable: no active listing for {name} (local mirror cleaned)"})
        return jsonify({'success': True, 'domain': name, 'status': 'already_absent',
                        'message': f"Unstoppable: no active listing for {name}"})
    finally:
        conn.close()


@bp.route('/api/omni/list_everywhere/<int:domain_id>', methods=['POST'])
def api_omni_list_everywhere(domain_id):
    """1-Click Action on a domain: pushes all the Marketplace TXTs (via Cloudflare API if the domain is CF,
    otherwise via Registrar API) + lists on all the chosen marketplaces + optionally enables Purelymail Catch-All
    (Catch-All always ignored/blocked if the domain is on Cloudflare)."""
    data = request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        res = _omni_list_single_domain(
            conn,
            domain,
            target_mps=data.get('marketplaces'),
            buy_now=data.get('buy_now_price'),
            min_offer=data.get('min_offer'),
            floor_price=data.get('floor_price'),
            enable_catchall=bool(data.get('enable_catchall', False))
        )
        if not res.get('success'):
            return jsonify(res), 400
        return jsonify({
            **res,
            'message': f"{domain['domain_name']} synced and listed on {', '.join(res['marketplaces'])} at ${res['buy_now_price']:,.0f}"
                       + (" (TXT via Cloudflare, NS locked)" if res['is_cloudflare'] else "")
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/omni/sync_prices/<int:domain_id>', methods=['POST'])
def api_omni_sync_prices(domain_id):
    """Propagates in 1 click the prices (Buy Now / Min Offer / Floor) of a domain to all its active marketplaces."""
    data = request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        active_mps = [m.strip().lower() for m in (domain.get('marketplaces') or '').split(',') if m.strip()]
        if not active_mps:
            active_mps = list(MARKETPLACE_KEYS)
        res = _omni_list_single_domain(
            conn,
            domain,
            target_mps=active_mps,
            buy_now=data.get('buy_now_price'),
            min_offer=data.get('min_offer'),
            floor_price=data.get('floor_price'),
            enable_catchall=False
        )
        if not res.get('success'):
            return jsonify(res), 400
        return jsonify({
            **res,
            'message': f"Price (${res['buy_now_price']:,.0f}) propagated on {', '.join(res['marketplaces'])} for {domain['domain_name']}"
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/omni/bulk_list', methods=['POST'])
def api_omni_bulk_list():
    """Bulk 1-Click Action - asynchronous (returns job_id, tracked via GET /api/jobs/<job_id>)."""
    data = request.json or {}
    domain_ids = data.get('domain_ids') or []
    if not domain_ids:
        return jsonify({'success': False, 'error': 'domain_ids required'}), 400
    if 'marketplaces' in data and data.get('marketplaces') is not None:
        raw_mps = data.get('marketplaces')
        if not isinstance(raw_mps, list):
            return jsonify({'success': False, 'error': 'marketplaces must be an array'}), 400
        target_mps = [str(m).lower().strip() for m in raw_mps if str(m).strip()]
        if not target_mps:
            return jsonify({'success': False, 'error': 'Select at least one marketplace'}), 400
    else:
        target_mps = list(MARKETPLACE_KEYS)
    enable_catchall = bool(data.get('enable_catchall', False))
    # P2: identity = same domains + same order-independent marketplaces + catchall.
    # repr() of each sorted tuple is collision-free: a single element containing
    # ':' or ',' cannot forge a different scope (or cross a field boundary).
    fp = 'omni_bulk_list:%s:%s:%s' % (
        repr(tuple(sorted(str(d) for d in domain_ids))),
        repr(tuple(sorted(str(m) for m in target_mps))),
        '1' if enable_catchall else '0')
    try:
        job_id = _job_start(_run_omni_bulk_list, domain_ids, target_mps, enable_catchall,
                            job_type='omni_bulk_list', fingerprint=fp)
    except _JobRejectedError as e:
        return _job_rejected_response(e)
    return jsonify({'success': True, 'async': True, 'job_id': job_id})

