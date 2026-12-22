# -*- coding: utf-8 -*-
"""Blueprint dns: per-domain DNS manager (base NS, nameservers, registry record) - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from registrars import RegistrarManager
from app import CLOUDFLARE, DNS_PRESETS, MARKETPLACE_DISPLAY, MARKETPLACE_KEYS, MARKETPLACE_PRESETS, _atom_premium_lock_error, _cf_lock_error, _cf_ns_change_blocked, _cloudflare_locked, _is_atom_nameserver_set, _is_atom_premium_active, _live_ns, _marketplace_txt, _mask_log_secrets, _non_cf_provider_for_ns, _ns_locked_error, _parking_marketplace, _push_ns, _restore_to_base_ns, app, audit_dns, get_db, notify_dns_event, row_to_dict, send_error_alert

bp = Blueprint('dns', __name__)

@bp.route('/api/dns/manager/<int:domain_id>', methods=['GET'])
def api_dns_manager(domain_id):
    """Get complete DNS info for a domain: current NS, DNS presets, records, API status."""
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404
        domain = row_to_dict(d)

        # Get registrar adapter info + detailed status
        adapter = RegistrarManager.get_adapter(domain['registrar'])
        api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured', 'message': 'API keys not configured'}
        api_live_ok = api_status.get('status') == 'ok'

        # Try to fetch REAL NS + records from the registrar API when connected
        current_ns = [ns.strip() for ns in (domain.get('current_nameservers') or '').split(',') if ns.strip()]
        api_ns = []
        api_records = []
        live_error = None

        if api_live_ok:
            try:
                if hasattr(adapter, 'list_nameservers'):
                    api_ns = adapter.list_nameservers(domain['domain_name']).get('nameservers', [])
                else:
                    api_ns = adapter.get_domain_info(domain['domain_name']).get('nameservers', [])
            except Exception as e:
                live_error = str(e)[:150]
            try:
                if hasattr(adapter, 'list_dns_records'):
                    api_records = adapter.list_dns_records(domain['domain_name']).get('records', [])
            except Exception:
                pass  # records are optional — NS are the priority

        # Use API NS if available, fallback to DB
        final_ns = [ns.strip() for ns in (api_ns or current_ns) if ns.strip()]

        # Get DNS audit logs (recent records operations)
        cursor.execute("""
            SELECT * FROM dns_audit_logs
            WHERE domain_id = ?
            ORDER BY timestamp DESC
            LIMIT 20
        """, (domain_id,))
        audit_logs = [row_to_dict(r) for r in cursor.fetchall()]

        # Detect active marketplace from current NS (match ANY known NS)
        active_marketplaces = set()
        if final_ns:
            for mp_name, known_ns in MARKETPLACE_PRESETS.items():
                ns_set = set(ns.lower() for ns in final_ns)
                if any(k.lower() in ns_set for k in known_ns):
                    active_marketplaces.add(mp_name)

        # Also read marketplaces from DB column
        db_mps = domain.get('marketplaces', '').split(',') if domain.get('marketplaces') else []
        for m in db_mps:
            m = m.strip()
            if m:
                active_marketplaces.add(m)

        # Also check API listing status for Unstoppable domains
        if api_live_ok and hasattr(adapter, 'get_domain_info'):
            try:
                dom_info = adapter.get_domain_info(domain['domain_name'])
                listing = dom_info.get('listing')
                if listing and listing.get('status') in ('open', 'open-not-signed'):
                    active_marketplaces.add('afternic')
            except Exception:
                pass

        active_marketplaces = sorted(active_marketplaces)
        active_marketplaces = [m.strip() for m in active_marketplaces if m.strip()]

        return jsonify({
            'success': True,
            'domain': {
                'domain_name': domain['domain_name'],
                'current_nameservers': final_ns,
                'api_nameservers': api_ns if api_live_ok else None,
                'api_records': api_records if api_live_ok else None,
                'live_error': live_error,
                'dns_configured': bool(domain.get('dns_configured')),
                'api_status': api_status,
                'registrar': domain['registrar'],
                'deep_link': adapter.get_deep_link(domain['domain_name']),
                'active_marketplaces': active_marketplaces,
                'marketplaces_db': domain.get('marketplaces', ''),
                'base_nameservers': domain.get('base_nameservers', ''),
                'parked_on': _parking_marketplace(final_ns),
            },
            'presets': DNS_PRESETS,
            'marketplace_presets': MARKETPLACE_PRESETS,
            'txt_config': {mp: bool(_marketplace_txt(mp)) for mp in MARKETPLACE_KEYS},
            'audit_logs': audit_logs
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        send_error_alert(f"Server error DNS manager - domain #{domain_id}", traceback.format_exc()[:1500])
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/dns/nameservers/<int:domain_id>', methods=['PUT'])
def api_dns_set_nameservers(domain_id):
    """
    Set nameservers for a domain. Never returns 500 for API failures:
    - API ok       → push via registrar API + verify by read-back
    - API failure  → save locally, return MANUAL_ASSISTED + deep link + email alert
    - Not configured → save locally, return MANUAL_ASSISTED + deep link
    """
    data = request.json or {}
    nameservers = [ns.strip() for ns in (data.get('nameservers') or []) if isinstance(ns, str) and ns.strip()]
    preset_name = data.get('preset_name')

    if not nameservers:
        return jsonify({'error': 'Nameservers required'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT domain_name, registrar, dns_provider, current_nameservers, base_nameservers, ns_locked, records_unlocked FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404

        _cf_name, _ns_blk, _ns_reason = _cf_ns_change_blocked(cursor, domain_id)
        if _ns_blk:
            if _ns_reason in ('cf_locked', 'cf_unverified'):
                return _cf_lock_error(_cf_name)
            return _ns_locked_error(d['domain_name'])

        # Atom Premium exclusivity lock: must stay on atom.com nameservers.
        if _is_atom_premium_active(cursor, d['domain_name']) and not _is_atom_nameserver_set(nameservers):
            return _atom_premium_lock_error(d['domain_name'])

        domain_name = d['domain_name']
        old_ns = d['current_nameservers'] or ''
        ns_str = ",".join(nameservers)
        adapter = RegistrarManager.get_adapter(d['registrar'])
        cur_db_ns = [ns.strip() for ns in old_ns.split(',') if ns.strip()]

        # Detect marketplace from nameservers (any known parking NS set)
        detected_marketplace = _parking_marketplace(nameservers)

        api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}

        if api_status.get('status') == 'ok':
            # Push via API first - only mutate domains table after confirmed API success
            try:
                ns_res = adapter.set_nameservers(domain_name, nameservers)
                if isinstance(ns_res, dict) and ns_res.get('success') is False:
                    raise RuntimeError(str(ns_res.get('error') or ns_res.get('message') or 'Registrar rejected nameserver update'))
                # Capture base NS (current non-parking NS) before overwriting with a parking preset
                if cur_db_ns and not _parking_marketplace(cur_db_ns) and not (d['base_nameservers'] or '').strip():
                    cursor.execute("UPDATE domains SET base_nameservers = ? WHERE id = ?", (old_ns, domain_id))
                was_cf_prov = ((d['dns_provider'] or '').strip().lower() == 'cloudflare')
                if was_cf_prov and not RegistrarManager.is_cloudflare_ns(nameservers):
                    new_dns_prov = _non_cf_provider_for_ns(nameservers, d['registrar'] or '')
                    cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = ?, dns_configured = 1 WHERE id = ?",
                                   (ns_str, new_dns_prov, domain_id))
                elif RegistrarManager.is_cloudflare_ns(nameservers):
                    cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = 'Cloudflare', dns_configured = 1 WHERE id = ?",
                                   (ns_str, domain_id))
                else:
                    cursor.execute("UPDATE domains SET current_nameservers = ?, dns_configured = 1 WHERE id = ?", (ns_str, domain_id))
                if detected_marketplace:
                    cursor.execute("SELECT marketplaces FROM domains WHERE id = ?", (domain_id,))
                    old_mkt = (cursor.fetchone() or (None,))[0] or ''
                    mp_set = set(m.strip() for m in old_mkt.split(',') if m.strip())
                    mp_set.add(detected_marketplace)
                    cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?",
                                   (','.join(sorted(mp_set)), domain_id))
                conn.commit()
                audit_dns(conn, domain_id, 'nameservers_updated', d['registrar'],
                          {"nameservers": nameservers, "preset": preset_name, "old": old_ns, "via": "api"}, 'success')
                # Verify by read-back (best effort)
                verified = False
                actual_ns = []
                try:
                    if hasattr(adapter, 'list_nameservers'):
                        actual_ns = adapter.list_nameservers(domain_name).get('nameservers', [])
                    else:
                        actual_ns = adapter.get_domain_info(domain_name).get('nameservers', [])
                    verified = sorted(actual_ns) == sorted(nameservers)
                except Exception:
                    verified = False  # write OK, read-back not possible
                return jsonify({
                    'success': True,
                    'message': f'Nameservers -> {preset_name or "custom"} via {d["registrar"]} API',
                    'nameservers': nameservers,
                    'verified': verified,
                    'actual_nameservers': actual_ns,
                    'preset_name': preset_name,
                    'detected_marketplace': detected_marketplace
                })
            except Exception as api_err:
                err_msg = _mask_log_secrets(str(api_err))
                print(f"[DNS NS API ERROR] {domain_name}: {err_msg}")
                audit_dns(conn, domain_id, 'nameservers_updated', d['registrar'],
                          {"nameservers": nameservers, "preset": preset_name, "old": old_ns,
                           "via": "api_failed", "error": err_msg[:200]}, 'failed')
                send_error_alert(f"DNS NS push failed - {domain_name}",
                                 f"Registrar: {d['registrar']}\nDomain: {domain_name}\nError: {err_msg}\nTarget NS: {ns_str}\nObserved NS: {old_ns}")
                return jsonify({
                    'success': True,
                    'mode': 'MANUAL_ASSISTED',
                    'message': f"API {d['registrar']} failed: {err_msg[:100]}. CRM observed NS unchanged - apply manually.",
                    'api_error': err_msg[:200],
                    'nameservers': nameservers,
                    'current_nameservers': cur_db_ns,
                    'preset_name': preset_name,
                    'detected_marketplace': detected_marketplace,
                    'deep_link': adapter.get_deep_link(domain_name)
                })
        else:
            # Manual mode (key missing / invalid / unreachable): do NOT falsify DB observed NS
            audit_dns(conn, domain_id, 'nameservers_updated', d['registrar'],
                      {"nameservers": nameservers, "preset": preset_name, "old": old_ns, "via": "manual"}, 'pending')
            return jsonify({
                'success': True,
                'mode': 'MANUAL_ASSISTED',
                'message': api_status.get('message', f"Registrar {d['registrar']} not connected. CRM observed NS unchanged - apply manually."),
                'api_status': api_status.get('status'),
                'api_detail': api_status.get('detail', ''),
                'nameservers': nameservers,
                'current_nameservers': cur_db_ns,
                'preset_name': preset_name,
                'detected_marketplace': detected_marketplace,
                'deep_link': adapter.get_deep_link(domain_name)
            })
    except Exception as e:
        import traceback
        traceback.print_exc()
        safe_err = _mask_log_secrets(str(e))
        send_error_alert(f"Server error DNS NS - domain #{domain_id}", _mask_log_secrets(traceback.format_exc()[:1500]))
        return jsonify({'error': safe_err}), 500
    finally:
        conn.close()


@bp.route('/api/dns/restore_base/<int:domain_id>', methods=['POST'])
def api_dns_restore_base(domain_id):
    """Revert a domain to its registrar base NS (undo marketplace parking)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404
        _cf_name, _ns_blk, _ns_reason = _cf_ns_change_blocked(cursor, domain_id)
        if _ns_blk:
            if _ns_reason in ('cf_locked', 'cf_unverified'):
                return _cf_lock_error(_cf_name)
            return _ns_locked_error(d['domain_name'])
        # Atom Premium exclusivity lock: restoring non-Atom base NS is blocked.
        base_list = [n.strip() for n in (d['base_nameservers'] or '').split(',') if n.strip()]
        if _is_atom_premium_active(cursor, d['domain_name']) and not _is_atom_nameserver_set(base_list):
            return _atom_premium_lock_error(d['domain_name'])
        domain = row_to_dict(d)
        adapter = RegistrarManager.get_adapter(domain['registrar'])
        api_status = adapter.check_api_status() if adapter.is_configured() else {'status': 'not_configured'}
        steps = []
        ok, base_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, steps)
        if not ok and note in ("no_base", "ud_default_failed"):
            return jsonify({
                'success': False,
                'error': steps[-1]['detail'] if steps else "Unable to restore base nameservers",
                'steps': steps,
                'deep_link': adapter.get_deep_link(domain['domain_name'])
            }), 500
        _dl = None if ok else adapter.get_deep_link(domain['domain_name'])
        notify_dns_event("Base NS restoration", domain['domain_name'], steps, _dl)
        return jsonify({
            'success': True,
            'message': 'Base NS restored' + ('' if ok else ' (manual mode — apply in the console)'),
            'nameservers': base_ns,
            'parked_on': None,
            'steps': steps,
            'deep_link': _dl
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        safe_err = _mask_log_secrets(str(e))
        send_error_alert(f"Server error restore NS - domain #{domain_id}", _mask_log_secrets(traceback.format_exc()[:1500]))
        return jsonify({'error': safe_err}), 500
    finally:
        conn.close()


@bp.route('/api/dns/base_ns/<int:domain_id>', methods=['PUT'])
def api_dns_set_base_ns(domain_id):
    """Explicitly set the 'home' base NS for a domain (used by restore/park flows)."""
    data = request.json or {}
    ns = data.get('nameservers')
    if isinstance(ns, list):
        ns_list = [n.strip() for n in ns if isinstance(n, str) and n.strip()]
    else:
        ns_list = [n.strip() for n in (ns or '').split(',') if n.strip()]

    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT domain_name, ns_locked, records_unlocked FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404
        _cf_name, _ns_blk, _ns_reason = _cf_ns_change_blocked(cursor, domain_id)
        if _ns_blk:
            if _ns_reason in ('cf_locked', 'cf_unverified'):
                return _cf_lock_error(_cf_name)
            return _ns_locked_error(d['domain_name'])
        cursor.execute("UPDATE domains SET base_nameservers = ? WHERE id = ?", (",".join(ns_list), domain_id))
        conn.commit()
        audit_dns(conn, domain_id, 'base_ns_set', d['domain_name'], {'ns': ns_list}, 'success')
        return jsonify({'success': True, 'base_nameservers': ns_list,
                        'message': f'Base NS stored for {d["domain_name"]}: {", ".join(ns_list) or "(empty)"}'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/dns/records/<int:domain_id>', methods=['POST'])
def api_dns_add_record(domain_id):
    """Add a DNS record via API (Cloudflare API if domain is on CF, else Registrar API) or manual."""
    data = request.json or {}
    record_type = data.get('type', 'TXT').upper()
    host = data.get('host', '@')
    value = data.get('value', '')
    ttl = int(data.get('ttl', 300))

    if not value:
        return jsonify({'error': 'Record value required'}), 400

    if record_type not in ('TXT', 'CNAME', 'A', 'MX', 'AAAA', 'NS'):
        return jsonify({'error': f'Unsupported record type: {record_type}'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404

        domain = row_to_dict(d)
        domain_name = d['domain_name']
        _, is_on_cf = _cloudflare_locked(cursor, domain_id)

        # --- Cloudflare domain branch. NS records are strictly locked on a
        # CF zone (delegation is managed on Cloudflare) - ALWAYS, even with
        # records_unlocked=1. With records_unlocked=0 only non-SPF TXT
        # verification records may be written (TXT-only mode, P0 contract).
        # With records_unlocked=1 the operator may write A/CNAME/MX/AAAA/TXT
        # - exclusively via the Cloudflare API, never via the registrar. ---
        if is_on_cf:
            if record_type == 'NS':
                return jsonify({
                    'error': f"NS records are strictly locked on {domain_name} (Cloudflare zone delegation)."
                }), 403
            recs_unlocked = int(d['records_unlocked'] or 0) == 1
            if not recs_unlocked:
                if record_type == 'MX' or (record_type == 'TXT' and 'v=spf1' in value.lower()):
                    return jsonify({
                        'error': f'Forbidden: {domain_name} is on Cloudflare. Catch-All / MX is managed manually in Cloudflare.'
                    }), 403
                if record_type != 'TXT':
                    return jsonify({
                        'success': False,
                        'error': (f'Forbidden: {domain_name} is a Cloudflare-protected domain. '
                                  f'Nameservers and non-TXT records are strictly locked (TXT verification records only).')
                    }), 403
            if not CLOUDFLARE.is_configured():
                return jsonify({'error': 'Cloudflare API not configured in .env'}), 400
            zone = CLOUDFLARE.find_zone(domain_name)
            if not zone:
                return jsonify({'error': f'Cloudflare zone not found for {domain_name}'}), 404
            full_name = CLOUDFLARE._qualify_record_name(domain_name, host)
            rec = CLOUDFLARE.add_record(zone['id'], record_type, full_name, value, proxied=False, ttl=ttl)
            audit_dns(conn, domain_id, 'dns_record_added', 'Cloudflare',
                      {"type": record_type, "host": host, "value": value, "ttl": ttl, "via": "cloudflare_api"}, 'success')
            return jsonify({
                'success': True,
                'message': f'DNS {record_type} record for {host} added via Cloudflare API (NS locked)',
                'record': rec,
                'api_success': True,
                'api_status': 'ok',
                'steps': [{'step': 'cf_record', 'status': 'ok', 'detail': f'{record_type} {full_name} = {value}'}]
            })

        # --- ns_locked fail-closed (registrar path): non-TXT writes require
        # records_unlocked; TXT verification records stay allowed. ---
        if record_type != 'TXT' and int(d['ns_locked'] or 0) == 1 and int(d['records_unlocked'] or 0) == 0:
            return _ns_locked_error(domain_name)

        adapter = RegistrarManager.get_adapter(d['registrar'])
        auto_restore = bool(data.get('auto_restore_base', False))
        repark = bool(data.get('repark', True))

        # --- Parking guard: external NS (marketplace) -> restore base NS before touching the zone ---
        parked_on = ""
        flow_steps = []
        cur_ns, api_status = _live_ns(domain, adapter)
        parked_on = _parking_marketplace(cur_ns)
        if parked_on and not auto_restore:
            return jsonify({
                'success': False,
                'parked_on': parked_on,
                'can_auto_restore': True,
                'message': f"Domain parked on {MARKETPLACE_DISPLAY.get(parked_on, parked_on)} (external NS) - restore the base NS before adding a record."
            }), 409
        if parked_on and auto_restore:
            ok, new_ns, note = _restore_to_base_ns(conn, domain, adapter, api_status, flow_steps)
            if not ok and 'unstoppable' in (domain.get('registrar') or '').lower():
                return jsonify({'success': False, 'error': 'Base NS restoration failed (external UD zone)',
                                'steps': flow_steps, 'deep_link': adapter.get_deep_link(domain_name)}), 500

        api_success = False
        api_error = None
        if api_status.get('status') == 'ok':
            try:
                adapter.add_dns_record(domain_name, record_type, host, value, ttl)
                api_success = True
            except Exception as api_err:
                api_error = str(api_err)
                print(f"[DNS Record API ERROR] {domain_name}: {api_error}")
                send_error_alert(f"DNS record push failed - {domain_name}",
                                 f"Registrar: {d['registrar']}\nRecord: {record_type} {host} = {value}\nError: {api_error}")

        # --- Re-apply parking NS after the record was added (if we restored before) ---
        reparked = False
        if parked_on and auto_restore and repark and parked_on in DNS_PRESETS:
            preset_ns = DNS_PRESETS[parked_on]['nameservers']
            pushed, _err = _push_ns(domain, adapter, preset_ns, api_status, flow_steps, 'repark_ns')
            reparked = bool(pushed)
            final_ns = preset_ns if (pushed or api_status.get('status') != 'ok') else (new_ns or cur_ns)
            cursor.execute("UPDATE domains SET current_nameservers = ? WHERE id = ?", (",".join(final_ns), domain_id))
            mkt = set(m.strip() for m in (domain.get('marketplaces') or '').split(',') if m.strip())
            mkt.add(parked_on)
            cursor.execute("UPDATE domains SET marketplaces = ? WHERE id = ?", (",".join(sorted(mkt)), domain_id))
            conn.commit()

        audit_dns(conn, domain_id, 'dns_record_added', d['registrar'],
                  {"type": record_type, "host": host, "value": value, "ttl": ttl,
                   "via": "api" if api_success else ("api_failed" if api_error else "manual"),
                   "restored_from_parking": parked_on or None},
                  'success' if api_success else 'failed' if api_error else 'pending')

        if api_success:
            msg = f'DNS {record_type} record for {host} pushed via {d["registrar"]} API'
        elif api_error:
            msg = f'API {d["registrar"]} failed: {api_error[:80]}. Record stored locally - apply manually.'
        else:
            msg = f'{api_status.get("message", "API not connected")}. Record stored locally - apply manually.'
        if parked_on and auto_restore:
            msg += ' (base NS restored' + (', re-parking applied' if reparked else ', re-parking to verify') + ')'

        return jsonify({
            'success': True,
            'message': msg,
            'record': {"type": record_type, "host": host, "value": value, "ttl": ttl},
            'api_success': api_success,
            'api_error': api_error,
            'api_status': api_status.get('status'),
            'restored_from_parking': parked_on or None,
            'reparked': reparked,
            'steps': flow_steps,
            'deep_link': adapter.get_deep_link(domain_name) if not api_success else None
        })
    except Exception as e:
        import traceback
        traceback.print_exc()
        send_error_alert(f"Server error DNS record - domain #{domain_id}", traceback.format_exc()[:1500])
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/dns/records/<int:domain_id>', methods=['GET'])
def api_dns_list_records(domain_id):
    """List DNS audit logs for a domain."""
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            SELECT * FROM dns_audit_logs
            WHERE domain_id = ? AND action_type = 'dns_record_added'
            ORDER BY timestamp DESC
            LIMIT 50
        """, (domain_id,))
        records = [row_to_dict(r) for r in cursor.fetchall()]
        return jsonify({'success': True, 'records': records})
    except Exception as e:
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()

