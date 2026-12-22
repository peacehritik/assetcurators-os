# -*- coding: utf-8 -*-
"""Blueprint registrars: sync providers, status, detect, nameservers, DNS record, import, availability, renewal arbitrage - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from datetime import date
from datetime import datetime
from registrars import RegistrarManager
import time
from app import CLOUDFLARE, _RENEWAL_ARBITRAGE_CACHE, _archive_inherit_for_new_import, _auto_merge_archive_into_active_row, _cf_lock_error, _cf_ns_change_blocked, _cloudflare_locked, _lookup_new_domain_data, _non_cf_provider_for_ns, _ns_locked_error, _parking_marketplace, _renewal_cost_for_tld, _sync_dns_state, app, audit_dns, get_db, normalize_domain_name

bp = Blueprint('registrars', __name__)

@bp.route('/api/registrar/lookup_new_domain', methods=['GET', 'POST'])
def api_registrar_lookup_new_domain():
    """Live discovery of a domain (100% read-only, zero DB writes).
    GET ?domain=example.com  or  POST {"domain_name": "example.com"}."""
    if request.method == 'POST':
        data = request.get_json() or {}
        raw = data.get('domain_name') or data.get('domain') or ''
    else:
        raw = request.args.get('domain') or request.args.get('domain_name') or ''
    domain_name = normalize_domain_name(raw)
    if not domain_name:
        return jsonify({'error': 'Invalid domain name (letters/digits/hyphens + TLD required)'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT id FROM domains WHERE domain_name = ?", (domain_name,)).fetchone()
    finally:
        conn.close()
    info = _lookup_new_domain_data(domain_name)
    info['success'] = True
    info['already_in_crm'] = bool(row)
    return jsonify(info)


@bp.route('/api/registrar/discover_untracked', methods=['GET'])
def api_registrar_discover_untracked():
    """READ-ONLY scan of the domains in the configured registrar accounts that are
    not yet in portfolio.db (new purchases). Ignores expired domains."""
    today = date.today().isoformat()
    conn = get_db()
    try:
        cursor = conn.cursor()
        existing = {r[0].lower() for r in cursor.execute("SELECT domain_name FROM domains").fetchall()}
    finally:
        conn.close()
    found, scanned, errors = [], {}, []
    for ad in RegistrarManager.get_all_configured_adapters():
        try:
            items = ad.list_portfolio_domains() or []
        except Exception as e:
            errors.append({'registrar': ad.name, 'error': str(e)[:140]})
            continue
        scanned[ad.name] = len(items)
        for it in items:
            name = str(it.get('domain_name') or '').strip().lower()
            if not name or name in existing:
                continue
            exp = it.get('expiration_date')
            if exp and str(exp)[:10] < today:
                continue  # expired domain: ignored
            tld = '.' + name.split('.')[-1]
            ns = [n for n in (it.get('nameservers') or []) if n]
            found.append({
                'domain_name': name,
                'tld': tld,
                'registrar': ad.name,
                'expiration_date': exp,
                'nameservers': ns,
                'is_cloudflare': bool(RegistrarManager.is_cloudflare_ns(ns)),
                'renewal_cost': _renewal_cost_for_tld(tld),
            })
    found.sort(key=lambda x: x['domain_name'])
    return jsonify({'success': True, 'found': found, 'total': len(found),
                    'scanned': scanned, 'errors': errors})


@bp.route('/api/registrar/sync_provider', methods=['POST'])
def api_registrar_sync_provider():
    """Imports and syncs the domains of a specific registrar (Spaceship, Dynadot, Namecheap, Unstoppable, Porkbun, GoDaddy)."""
    data = request.json or {}
    provider = (data.get('provider') or '').strip()
    if not provider:
        return jsonify({'success': False, 'error': 'provider parameter required'}), 400

    adapter = RegistrarManager.get_adapter(provider)
    if not adapter.is_configured():
        return jsonify({
            'success': False,
            'error': f"Registrar {provider} is not configured in .env"
        }), 400

    conn = get_db()
    cursor = conn.cursor()
    imported = 0
    updated = 0
    merged = 0
    cf_detected = 0
    now_iso = datetime.now().isoformat()
    try:
        remote_domains = adapter.list_portfolio_domains()
        for item in remote_domains:
            name = normalize_domain_name(item.get("domain_name") or "")
            if not name:
                continue
            exp_date = item.get("expiration_date")
            # Scope guard: an expired domain (expiration_date < today) is never (re)imported.
            if exp_date and str(exp_date)[:10] < date.today().isoformat():
                continue
            ns_list = [n.strip() for n in (item.get("nameservers") or []) if n and n.strip()]
            ns_str = ",".join(ns_list)
            is_cf = RegistrarManager.is_cloudflare_ns(ns_list)
            if is_cf:
                cf_detected += 1

            row = cursor.execute(
                "SELECT id, buy_now_price, current_nameservers, base_nameservers, dns_provider, ns_locked, expiration_date FROM domains WHERE domain_name = ?",
                (name,)
            ).fetchone()
            if row:
                did = row["id"]
                new_ns = ns_str or row["current_nameservers"] or ""
                final_ns_list = [n.strip() for n in new_ns.split(",") if n.strip()]
                was_cf = ((row["dns_provider"] or "").strip().lower() == "cloudflare")
                is_cf_final = is_cf or RegistrarManager.is_cloudflare_ns(final_ns_list) or was_cf
                dns_prov = "Cloudflare" if is_cf_final else (row["dns_provider"] or adapter.name)
                base_ns = row["base_nameservers"] or ""
                if final_ns_list and not is_cf_final and not _parking_marketplace(final_ns_list):
                    base_ns = ",".join(final_ns_list)
                # Safe default on first Cloudflare detection only; never overwrite user's ns_locked=0 -> 1.
                new_ns_locked = 1 if (is_cf_final and not was_cf) else int(row["ns_locked"] or 0)
                cursor.execute(
                    """UPDATE domains SET registrar = ?, expiration_date = COALESCE(?, expiration_date),
                       current_nameservers = ?, base_nameservers = ?, dns_provider = ?,
                       ns_locked = ?,
                       dns_configured = CASE WHEN ? != '' THEN 1 ELSE dns_configured END,
                       api_synced = 1, last_sync_date = ? WHERE id = ?""",
                    (adapter.name, exp_date, new_ns, base_ns, dns_prov, new_ns_locked, new_ns, now_iso, did)
                )
                updated += 1
                # Automatic restore of archived prices after renewal (anti-loop).
                if _auto_merge_archive_into_active_row(conn, cursor, row, name, is_cf_final):
                    merged += 1
            else:
                tld = "." + name.split(".")[-1]
                dns_prov = "Cloudflare" if is_cf else adapter.name
                base_ns = ns_str if (ns_list and not is_cf and not _parking_marketplace(ns_list)) else ""
                base_row = {
                    "domain_name": name, "tld": tld, "category": "Brandable",
                    "jev_decision": "REVIEW", "jev_confidence": 0.75, "status": "Actif",
                    "registrar": adapter.name, "expiration_date": exp_date,
                    "current_nameservers": ns_str, "base_nameservers": base_ns,
                    "dns_provider": dns_prov, "dns_configured": 1 if ns_str else 0,
                    "ns_locked": 1 if is_cf else 0,
                    "api_synced": 1, "last_sync_date": now_iso,
                }
                # Inherits archived prices/metadata if the domain was in the archive.
                base_row.update(_archive_inherit_for_new_import(cursor, name, is_cf))
                keys = list(base_row.keys())
                cursor.execute(
                    "INSERT INTO domains (%s) VALUES (%s)" % (
                        ", ".join(keys), ", ".join(["?"] * len(keys))),
                    [base_row[k] for k in keys]
                )
                imported += 1
        conn.commit()
        return jsonify({
            'success': True,
            'provider': adapter.name,
            'imported': imported,
            'updated': updated,
            'merged': merged,
            'cloudflare_locked': cf_detected,
            'message': f"{adapter.name} synced: {imported} new, {updated} updated, {merged} archive merged ({cf_detected} on Cloudflare)."
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/status')
def api_registrar_status():
    return jsonify({'registrars': RegistrarManager.get_supported_statuses()})


@bp.route('/api/registrar/status_detail')
def api_registrar_status_detail():
    """
    Detailed live status of all 6 registrar APIs (for the Settings/API panel).
    Returns per-registrar: status, message, detail.
    """
    from registrars import (SpaceshipAdapter, NamecheapAdapter, UnstoppableAdapter,
                            DynadotAdapter, PorkbunAdapter, GoDaddyAdapter)
    adapters = {
        "Spaceship": SpaceshipAdapter(),
        "Namecheap": NamecheapAdapter(),
        "Unstoppable Domains": UnstoppableAdapter(),
        "Dynadot": DynadotAdapter(),
        "Porkbun": PorkbunAdapter(),
        "GoDaddy": GoDaddyAdapter(),
    }
    results = {}
    for name, adapter in adapters.items():
        try:
            results[name] = adapter.check_api_status()
        except Exception as e:
            results[name] = {"status": "error", "message": str(e)[:150]}
    return jsonify({'success': True, 'registrars': results})


@bp.route('/api/registrar/detect_registrar', methods=['POST'])
def api_registrar_detect_registrar():
    """RDAP detection of the registrar of an EXISTING domain.

    Non-destructive by default: domains.registrar is only overwritten when
    it is empty / Unknown / Manual / N/A, or when the request carries an
    explicit confirmation (apply / confirm / force_update = true). On a
    mismatch without confirmation the stored value is PRESERVED and the
    response carries mismatch=true + requires_confirmation=true so the UI
    can ask the investor first. The authoritative RDAP expiration date is
    refreshed in every case (metadata only, safe)."""
    data = request.get_json(silent=True) or {}
    domain_id = data.get('domain_id')
    if domain_id is None:
        return jsonify({'error': 'domain_id required'}), 400
    apply_override = bool(data.get('apply') or data.get('confirm') or data.get('force_update'))
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT domain_name, registrar FROM domains WHERE id = ?", (domain_id,))
        result = cursor.fetchone()
        if not result:
            return jsonify({'error': 'Domain not found'}), 404
        domain_name = result[0]
        current_reg = str(result[1] or '').strip()

        rdap_info = RegistrarManager.query_rdap_authority(domain_name)
        if not rdap_info.get('is_registered'):
            return jsonify({'error': 'Domain not registered or RDAP failed'}), 400

        normalized = RegistrarManager.normalize_registrar_name(rdap_info.get('registrar'))
        exp_date = rdap_info.get('expiration_date')
        # "Known" = already set to something meaningful (not empty/Unknown/Manual/N/A).
        known = bool(current_reg) and current_reg.lower() not in ('unknown', 'manual', 'n/a')
        mismatch = known and current_reg.lower() != str(normalized or '').lower()

        if not known or (mismatch and apply_override):
            # Empty/Unknown/Manual: RDAP is the source of truth. Explicit
            # confirmation: the investor accepted the override.
            cursor.execute("UPDATE domains SET registrar = ?, expiration_date = COALESCE(?, expiration_date), api_synced = 1 WHERE id = ?",
                           (normalized, exp_date, domain_id))
            updated = True
        else:
            # Mismatch without confirmation (or already correct): keep the
            # stored registrar, refresh the RDAP expiration date only.
            cursor.execute("UPDATE domains SET expiration_date = COALESCE(?, expiration_date), api_synced = 1 WHERE id = ?",
                           (exp_date, domain_id))
            updated = False
        conn.commit()

        if not known:
            message = f"Detected registrar: {normalized}"
        elif mismatch and apply_override:
            message = f"Registrar updated to {normalized} (was: {current_reg}) - explicit confirmation"
        elif mismatch:
            message = (f"Registrar mismatch: stored={current_reg}, detected={normalized} "
                       "- use apply=true to override")
        else:
            message = f"Registrar confirmed: {normalized}"
        return jsonify({
            'success': True,
            'message': message,
            'detected_registrar': normalized,
            'current_registrar': current_reg or None,
            'expiration_date': exp_date,
            'updated': updated,
            'mismatch': mismatch,
            'requires_confirmation': bool(mismatch and not apply_override)
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/sync_domain', methods=['POST'])
def api_registrar_sync_domain():
    data = request.get_json(silent=True) or {}
    domain_id = data.get('domain_id')
    if domain_id is None:
        return jsonify({'error': 'domain_id required'}), 400
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT domain_name, registrar FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found', 'domain_id': domain_id}), 404

        adapter = RegistrarManager.get_adapter(d['registrar'])

        # Check API reachability BEFORE attempting sync
        if not adapter.is_configured():
            from registrars import ManualAssistedAdapter
            manual = ManualAssistedAdapter(adapter.name)
            manual_info = manual.get_domain_info(d['domain_name'])
            return jsonify({
                'success': True,
                'mode': 'MANUAL_ASSISTED',
                'message': f"Registrar {d['registrar']} API keys not configured. Use manual mode.",
                'domain_name': d['domain_name'],
                'deep_link': manual_info.get('deep_link'),
                'provider': adapter.name
            })

        if not adapter.is_api_reachable():
            from registrars import ManualAssistedAdapter
            manual = ManualAssistedAdapter(adapter.name)
            manual_info = manual.get_domain_info(d['domain_name'])
            return jsonify({
                'success': True,
                'mode': 'MANUAL_ASSISTED',
                'message': f"Registrar {d['registrar']} API is unreachable. Use manual mode.",
                'domain_name': d['domain_name'],
                'deep_link': manual_info.get('deep_link'),
                'provider': adapter.name
            })

        # API is configured AND reachable — attempt the sync
        try:
            info = adapter.get_domain_info(d['domain_name'])
            ns_list = [ns.strip() for ns in (info.get('nameservers') or []) if ns and ns.strip()]
            ns_str = ",".join(ns_list)
            if not _parking_marketplace(ns_list) and ns_list:
                # Home NS → (re)capture as base. Latest home state wins: if the live
                # read is ever stale (registrar cache), the next sync self-heals it.
                cursor.execute("""UPDATE domains SET expiration_date = ?, current_nameservers = ?,
                                  base_nameservers = ?, api_synced = 1, last_sync_date = ? WHERE id = ?""",
                               (info.get('expiration_date'), ns_str, ns_str, datetime.now().isoformat(), domain_id))
            else:
                cursor.execute("UPDATE domains SET expiration_date = ?, current_nameservers = ?, api_synced = 1, last_sync_date = ? WHERE id = ?", (info.get('expiration_date'), ns_str, datetime.now().isoformat(), domain_id))
            landing = _sync_dns_state(conn, cursor, domain_id, d['domain_name'], ns_list)
            conn.commit()
            return jsonify({'success': True, 'message': 'Synced API', 'nameservers': ns_str or None,
                            'landing_page_url': landing, 'expiration_date': info.get('expiration_date')})
        except Exception as api_err:
            # Auth failed (401) or other API error → fallback to manual
            print(f"[REGISTRAR SYNC WARN] {d['registrar']} API error: {api_err}")
            from registrars import ManualAssistedAdapter
            manual = ManualAssistedAdapter(adapter.name)
            manual_info = manual.get_domain_info(d['domain_name'])
            return jsonify({
                'success': True,
                'mode': 'MANUAL_ASSISTED',
                'message': f"Registrar {d['registrar']} API error: {str(api_err)[:80]}. Use manual mode.",
                'domain_name': d['domain_name'],
                'deep_link': manual_info.get('deep_link'),
                'provider': adapter.name
            })
    except Exception as e:
        import traceback
        traceback.print_exc()
        conn.close()
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/set_nameservers', methods=['POST'])
def api_registrar_set_nameservers():
    data = request.json or {}
    domain_id = data.get('domain_id')
    ns_str = data.get('nameservers', '')
    ns_list = [n.strip() for n in ns_str.split(',') if n.strip()] if ns_str else []

    conn = get_db()
    cursor = conn.cursor()
    d = None
    try:
        cursor.execute("SELECT domain_name, registrar, dns_provider, ns_locked, records_unlocked FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404

        _cf_name, _ns_blk, _ns_reason = _cf_ns_change_blocked(cursor, domain_id)
        if _ns_blk:
            if _ns_reason in ('cf_locked', 'cf_unverified'):
                return _cf_lock_error(_cf_name)
            return _ns_locked_error(d['domain_name'])

        adapter = RegistrarManager.get_adapter(d['registrar'])
        if not adapter.is_configured():
            cursor.execute("UPDATE domains SET current_nameservers = ? WHERE id = ?", (ns_str, domain_id))
            # CON-F5: manual-assisted NS changes are traced like every other
            # one (status pending until the user applies them on the panel).
            audit_dns(conn, domain_id, 'nameservers_updated',
                      d['registrar'] or adapter.name,
                      {'nameservers': ns_list, 'mode': 'manual_assisted'}, 'pending')
            conn.commit()
            return jsonify({'success': True, 'mode': 'MANUAL_ASSISTED', 'deep_link': adapter.get_deep_link(d['domain_name']), 'nameservers': ns_list, 'provider': adapter.name})

        adapter.set_nameservers(d['domain_name'], ns_list)
        was_cf_prov = ((d['dns_provider'] or '').strip().lower() == 'cloudflare')
        if was_cf_prov and not RegistrarManager.is_cloudflare_ns(ns_list):
            new_dns_prov = _non_cf_provider_for_ns(ns_list, d['registrar'] or '')
            cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = ?, dns_configured = 1 WHERE id = ?",
                           (ns_str, new_dns_prov, domain_id))
        elif RegistrarManager.is_cloudflare_ns(ns_list):
            cursor.execute("UPDATE domains SET current_nameservers = ?, dns_provider = 'Cloudflare', dns_configured = 1 WHERE id = ?",
                           (ns_str, domain_id))
        else:
            cursor.execute("UPDATE domains SET current_nameservers = ?, dns_configured = 1 WHERE id = ?", (ns_str, domain_id))
        # CON-F5: API success is traced with status success.
        audit_dns(conn, domain_id, 'nameservers_updated',
                  d['registrar'] or adapter.name,
                  {'nameservers': ns_list, 'mode': 'api'}, 'success')
        conn.commit()
        return jsonify({'success': True, 'message': 'NS updated API'})
    except Exception:
        # CON-F5: trace the failed attempt (status error) and answer with a
        # clean, non-sensitive JSON message - never a raw traceback or the
        # registrar error text (it can carry credentials or account data).
        try:
            audit_dns(conn, domain_id, 'nameservers_updated',
                      (d['registrar'] if d is not None else None) or 'Unknown',
                      {'nameservers': ns_list, 'mode': 'api'}, 'error')
        except Exception:
            pass
        return jsonify({'success': False, 'error': 'Nameserver update failed on registrar API.'}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/add_dns_record', methods=['POST'])
def api_registrar_add_dns_record():
    data = request.json or {}
    domain_id = data.get('domain_id')
    record_type = (data.get('type') or 'TXT').upper()
    host = data.get('host', '@')
    value = data.get('value', '')
    ttl = int(data.get('ttl', 300))

    if not domain_id or not value:
        return jsonify({'error': 'domain_id and record value required'}), 400

    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("SELECT domain_name, registrar, ns_locked, records_unlocked FROM domains WHERE id = ?", (domain_id,))
        d = cursor.fetchone()
        if not d:
            return jsonify({'error': 'Domain not found'}), 404

        _, is_on_cf = _cloudflare_locked(cursor, domain_id)
        if is_on_cf:
            # NS records are strictly locked on a CF zone (delegation is
            # managed on Cloudflare) - ALWAYS, even with records_unlocked=1.
            if record_type == 'NS':
                return jsonify({'error': f"NS records are strictly locked on {d['domain_name']} (Cloudflare zone delegation)."}), 403
            recs_unlocked = int(d['records_unlocked'] or 0) == 1
            if not recs_unlocked:
                # TXT-only mode (P0 contract): every non-TXT write and the
                # SPF TXT stay strictly locked on a CF domain.
                if record_type == 'MX' or (record_type == 'TXT' and 'v=spf1' in value.lower()):
                    return jsonify({'error': f'Forbidden: {d["domain_name"]} is on Cloudflare. Catch-All is managed manually in Cloudflare.'}), 403
                if record_type != 'TXT':
                    return jsonify({'success': False,
                                    'error': (f'Forbidden: {d["domain_name"]} is a Cloudflare-protected domain. '
                                              f'Nameservers and non-TXT records are strictly locked (TXT verification records only).')}), 403
            # records_unlocked=1 (or a non-SPF TXT): manual write EXCLUSIVELY
            # via the Cloudflare API - a non-TXT record is NEVER delegated
            # to the registrar on a CF domain (explicit 400/404 instead).
            cf_pushed = False
            if CLOUDFLARE.is_configured():
                zone = CLOUDFLARE.find_zone(d['domain_name'])
                if zone:
                    full_name = CLOUDFLARE._qualify_record_name(d['domain_name'], host)
                    CLOUDFLARE.add_record(zone['id'], record_type, full_name, value, proxied=False, ttl=ttl)
                    audit_dns(conn, domain_id, 'dns_record_added', 'Cloudflare',
                              {"type": record_type, "host": host, "value": value, "ttl": ttl, "via": "cloudflare_api"}, 'success')
                    return jsonify({
                        'success': True,
                        'message': f'DNS {record_type} record for {host} pushed via Cloudflare API',
                        'details': {"type": record_type, "host": host, "value": value, "ttl": ttl}
                    })
                cf_pushed = True
            if not CLOUDFLARE.is_configured():
                return jsonify({'error': 'Cloudflare API not configured in .env'}), 400
            if cf_pushed:
                return jsonify({'error': f'Cloudflare zone not found for {d["domain_name"]}'}), 404

        # --- ns_locked fail-closed (registrar path): non-TXT writes require
        # records_unlocked; TXT verification records stay allowed. ---
        if record_type != 'TXT' and int(d['ns_locked'] or 0) == 1 and int(d['records_unlocked'] or 0) == 0:
            return _ns_locked_error(d['domain_name'])

        adapter = RegistrarManager.get_adapter(d['registrar'])
        api_success = False
        if adapter.is_configured():
            try:
                adapter.add_dns_record(d['domain_name'], record_type, host, value, ttl)
                api_success = True
            except Exception as api_err:
                print(f"[DNS API] Push failed for {d['domain_name']}: {api_err}")

        audit_dns(conn, domain_id, 'dns_record_added', d['registrar'],
                  {"type": record_type, "host": host, "value": value, "ttl": ttl, "via": "api" if api_success else "manual"},
                  'success' if api_success else 'pending')
        cursor.execute("UPDATE domains SET dns_configured = 1 WHERE id = ?", (domain_id,))
        conn.commit()

        return jsonify({
            'success': True,
            'message': f'DNS {record_type} record for {host} saved' + (' (pushed via API)' if api_success else ' (logged for manual application)'),
            'details': {"type": record_type, "host": host, "value": value, "ttl": ttl}
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/import_all', methods=['POST'])
def api_registrar_import_all():
    """Automatically imports and syncs all domains from the 6 configured registrars.
    Detects Cloudflare Nameservers (*.ns.cloudflare.com) automatically and locks dns_provider='Cloudflare'."""
    conn = get_db()
    cursor = conn.cursor()
    imported = 0
    updated = 0
    merged = 0
    cf_detected = 0
    errors = []
    now_iso = datetime.now().isoformat()
    try:
        for adapter in RegistrarManager.get_all_configured_adapters():
            try:
                remote_domains = adapter.list_portfolio_domains()
            except Exception as e:
                errors.append(f"{adapter.name}: {str(e)[:120]}")
                continue
            for item in remote_domains:
                name = normalize_domain_name(item.get("domain_name") or "")
                if not name:
                    continue
                exp_date = item.get("expiration_date")
                # Scope guard: an expired domain (expiration_date < today) is never (re)imported.
                if exp_date and str(exp_date)[:10] < date.today().isoformat():
                    continue
                ns_list = [n.strip() for n in (item.get("nameservers") or []) if n and n.strip()]
                ns_str = ",".join(ns_list)
                is_cf = RegistrarManager.is_cloudflare_ns(ns_list)
                if is_cf:
                    cf_detected += 1

                row = cursor.execute(
                    "SELECT id, buy_now_price, current_nameservers, base_nameservers, dns_provider, ns_locked, expiration_date FROM domains WHERE domain_name = ?",
                    (name,)
                ).fetchone()
                if row:
                    did = row["id"]
                    new_ns = ns_str or row["current_nameservers"] or ""
                    final_ns_list = [n.strip() for n in new_ns.split(",") if n.strip()]
                    was_cf = ((row["dns_provider"] or "").strip().lower() == "cloudflare")
                    is_cf_final = is_cf or RegistrarManager.is_cloudflare_ns(final_ns_list) or was_cf
                    dns_prov = "Cloudflare" if is_cf_final else (row["dns_provider"] or adapter.name)
                    base_ns = row["base_nameservers"] or ""
                    if final_ns_list and not is_cf_final and not _parking_marketplace(final_ns_list):
                        base_ns = ",".join(final_ns_list)
                    # Safe default on first Cloudflare detection only; never overwrite user's ns_locked=0 -> 1.
                    new_ns_locked = 1 if (is_cf_final and not was_cf) else int(row["ns_locked"] or 0)
                    cursor.execute(
                        """UPDATE domains SET registrar = ?, expiration_date = COALESCE(?, expiration_date),
                           current_nameservers = ?, base_nameservers = ?, dns_provider = ?,
                           ns_locked = ?,
                           dns_configured = CASE WHEN ? != '' THEN 1 ELSE dns_configured END,
                           api_synced = 1, last_sync_date = ? WHERE id = ?""",
                        (adapter.name, exp_date, new_ns, base_ns, dns_prov, new_ns_locked, new_ns, now_iso, did)
                    )
                    updated += 1
                    # Automatic restore of archived prices after renewal (anti-loop).
                    if _auto_merge_archive_into_active_row(conn, cursor, row, name, is_cf_final):
                        merged += 1
                else:
                    tld = "." + name.split(".")[-1]
                    dns_prov = "Cloudflare" if is_cf else adapter.name
                    base_ns = ns_str if (ns_list and not is_cf and not _parking_marketplace(ns_list)) else ""
                    base_row = {
                        "domain_name": name, "tld": tld, "category": "Brandable",
                        "jev_decision": "REVIEW", "jev_confidence": 0.75, "status": "Actif",
                        "registrar": adapter.name, "expiration_date": exp_date,
                        "current_nameservers": ns_str, "base_nameservers": base_ns,
                        "dns_provider": dns_prov, "dns_configured": 1 if ns_str else 0,
                        "ns_locked": 1 if is_cf else 0,
                        "api_synced": 1, "last_sync_date": now_iso,
                    }
                    # Inherits archived prices/metadata if the domain was in the archive.
                    base_row.update(_archive_inherit_for_new_import(cursor, name, is_cf))
                    keys = list(base_row.keys())
                    cursor.execute(
                        "INSERT INTO domains (%s) VALUES (%s)" % (
                            ", ".join(keys), ", ".join(["?"] * len(keys))),
                        [base_row[k] for k in keys]
                    )
                    imported += 1
        conn.commit()
        return jsonify({
            "success": True,
            "imported": imported,
            "updated": updated,
            "merged": merged,
            "cloudflare_locked": cf_detected,
            "errors": errors,
            "message": f"Multi-registrar sync finished: {imported} new, {updated} updated, {merged} archive merged, {cf_detected} detected on Cloudflare."
        })
    except Exception as e:
        conn.rollback()
        return jsonify({"success": False, "error": str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/registrar/check_availability', methods=['POST'])
def api_registrar_check_availability():
    data = request.get_json(silent=True) or {}
    raw_domain = data.get('domain_name')
    if raw_domain is None or not str(raw_domain).strip():
        return jsonify({'error': 'domain_name required'}), 400
    domain = str(raw_domain).replace('https://', '').split('/')[0].strip()
    return jsonify({'success': True, 'data': RegistrarManager.check_multi_availability(domain)})


@bp.route('/api/registrar/renewal_arbitrage')
def api_registrar_renewal_arbitrage():
    """Compares renewal costs in portfolio.db with the official live registrar rates."""
    if request.args.get('refresh') != '1' and _RENEWAL_ARBITRAGE_CACHE.get('payload') is not None \
            and (time.time() - _RENEWAL_ARBITRAGE_CACHE.get('ts', 0)) < 600:
        return jsonify(_RENEWAL_ARBITRAGE_CACHE['payload'])
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT COALESCE(tld, '.com') as tld, COUNT(*) as cnt, AVG(renewal_cost) as avg_rc, SUM(renewal_cost) as sum_rc "
            "FROM domains WHERE status = 'Actif' GROUP BY COALESCE(tld, '.com') ORDER BY cnt DESC"
        ).fetchall()
        tld_stats = [dict(r) for r in rows]
    finally:
        conn.close()

    tlds_to_check = [str(r['tld']).lstrip('.') for r in tld_stats if r.get('tld')]
    if not tlds_to_check:
        tlds_to_check = ['com', 'ai', 'io', 'si', 'net', 'org']

    comp = RegistrarManager.compare_tld_renewal_prices(tlds_to_check)
    matrix = (comp or {}).get('tlds') or {}
    # Per-registrar diagnostics (status/count/error) - the UI no longer shows
    # "Optimal rates" without evidence when a TLD has no offer.
    registrar_diagnostics = (comp or {}).get('registrar_diagnostics') or {}

    report = []
    total_annual_savings = 0.0
    for st in tld_stats:
        tld_key = str(st['tld'] or '.com').lower()
        if not tld_key.startswith('.'):
            tld_key = '.' + tld_key
        m_info = matrix.get(tld_key) or {}
        best_ren = m_info.get('best_renewal_usd')
        cur_avg = round(float(st['avg_rc'] or 0), 2)
        cnt = int(st['cnt'] or 0)
        saving_per_dom = round(cur_avg - best_ren, 2) if (best_ren and cur_avg > best_ren) else 0.0
        saving_total = round(saving_per_dom * cnt, 2)
        total_annual_savings += saving_total
        report.append({
            'tld': tld_key,
            'domains_count': cnt,
            'current_avg_renewal_usd': cur_avg,
            'best_registrar': m_info.get('best_registrar'),
            'best_renewal_usd': best_ren,
            'best_transfer_usd': m_info.get('best_transfer_usd'),
            'offers': m_info.get('offers') or [],
            'potential_annual_saving_usd': saving_total
        })

    payload = {
        'success': True,
        'arbitrage': report,
        'registrar_diagnostics': registrar_diagnostics,
        'total_potential_annual_savings_usd': round(total_annual_savings, 2)
    }
    _RENEWAL_ARBITRAGE_CACHE['ts'] = time.time()
    _RENEWAL_ARBITRAGE_CACHE['payload'] = payload
    return jsonify(payload)

