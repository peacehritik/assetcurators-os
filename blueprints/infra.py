# -*- coding: utf-8 -*-
"""Blueprint infra: PurelyMail (aliases, sync, inbox) + Cloudflare (zones, records) - hub routes moved from app.py (verbatim bodies)."""

from flask import jsonify, request
from flask import Blueprint
from cloudflare import CloudflareClient
from datetime import datetime
from registrars import RegistrarManager
import os
from app import CF_RECORD_TYPES, CLOUDFLARE, CUSTOM_MAIL, PURELYMAIL, _build_sedo_offer_url, _cf_zone_for_domain, _cloudflare_locked, _enable_purelymail_for_domain, _get_active_mail_transport, _resolve_purelymail_inbox_credentials, app, audit_dns, get_db, normalize_domain_name, row_to_dict

bp = Blueprint('infra', __name__)

@bp.route('/api/purelymail/setup', methods=['POST'])
def api_purelymail_setup_alias():
    data = request.json or {}
    dom_name = normalize_domain_name(data.get('domain_name') or '')
    if not dom_name:
        return jsonify({'error': 'domain_name required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (dom_name,)).fetchone()
        if not row:
            return jsonify({'error': 'Domain not found'}), 404
        return api_purelymail_enable(row['id'])
    finally:
        conn.close()


@bp.route('/api/cloudflare/status')
def api_cloudflare_status():
    """Cloudflare status (read-only): token valid?, account zones, CRM domains on it."""
    st = CLOUDFLARE.check_api_status()
    zones, on_cf = [], []
    if st.get('status') == 'ok':
        try:
            raw = CLOUDFLARE.list_zones()
            conn = get_db()
            try:
                crm = set(r[0].lower() for r in conn.execute('SELECT domain_name FROM domains'))
            finally:
                conn.close()
            for z in raw:
                zname = (z.get('name') or '').lower()
                zones.append({'domain': zname, 'status': z.get('status'), 'id': z.get('id')})
                if zname in crm and z.get('status') == 'active':
                    on_cf.append(zname)
        except Exception as e:
            st = dict(st)
            st['error'] = str(e)[:200]
    return jsonify({'success': st.get('status') in ('ok', 'not_configured'),
                    'status': st, 'zones': zones, 'crm_domains_on_cloudflare': on_cf})


@bp.route('/api/cloudflare/sync', methods=['POST'])
def api_cloudflare_sync():
    """Refresh the green dots: for each CRM domain present in an ACTIVE zone of the
    Cloudflare account -> dns_provider='Cloudflare', dns_configured=1 + real NS read (read-only CF).
    Nothing is written on the Cloudflare side."""
    if not CLOUDFLARE.is_configured():
        return jsonify({'success': False,
                        'error': 'Cloudflare not configured (CF_ACCOUNT_ID / CF_API_TOKEN in .env)'}), 400
    try:
        raw_zones = {(z.get('name') or '').lower(): z for z in CLOUDFLARE.list_zones()}
    except Exception as e:
        return jsonify({'success': False,
                        'error': f'Unable to read Cloudflare zones: {str(e)[:200]}'}), 502
    conn = get_db()
    try:
        cursor = conn.cursor()
        updated, details = [], []
        rows = cursor.execute(
            'SELECT id, domain_name, dns_provider, dns_configured, ns_locked FROM domains').fetchall()
        for row in rows:
            name = (row['domain_name'] or '').lower()
            z = raw_zones.get(name)
            if not z or (z.get('status') or '') != 'active':
                continue
            # Real NS of the zone (name_servers field); fallback: dns_settings endpoint
            ns = z.get('name_servers') or []
            if not ns:
                try:
                    ns = CLOUDFLARE.zone_dns_settings(z['id']).get('nameservers') or []
                except Exception:
                    pass
            was_cf = ((row['dns_provider'] or '').strip().lower() == 'cloudflare')
            if not was_cf:
                cursor.execute("UPDATE domains SET dns_provider='Cloudflare', dns_configured=1, "
                               "ns_locked=1, current_nameservers=? WHERE id=?", (','.join(ns), row['id']))
            else:
                cursor.execute("UPDATE domains SET dns_provider='Cloudflare', dns_configured=1, "
                               "current_nameservers=? WHERE id=?", (','.join(ns), row['id']))
            updated.append(name)
            details.append({'domain': name, 'status': z.get('status'), 'nameservers': ns,
                            'changed': not was_cf})
        conn.commit()
        return jsonify({'success': True, 'updated': len(updated), 'domains': details,
                        'message': f'{len(updated)} CRM domain(s) marked Cloudflare (green dot)'})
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


@bp.route('/api/cloudflare/records/<int:domain_id>', methods=['GET'])
def api_cloudflare_records(domain_id):
    """Lists the DNS records of a domain hosted on Cloudflare (read-only)."""
    conn = get_db()
    try:
        cursor = conn.cursor()
        d, zone = _cf_zone_for_domain(cursor, domain_id)
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if not zone:
            return jsonify({'success': False, 'on_cloudflare': False,
                            'error': f"{d['domain_name']} is not an active zone of the Cloudflare account"}), 404
        raw = CLOUDFLARE.list_records(zone['id'])
        recs = [CloudflareClient.normalize_record(r) for r in raw]
        return jsonify({'success': True, 'domain': d['domain_name'].lower(),
                        'zone_status': zone.get('status'), 'records': recs})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:300]}), 502
    finally:
        conn.close()


@bp.route('/api/cloudflare/records/<int:domain_id>', methods=['POST'])
def api_cloudflare_add_record(domain_id):
    """Adds a DNS record on Cloudflare (write - user action from the CRM)."""
    data = request.json or {}
    rtype = (data.get('type') or 'A').upper()
    name = (data.get('name') or '').strip()
    content = (data.get('content') or '').strip()
    if rtype == 'NS':
        return jsonify({'success': False, 'error': 'NS records are strictly locked on Cloudflare zones'}), 403
    if rtype not in CF_RECORD_TYPES:
        return jsonify({'success': False, 'error': f'Unsupported record type: {rtype}'}), 400
    if not content:
        return jsonify({'success': False, 'error': 'Record content required'}), 400
    conn = get_db()
    try:
        cursor = conn.cursor()
        d, zone = _cf_zone_for_domain(cursor, domain_id)
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if not zone:
            return jsonify({'success': False, 'on_cloudflare': False,
                            'error': f"{d['domain_name']} is not an active zone of the Cloudflare account"}), 404
        recs_unlocked = int(d['records_unlocked'] or 0) == 1 if 'records_unlocked' in d.keys() else False
        if not recs_unlocked:
            if rtype == 'MX' or (rtype == 'TXT' and 'v=spf1' in content.lower()):
                return jsonify({'success': False,
                                'error': f'Forbidden: {d["domain_name"]} is on Cloudflare. Catch-All / MX is managed manually in Cloudflare.'}), 403
            if rtype != 'TXT':
                return jsonify({'success': False,
                                'error': f'Forbidden: {d["domain_name"]} DNS records are locked (records_unlocked=0).'}), 403
        full_name = name if name and name != '@' else d['domain_name'].lower()
        rec = CLOUDFLARE.add_record(zone['id'], rtype, full_name, content,
                                    proxied=bool(data.get('proxied')),
                                    ttl=data.get('ttl') or 3600,
                                    priority=data.get('priority'))
        audit_dns(conn, domain_id, 'cf_record_added', 'Cloudflare',
                  {'type': rtype, 'name': full_name, 'content': content, 'record_id': rec.get('id')}, 'success')
        conn.commit()
        return jsonify({'success': True, 'record': rec,
                        'message': f'Record {rtype} added on {d["domain_name"]} (Cloudflare)'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)[:300]}), 502
    finally:
        conn.close()


@bp.route('/api/cloudflare/records/<int:domain_id>', methods=['PUT'])
def api_cloudflare_update_record(domain_id):
    """Modifies an existing DNS record on Cloudflare (write - user action)."""
    data = request.json or {}
    rid = data.get('record_id')
    if not rid:
        return jsonify({'success': False, 'error': 'record_id required'}), 400
    rtype = str(data.get('type') or '').strip().upper()
    if rtype == 'NS':
        return jsonify({'success': False, 'error': 'NS records are strictly locked on Cloudflare zones'}), 403
    conn = get_db()
    try:
        cursor = conn.cursor()
        d, zone = _cf_zone_for_domain(cursor, domain_id)
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if not zone:
            return jsonify({'success': False, 'on_cloudflare': False,
                            'error': f"{d['domain_name']} is not an active zone of the Cloudflare account"}), 404
        recs_unlocked = int(d['records_unlocked'] or 0) == 1 if 'records_unlocked' in d.keys() else False
        if not recs_unlocked:
            return jsonify({'success': False,
                            'error': f'Forbidden: {d["domain_name"]} DNS records are locked (records_unlocked=0).'}), 403
        rec = CLOUDFLARE.update_record(zone['id'], rid,
                                       rtype=data.get('type'), name=data.get('name'),
                                       content=data.get('content'), proxied=data.get('proxied'),
                                       ttl=data.get('ttl'))
        audit_dns(conn, domain_id, 'cf_record_updated', 'Cloudflare',
                  {'record_id': rid, 'type': data.get('type'), 'content': data.get('content')}, 'success')
        conn.commit()
        return jsonify({'success': True, 'record': rec,
                        'message': f'Record updated on {d["domain_name"]} (Cloudflare)'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)[:300]}), 502
    finally:
        conn.close()


@bp.route('/api/cloudflare/records/<int:domain_id>/delete', methods=['POST'])
def api_cloudflare_delete_record(domain_id):
    """Deletes a DNS record on Cloudflare (write - user action)."""
    data = request.json or {}
    rid = data.get('record_id')
    if not rid:
        return jsonify({'success': False, 'error': 'record_id required'}), 400
    if str(data.get('type') or '').strip().upper() == 'NS':
        return jsonify({'success': False, 'error': 'NS records are strictly locked on Cloudflare zones'}), 403
    conn = get_db()
    try:
        cursor = conn.cursor()
        d, zone = _cf_zone_for_domain(cursor, domain_id)
        if not d:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        if not zone:
            return jsonify({'success': False, 'on_cloudflare': False,
                            'error': f"{d['domain_name']} is not an active zone of the Cloudflare account"}), 404
        recs_unlocked = int(d['records_unlocked'] or 0) == 1 if 'records_unlocked' in d.keys() else False
        if not recs_unlocked:
            return jsonify({'success': False,
                            'error': f'Forbidden: {d["domain_name"]} DNS records are locked (records_unlocked=0).'}), 403
        CLOUDFLARE.delete_record(zone['id'], rid)
        audit_dns(conn, domain_id, 'cf_record_deleted', 'Cloudflare', {'record_id': rid}, 'success')
        conn.commit()
        return jsonify({'success': True, 'message': f'Record removed on {d["domain_name"]} (Cloudflare)'})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)[:300]}), 502
    finally:
        conn.close()


@bp.route('/api/purelymail/status')
def api_purelymail_status():
    """Returns the live status of the Purelymail API, the ownership code and the default target address."""
    return jsonify({'success': True, 'status': PURELYMAIL.check_api_status()})


@bp.route('/api/purelymail/sync', methods=['POST'])
def api_purelymail_sync():
    """Read-only sync of domains and Catch-All rules from Purelymail to the CRM.
    Never touches Cloudflare domains."""
    st = PURELYMAIL.check_api_status()
    if st.get('status') != 'ok':
        code = 400 if st.get('status') in ('not_configured', 'invalid_key') else 502
        return jsonify({'success': False, 'error': st.get('message', 'Purelymail API unavailable'), 'status': st}), code

    conn = get_db()
    try:
        cursor = conn.cursor()
        now_iso = datetime.now().isoformat()
        remote_domains = PURELYMAIL.list_domains()
        remote_rules = PURELYMAIL.list_routing_rules()

        catchall_by_dom = {}
        global_targets = []
        for r in remote_rules:
            if not isinstance(r, dict):
                continue
            r_dom = str(r.get('domainName') or '').strip().lower()
            is_ca = bool(r.get('catchall')) or (bool(r.get('prefix')) and str(r.get('matchUser') or '') == '')
            if not is_ca:
                continue
            t_list = [str(x).strip() for x in (r.get('targetAddresses') or []) if x]
            if not r_dom:
                global_targets.extend(t_list)
            else:
                catchall_by_dom.setdefault(r_dom, []).extend(t_list)

        synced_count = 0
        for rd in remote_domains:
            name = rd['name']
            if not name:
                continue
            row = cursor.execute('SELECT id FROM domains WHERE domain_name = ?', (name,)).fetchone()
            if not row:
                continue
            _, is_on_cf = _cloudflare_locked(cursor, row['id'])
            if is_on_cf:
                continue
            targets = catchall_by_dom.get(name) or global_targets
            targets_str = ','.join(dict.fromkeys(targets))
            ca_enabled = bool(targets) and rd['passes_mx']
            status_label = 'Active' if ca_enabled else ('Pending DNS' if not rd['passes_mx'] else 'No Rule')
            cursor.execute("""
                INSERT INTO purelymail_sync (domain_name, passes_mx, passes_spf, passes_dkim, passes_dmarc,
                                             catchall_enabled, target_addresses, last_synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(domain_name) DO UPDATE SET
                    passes_mx = excluded.passes_mx,
                    passes_spf = excluded.passes_spf,
                    passes_dkim = excluded.passes_dkim,
                    passes_dmarc = excluded.passes_dmarc,
                    catchall_enabled = excluded.catchall_enabled,
                    target_addresses = excluded.target_addresses,
                    last_synced_at = excluded.last_synced_at
            """, (name, int(rd['passes_mx']), int(rd['passes_spf']), int(rd['passes_dkim']),
                  int(rd['passes_dmarc']), int(ca_enabled), targets_str, now_iso))
            cursor.execute("UPDATE domains SET catchall_status = ?, catchall_target = ? WHERE id = ?",
                           (status_label, targets_str, row['id']))
            synced_count += 1

        conn.commit()
        return jsonify({
            'success': True,
            'synced_count': synced_count,
            'remote_total': len(remote_domains),
            'message': f'PurelyMail synced: {synced_count} CRM domain(s) updated.'
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/enable/<int:domain_id>', methods=['POST'])
def api_purelymail_enable(domain_id):
    """Enables the Purelymail Catch-All in one click on a domain (strictly blocks 403 if the domain is on Cloudflare)."""
    data = request.json or {}
    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)

        _cf_name, is_on_cf = _cloudflare_locked(cursor, domain_id)
        if is_on_cf:
            return jsonify({
                'success': False,
                'locked': True,
                'provider': 'Cloudflare',
                'error': f"Forbidden: {domain['domain_name']} uses the Cloudflare Nameservers (developed website). "
                         f"PurelyMail Catch-All activation is blocked because your Catch-All is already managed on Cloudflare."
            }), 403

        raw_target = data.get('target_email') or domain.get('catchall_target') or ''
        resolved_target = PURELYMAIL.resolve_target_email(raw_target)
        if not resolved_target:
            return jsonify({
                'success': False,
                'error': 'No target email address found. Set PURELYMAIL_TARGET_EMAIL in .env or provide a target address.'
            }), 400
        target_list = [t.strip() for t in resolved_target.split(',') if t.strip()]

        ok, steps, status_label, err_msg = _enable_purelymail_for_domain(
            conn, domain, target_list, auto_restore_base=bool(data.get('auto_restore_base', True))
        )
        if not ok:
            return jsonify({'success': False, 'error': err_msg or 'Purelymail activation failed', 'steps': steps}), 400

        adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
        _dl = adapter.get_deep_link(domain['domain_name']) if any(s['status'] in ('manual', 'failed', 'warning') for s in steps) else None
        return jsonify({
            'success': True,
            'domain': domain['domain_name'],
            'catchall_status': status_label,
            'targets': target_list,
            'steps': steps,
            'deep_link': _dl,
            'message': f"Purelymail Catch-All ({status_label}) for {domain['domain_name']} -> {', '.join(target_list)}"
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/disable/<int:domain_id>', methods=['POST'])
def api_purelymail_disable(domain_id):
    """Disables the Purelymail Catch-All on a domain (strictly blocks 403 if the domain is on Cloudflare)."""
    data = request.json or {}
    remove_dns = bool(data.get('remove_dns', False))
    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT * FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404
        domain = row_to_dict(row)
        domain_name = domain['domain_name'].lower()

        _, is_on_cf = _cloudflare_locked(cursor, domain_id)
        if is_on_cf:
            return jsonify({
                'success': False,
                'locked': True,
                'error': f"Forbidden: {domain_name} is on Cloudflare."
            }), 403

        steps = []
        if PURELYMAIL.is_configured():
            try:
                removed_rules = PURELYMAIL.remove_catchall_rules(domain_name)
                steps.append({'step': 'rules_removed', 'status': 'ok', 'detail': f'{removed_rules} Catch-All rule(s) removed'})
            except Exception as e:
                steps.append({'step': 'rules_removed', 'status': 'warning', 'detail': str(e)[:140]})
            try:
                PURELYMAIL.delete_domain(domain_name)
                steps.append({'step': 'domain_deleted', 'status': 'ok', 'detail': f'{domain_name} removed from Purelymail'})
            except Exception as e:
                steps.append({'step': 'domain_deleted', 'status': 'warning', 'detail': str(e)[:140]})

        if remove_dns:
            adapter = RegistrarManager.get_adapter(domain.get('registrar') or '')
            if adapter.is_configured() and hasattr(adapter, 'remove_dns_record'):
                mx_srv = (os.getenv('PURELYMAIL_MX_SERVER') or 'mailserver.purelymail.com').strip().rstrip('.')
                try:
                    adapter.remove_dns_record(domain_name, 'MX', '@', mx_srv)
                    steps.append({'step': 'mx_removed', 'status': 'ok', 'detail': f'PurelyMail MX record ({mx_srv}) removed'})
                except Exception as e:
                    steps.append({'step': 'mx_removed', 'status': 'warning', 'detail': str(e)[:140]})

        cursor.execute("UPDATE domains SET catchall_status = 'Disabled' WHERE id = ?", (domain_id,))
        cursor.execute("DELETE FROM purelymail_sync WHERE domain_name = ?", (domain_name,))
        conn.commit()
        return jsonify({
            'success': True,
            'domain': domain_name,
            'steps': steps,
            'message': f'Purelymail Catch-All disabled on {domain_name}'
        })
    except Exception as e:
        conn.rollback()
        return jsonify({'success': False, 'error': str(e)}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/enable_bulk', methods=['POST'])
def api_purelymail_enable_bulk():
    """Enables the Purelymail Catch-All in bulk on a list of domains.
    Automatically ignores all domains hosted on Cloudflare (locked NS / manual Catch-All)."""
    data = request.json or {}
    domain_ids = data.get('domain_ids') or []
    if not domain_ids:
        return jsonify({'success': False, 'error': 'domain_ids required'}), 400
    if not PURELYMAIL.is_configured():
        return jsonify({'success': False, 'error': 'PURELYMAIL_API_KEY missing in .env'}), 400

    resolved_target = PURELYMAIL.resolve_target_email(data.get('target_email'))
    if not resolved_target:
        return jsonify({'success': False, 'error': 'PURELYMAIL_TARGET_EMAIL required in .env or in the request'}), 400
    target_list = [t.strip() for t in resolved_target.split(',') if t.strip()]

    conn = get_db()
    cursor = conn.cursor()
    activated = []
    pending_dns = []
    skipped_cloudflare = []
    errors = []
    try:
        for did in domain_ids:
            row = cursor.execute("SELECT * FROM domains WHERE id = ?", (did,)).fetchone()
            if not row:
                continue
            domain = row_to_dict(row)
            _, is_on_cf = _cloudflare_locked(cursor, did)
            if is_on_cf:
                skipped_cloudflare.append(domain['domain_name'])
                continue
            ok, _steps, status_label, err_msg = _enable_purelymail_for_domain(conn, domain, target_list)
            if not ok:
                errors.append(f"{domain['domain_name']}: {err_msg}")
            elif status_label == 'Active':
                activated.append(domain['domain_name'])
            else:
                pending_dns.append(domain['domain_name'])
        return jsonify({
            'success': True,
            'activated_count': len(activated),
            'pending_dns_count': len(pending_dns),
            'skipped_cloudflare_count': len(skipped_cloudflare),
            'skipped_cloudflare': skipped_cloudflare,
            'errors': errors,
            'targets': target_list,
            'message': (f"Purelymail Catch-All Bulk: {len(activated)} active, "
                        f"{len(pending_dns)} pending DNS propagation, "
                        f"{len(skipped_cloudflare)} Cloudflare domain(s) ignored (locked).")
        })
    finally:
        conn.close()


@bp.route('/api/purelymail/recheck-all', methods=['POST'])
def api_purelymail_recheck_all():
    return api_purelymail_sync()


# ---------------------------------------------------------------------------
# Hybrid webmail: explicit per-request selection of the mail account.
# ?provider=custom|purelymail (or "provider" in the JSON body of the POST send)
# routes the request to the chosen transport, regardless of MAIL_PROVIDER.
# Without the parameter: 'active' = unchanged hybrid routing (zero regression).
# Fail-loud: an unconfigured account returns 400 (no silent fallback).
# ---------------------------------------------------------------------------
def _selected_mail_provider():
    raw = request.args.get('provider')
    if not raw:
        try:
            raw = (request.get_json(silent=True) or {}).get('provider')
        except Exception:
            raw = None
    raw = (raw or '').strip().lower()
    return raw if raw in ('custom', 'purelymail') else 'active'


def _get_transport_for_provider(provider):
    """Transport for the requested provider. None if 'custom'
    is not configured - the caller then returns an explicit 400."""
    if provider == 'custom':
        if not CUSTOM_MAIL.is_configured():
            return None
        return {
            'client': CUSTOM_MAIL,
            'provider': 'custom',
            'label': 'Custom SMTP/IMAP',
            'imap_ok': CUSTOM_MAIL.is_imap_configured(),
            'smtp_ok': CUSTOM_MAIL.is_smtp_configured(),
            'inbox_user': CUSTOM_MAIL.resolve_inbox_user(),
            'password': CUSTOM_MAIL.imap_password or CUSTOM_MAIL.smtp_password,
        }
    if provider == 'purelymail':
        return {
            'client': PURELYMAIL,
            'provider': 'purelymail',
            'label': 'PurelyMail',
            'imap_ok': bool(PURELYMAIL.api_token),
            'smtp_ok': bool(PURELYMAIL.api_token),
            'inbox_user': '',
            'password': '',
        }
    return _get_active_mail_transport()


def _mail_provider_choices(conn=None):
    """Catalog of mail accounts for the UI selector (zero network).
    The PurelyMail account shows the resolved inbox (app_settings) when it exists,
    otherwise the .env target - this is the real address used for reading."""
    active = _get_active_mail_transport()['provider']
    custom_cfg = CUSTOM_MAIL.is_configured()
    pure_acc = ''
    if conn is not None:
        try:
            pure_acc = (_resolve_purelymail_inbox_credentials(conn, auto_create_app_password=False)[0] or '').strip()
        except Exception:
            pure_acc = ''
    if not pure_acc:
        pure_acc = os.environ.get('PURELYMAIL_TARGET_EMAIL', '').strip()
    return [
        {'id': 'custom', 'label': 'Custom SMTP/IMAP',
         'account': CUSTOM_MAIL.resolve_inbox_user() if custom_cfg else '',
         'configured': custom_cfg,
         'imap_ok': CUSTOM_MAIL.is_imap_configured(),
         'smtp_ok': CUSTOM_MAIL.is_smtp_configured(),
         'active': active == 'custom'},
        {'id': 'purelymail', 'label': 'PurelyMail',
         'account': pure_acc,
         'configured': bool(PURELYMAIL.api_token) or bool(pure_acc),
         'imap_ok': bool(PURELYMAIL.api_token),
         'smtp_ok': bool(PURELYMAIL.api_token),
         'active': active == 'purelymail'},
    ]


def _custom_not_configured_response(conn=None, include_choices=False):
    body = {
        'success': False,
        'mail_provider': 'custom',
        'mail_provider_label': 'Custom SMTP/IMAP',
        'error': 'Custom SMTP/IMAP transport is not configured. Fill the "14. Custom SMTP/IMAP Mail" card in Settings > Connectors (CUSTOM_SMTP_* / CUSTOM_IMAP_*).'
    }
    if include_choices:
        body['providers'] = _mail_provider_choices(conn)
    return jsonify(body), 400


def _imap_unavailable(e):
    """UX-F12 (BATCH-R5): True when the failure is an IMAP transport
    unavailability (test-mode fail-closed guard, socket/network error,
    IMAP protocol error, credentials resolution blocked) - the inbox routes
    must then answer HTTP 503 + reason 'imap_unavailable', not a generic 500."""
    if isinstance(e, (OSError, ConnectionError)):
        return True
    if getattr(type(e), '__module__', '') == 'imaplib':
        return True
    return 'blocked in test mode' in str(e)


@bp.route('/api/purelymail/inbox')
def api_purelymail_inbox_list():
    """Fetches the emails from the PurelyMail Catch-All box via IMAP SSL and cross-references them with portfolio.db.

    ?folder=inbox (default) | ?folder=sent - for sent: deduplicated merge of the
    IMAP Sent folder (best-effort) and the local sent_emails history."""
    try:
        limit = int(request.args.get('limit', 40))
    except (TypeError, ValueError):
        limit = 40
    limit = max(1, min(limit, 100))
    domain_filter = (request.args.get('domain') or '').strip().lower()
    mode_filter = (request.args.get('filter') or 'all').strip().lower()
    folder = (request.args.get('folder') or 'inbox').strip().lower()
    is_sent = folder == 'sent'

    conn = get_db()
    try:
        # ?provider=custom|purelymail (UI selection); default 'active'
        # = hybrid routing (custom if MAIL_PROVIDER=custom, otherwise PurelyMail).
        tr = _get_transport_for_provider(_selected_mail_provider())
        if tr is None:
            return _custom_not_configured_response(conn, include_choices=True)
        client = tr['client']
        if tr['provider'] == 'custom':
            if not tr['imap_ok']:
                return jsonify({
                    'success': False,
                    'mail_provider': 'custom',
                    'mail_provider_label': tr['label'],
                    'error': 'Custom mail provider active but IMAP not configured (CUSTOM_IMAP_HOST / CUSTOM_IMAP_USER / CUSTOM_IMAP_PASSWORD required to read the box).'
                }), 400
            inbox_user, app_pwd = tr['inbox_user'], tr['password']
        else:
            inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=True)
            if not inbox_user or not app_pwd:
                return jsonify({
                    'success': False,
                    'mail_provider': 'purelymail',
                    'mail_provider_label': tr['label'],
                    'error': 'PurelyMail box not configured. Set PURELYMAIL_TARGET_EMAIL and PURELYMAIL_API_KEY in .env.'
                }), 400

        dom_rows = conn.execute(
            "SELECT id, domain_name, buy_now_price, floor_price, min_offer, target_price, registrar, status "
            "FROM domains"
        ).fetchall()
        domains_by_name = {str(r['domain_name']).lower(): dict(r) for r in dom_rows if r['domain_name']}

        # Local counter of sent emails (UI badge, low cost).
        sent_local_count = conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0]

        if is_sent:
            # --- Historique local sent_emails (envois CRM + assistant) ---
            local_rows = conn.execute(
                "SELECT * FROM sent_emails ORDER BY sent_at DESC, id DESC LIMIT ?", (limit,)).fetchall()
            local_items = []
            for r in local_rows:
                rd = row_to_dict(r)
                dom = (rd.get('domain_name') or '').lower()
                d_obj = domains_by_name.get(dom)
                local_items.append({
                    'uid': 'crm_%d' % rd['id'],
                    'subject': rd.get('subject') or '(No subject)',
                    'from_name': rd.get('from_email') or '',
                    'from_email': (rd.get('from_email') or '').lower(),
                    'to_email': (rd.get('to_email') or '').lower(),
                    'recipient_email': (rd.get('to_email') or '').lower(),
                    'matched_domain': dom,
                    'date': (rd.get('sent_at') or '')[:16],
                    'message_id': rd.get('message_id') or '',
                    'unread': False,
                    'source': rd.get('source') or 'crm',
                    'in_portfolio': bool(d_obj),
                    'domain_id': d_obj['id'] if d_obj else None,
                    'buy_now_price': d_obj['buy_now_price'] if d_obj else None,
                    'floor_price': d_obj['floor_price'] if d_obj else None,
                    'min_offer': d_obj['min_offer'] if d_obj else None,
                    'registrar': d_obj['registrar'] if d_obj else None,
                })

            imap_res = client.fetch_inbox_messages(
                inbox_user, app_pwd, limit=limit,
                known_domains=set(domains_by_name.keys()), folder='SENT'
            )
            imap_items = []
            for m in (imap_res.get('messages') or []):
                m['source'] = 'imap'
                mdom = (m.get('matched_domain') or '').lower()
                d_obj = domains_by_name.get(mdom)
                m['in_portfolio'] = bool(d_obj)
                m['domain_id'] = d_obj['id'] if d_obj else None
                m['buy_now_price'] = d_obj['buy_now_price'] if d_obj else None
                m['floor_price'] = d_obj['floor_price'] if d_obj else None
                m['min_offer'] = d_obj['min_offer'] if d_obj else None
                m['registrar'] = d_obj['registrar'] if d_obj else None
                imap_items.append(m)

            # --- Fusion dedoublonnee : l'historique local fait autorite ---
            seen_ids = {m['message_id'] for m in local_items if m.get('message_id')}
            seen_keys = {((m['to_email'] or '').lower(), (m['subject'] or '').strip().lower())
                         for m in local_items}
            merged = list(local_items)
            for m in imap_items:
                mid = (m.get('message_id') or '').strip()
                if mid and mid in seen_ids:
                    continue
                key = ((m.get('to_email') or m.get('recipient_email') or '').lower(),
                       (m.get('subject') or '').strip().lower())
                if key in seen_keys:
                    continue
                merged.append(m)
            merged.sort(key=lambda m: (m.get('date') or ''), reverse=True)
            messages = merged
        else:
            imap_res = client.fetch_inbox_messages(
                inbox_user, app_pwd, limit=limit, known_domains=set(domains_by_name.keys())
            )
            enriched = []
            for m in (imap_res.get('messages') or []):
                mdom = (m.get('matched_domain') or '').lower()
                d_obj = domains_by_name.get(mdom)
                m['in_portfolio'] = bool(d_obj)
                m['domain_id'] = d_obj['id'] if d_obj else None
                m['buy_now_price'] = d_obj['buy_now_price'] if d_obj else None
                m['floor_price'] = d_obj['floor_price'] if d_obj else None
                m['min_offer'] = d_obj['min_offer'] if d_obj else None
                m['registrar'] = d_obj['registrar'] if d_obj else None
                m['source'] = m.get('source') or 'inbox'

                if domain_filter and mdom != domain_filter:
                    continue
                if mode_filter == 'unread' and not m.get('unread'):
                    continue
                if mode_filter == 'portfolio' and not m['in_portfolio']:
                    continue
                enriched.append(m)
            messages = enriched

        if is_sent:
            if domain_filter:
                messages = [m for m in messages if (m.get('matched_domain') or '').lower() == domain_filter]
            if mode_filter == 'portfolio':
                messages = [m for m in messages if m.get('in_portfolio')]
            # 'unread' has no meaning on sent messages: ignored.
            messages = messages[:limit]

        return jsonify({
            'success': True,
            'inbox_user': inbox_user,
            'folder': 'sent' if is_sent else 'inbox',
            'total_messages': len(messages),
            'unread_count': 0 if is_sent else imap_res.get('unread_count', 0),
            'sent_count': sent_local_count,
            'mail_provider': tr['provider'],
            'mail_provider_label': tr['label'],
            'providers': _mail_provider_choices(conn),
            'messages': messages
        })
    except Exception as e:
        if _imap_unavailable(e):
            return jsonify({'success': False, 'error': str(e)[:220],
                            'reason': 'imap_unavailable'}), 503
        return jsonify({'success': False, 'error': str(e)[:220]}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/inbox/<uid>')
def api_purelymail_inbox_detail(uid):
    """Reads the full content of a Catch-All email and attaches the financial data of the domain from portfolio.db.

    uid = IMAP UID (box or Sent folder via ?folder=sent) or the local
    "crm_<id>" identifier (sent_emails history, no IMAP access required)."""
    conn = get_db()
    try:
        dom_rows = conn.execute(
            "SELECT id, domain_name, buy_now_price, floor_price, min_offer, target_price, registrar, status "
            "FROM domains"
        ).fetchall()
        domains_by_name = {str(r['domain_name']).lower(): dict(r) for r in dom_rows if r['domain_name']}

        # --- Historique local sent_emails : crm_<id> ---
        if str(uid).startswith('crm_'):
            try:
                local_id = int(str(uid)[4:])
            except ValueError:
                return jsonify({'success': False, 'error': 'Invalid local message id'}), 400
            row = conn.execute("SELECT * FROM sent_emails WHERE id = ?", (local_id,)).fetchone()
            if not row:
                return jsonify({'success': False, 'error': 'Sent message not found'}), 404
            d = row_to_dict(row)
            mdom = (d.get('domain_name') or '').lower()
            d_obj = domains_by_name.get(mdom)
            recip = (d.get('from_email') or '').lower()
            detail = {
                'success': True,
                'uid': str(uid),
                'subject': d.get('subject') or '(No subject)',
                'from_name': d.get('from_email') or '',
                'from_email': (d.get('from_email') or '').lower(),
                'to_header': (d.get('to_email') or '').lower(),
                'to_email': (d.get('to_email') or '').lower(),
                'recipient_email': (d.get('to_email') or '').lower(),
                'matched_domain': mdom,
                'date': (d.get('sent_at') or '')[:19],
                'message_id': d.get('message_id') or '',
                'references': d.get('refs') or d.get('in_reply_to') or '',
                'body_text': d.get('body') or '',
                'body_html': '',
                'attachments': [],
                'source': d.get('source') or 'crm',
                'in_portfolio': bool(d_obj),
                'domain_id': d_obj['id'] if d_obj else None,
                'domain_info': d_obj,
                'suggested_from_email': recip if (mdom and recip.endswith('@' + mdom)) else ('sales@%s' % mdom if mdom else recip),
            }
            if d_obj:
                detail['sedo_offer_url'] = _build_sedo_offer_url(mdom, conn=conn, check_offer_endpoint=False)
                detail['spaceship_lander_url'] = f"https://www.spaceship.com/marketplace/domain/{mdom}"
            return jsonify(detail)

        # ?provider=custom|purelymail (UI selection); default 'active'
        # = hybrid routing (custom if MAIL_PROVIDER=custom, otherwise PurelyMail).
        tr = _get_transport_for_provider(_selected_mail_provider())
        if tr is None:
            return _custom_not_configured_response()
        client = tr['client']
        if tr['provider'] == 'custom':
            if not tr['imap_ok']:
                return jsonify({'success': False, 'error': 'Custom IMAP not configured (CUSTOM_IMAP_HOST / CUSTOM_IMAP_USER / CUSTOM_IMAP_PASSWORD)'}), 400
            inbox_user, app_pwd = tr['inbox_user'], tr['password']
        else:
            inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=True)
            if not inbox_user or not app_pwd:
                return jsonify({'success': False, 'error': 'PurelyMail IMAP credentials missing'}), 400

        folder = (request.args.get('folder') or 'inbox').strip().lower()
        imap_folder = 'SENT' if folder == 'sent' else 'INBOX'

        # FIX M7 (latent bug M2): the two clients do NOT have the same argument
        # order - PurelymailClient.get_message_detail(username, password, uid)
        # vs CustomMailClient.get_message_detail(uid, username=, password=).
        if tr['provider'] == 'custom':
            detail = client.get_message_detail(
                uid, username=inbox_user, password=app_pwd,
                known_domains=set(domains_by_name.keys()),
                mark_seen=(imap_folder == 'INBOX'), folder=imap_folder
            )
        else:
            detail = client.get_message_detail(
                inbox_user, app_pwd, uid, known_domains=set(domains_by_name.keys()),
                mark_seen=(imap_folder == 'INBOX'), folder=imap_folder
            )
        detail['mail_provider'] = tr['provider']
        detail['mail_provider_label'] = tr['label']
        mdom = (detail.get('matched_domain') or '').lower()
        d_obj = domains_by_name.get(mdom)
        detail['domain_info'] = d_obj
        if d_obj:
            detail['sedo_offer_url'] = _build_sedo_offer_url(mdom, conn=conn, check_offer_endpoint=False)
            detail['spaceship_lander_url'] = f"https://www.spaceship.com/marketplace/domain/{mdom}"
            recip = (detail.get('recipient_email') or '').lower()
            detail['suggested_from_email'] = recip if recip.endswith('@' + mdom) else f"sales@{mdom}"
        else:
            detail['suggested_from_email'] = detail.get('recipient_email') or inbox_user

        return jsonify(detail)
    except Exception as e:
        if _imap_unavailable(e):
            return jsonify({'success': False, 'error': str(e)[:220],
                            'reason': 'imap_unavailable'}), 503
        return jsonify({'success': False, 'error': str(e)[:220]}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/inbox/send', methods=['POST'])
def api_purelymail_inbox_send():
    """Sends a reply or an email via PurelyMail SMTP using the domain alias (e.g. sales@yourdomain.com)."""
    data = request.json or {}
    from_email = (data.get('from_email') or '').strip().lower()
    to_email = (data.get('to_email') or '').strip()
    subject = (data.get('subject') or '').strip()
    body_text = (data.get('body_text') or '').strip()
    sender_name = (data.get('sender_name') or 'Domain Sales').strip()
    in_reply_to = (data.get('in_reply_to') or '').strip() or None
    references = (data.get('references') or '').strip() or None

    if not from_email or not to_email or not body_text:
        return jsonify({'success': False, 'error': 'from_email, to_email and body_text fields required'}), 400

    conn = get_db()
    try:
        # "provider" in the JSON body or ?provider= (UI selection);
        # default 'active' = hybrid routing (custom if MAIL_PROVIDER=custom,
        # otherwise PurelyMail). An unconfigured account = explicit 400 (fail-loud).
        tr = _get_transport_for_provider(_selected_mail_provider())
        if tr is None:
            return _custom_not_configured_response()
        if tr['provider'] == 'custom':
            if not tr['smtp_ok']:
                return jsonify({'success': False, 'error': 'Custom SMTP not configured (CUSTOM_SMTP_HOST / CUSTOM_SMTP_USER / CUSTOM_SMTP_PASSWORD)'}), 400
            res = tr['client'].send_domain_email(
                from_email=from_email,
                to_email=to_email,
                subject=subject,
                body_text=body_text,
                sender_display_name=sender_name,
                in_reply_to=in_reply_to,
                references=references
            )
        else:
            inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=True)
            if not inbox_user or not app_pwd:
                return jsonify({'success': False, 'error': 'PurelyMail SMTP credentials missing'}), 400
            res = PURELYMAIL.send_domain_email(
                username=inbox_user,
                password=app_pwd,
                from_email=from_email,
                to_email=to_email,
                subject=subject,
                body_text=body_text,
                sender_display_name=sender_name,
                in_reply_to=in_reply_to,
                references=references
            )
        dom_part = from_email.split('@', 1)[1] if '@' in from_email else ''
        row = conn.execute("SELECT id FROM domains WHERE domain_name = ?", (dom_part,)).fetchone()
        audit_dns(conn, row['id'] if row else 0, 'catchall_email_sent', '%s SMTP' % tr['label'],
                  {'from': from_email, 'to': to_email, 'subject': subject[:80]}, 'success')
        # Local logging in sent_emails (source='crm'): the history
        # is authoritative in the Sent folder, regardless of the IMAP APPEND success.
        conn.execute(
            "INSERT INTO sent_emails (from_email, to_email, subject, body, domain_name, "
            "in_reply_to, refs, message_id, source, sent_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'crm', datetime('now'))",
            (from_email, to_email, subject, body_text, dom_part,
             in_reply_to or '', references or '', (res or {}).get('message_id') or ''))
        sent_count = conn.execute("SELECT COUNT(*) FROM sent_emails").fetchone()[0]
        conn.commit()
        out = dict(res or {})
        out['sent_count'] = sent_count
        out['mail_provider'] = tr['provider']
        out['mail_provider_label'] = tr['label']
        return jsonify(out)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:220]}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/inbox/<uid>/delete', methods=['POST', 'DELETE'])
def api_purelymail_inbox_delete(uid):
    """Deletes an email from the PurelyMail box via IMAP SSL."""
    conn = get_db()
    try:
        # ?provider=custom|purelymail (UI selection); default 'active'
        # = hybrid routing (custom if MAIL_PROVIDER=custom, otherwise PurelyMail).
        tr = _get_transport_for_provider(_selected_mail_provider())
        if tr is None:
            return _custom_not_configured_response()
        if tr['provider'] == 'custom':
            if not tr['imap_ok']:
                return jsonify({'success': False, 'error': 'Custom IMAP not configured (CUSTOM_IMAP_HOST / CUSTOM_IMAP_USER / CUSTOM_IMAP_PASSWORD)'}), 400
            res = tr['client'].delete_message(uid, username=tr['inbox_user'], password=tr['password'])
        else:
            inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=True)
            if not inbox_user or not app_pwd:
                return jsonify({'success': False, 'error': 'PurelyMail IMAP credentials missing'}), 400
            res = PURELYMAIL.delete_message(inbox_user, app_pwd, uid)
        return jsonify(res)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()


@bp.route('/api/purelymail/inbox/sync-routing', methods=['POST'])
def api_purelymail_inbox_sync_routing():
    """Switches all Catch-All rules to the internal PurelyMail box (PURELYMAIL_TARGET_EMAIL)
    and generates/verifies the IMAP/SMTP App Password in app_settings (portfolio.db)."""
    data = request.json or {}
    explicit_inbox = (data.get('inbox_email') or '').strip()
    conn = get_db()
    try:
        inbox_user, app_pwd = _resolve_purelymail_inbox_credentials(conn, auto_create_app_password=True)
        target_box = explicit_inbox or inbox_user
        if not target_box:
            return jsonify({'success': False, 'error': 'No PurelyMail target mailbox configured in .env'}), 400

        res = PURELYMAIL.switch_all_catchall_to_inbox(target_box)
        conn.execute(
            "UPDATE domains SET catchall_target = ? WHERE status = 'Actif' AND (dns_provider IS NULL OR lower(dns_provider) != 'cloudflare')",
            (res['inbox_email'],)
        )
        conn.execute(
            "UPDATE purelymail_sync SET target_addresses = ?",
            (res['inbox_email'],)
        )
        conn.commit()
        return jsonify({
            **res,
            'imap_ready': bool(app_pwd),
            'message': f"All Catch-All rules now point to {res['inbox_email']} ({res['updated_rules']} updated, {res['unchanged_rules']} already aligned)."
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:220]}), 500
    finally:
        conn.close()

