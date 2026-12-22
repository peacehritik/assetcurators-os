# -*- coding: utf-8 -*-
"""Blueprint ai: assistant (chat, conversations, confirm), WinO (status, generate, whois, quotas, combiner), TypeSafe (status, evaluate, history, apply), AI providers/preferences - routes moved from app.py (bodies verbatim)."""

from flask import jsonify, request, session
from flask import Blueprint
from datetime import datetime, timezone
from typesafe import TypeSafeError
from connectors.dnrater import is_tld_supported
from wino import AI_PROVIDERS
from wino import WinOError
from wino import list_ai_providers_status
from wino import quotas as wino_quotas
from wino import status as wino_status
from wino import wino_combine_and_check
from wino import wino_combiner_presets
from wino import wino_combiner_words
from wino import wino_generate
from wino import wino_whois
from wino import list_news_sources as wino_list_news_sources
from wino import test_news_source as wino_test_news_source
from wino import validate_custom_news_url as wino_validate_custom_news_url
import assistant as ASSISTANT
import json
import os
import re
import services.config_store as CONFIG_STORE
import time
from app import DNRATER, TYPESAFE, _APP_DIR, _get_db_settings_map, _job_start, _refresh_env_secret_values, app, audit_dns, get_db, normalize_domain_name, row_to_dict

bp = Blueprint('ai', __name__)

@bp.route('/api/ai/providers', methods=['GET'])
def api_ai_providers():
    """Returns the availability of the 5 AI providers (Gemini, OpenAI, Claude, DeepSeek, Custom)
    and the models configured in .env or saved in app_settings (portfolio.db)."""
    conn = get_db()
    try:
        s_map = _get_db_settings_map(conn)
        saved_provider = s_map.get('ai_provider')
        saved_model = s_map.get('ai_model')
        st = list_ai_providers_status(saved_provider, saved_model)
        return jsonify({
            'success': True,
            **st,
            'saved_preferences': {
                'provider': saved_provider,
                'model': saved_model
            }
        })
    finally:
        conn.close()


@bp.route('/api/ai/preferences', methods=['POST'])
def api_ai_preferences():
    """Saves the investor's preferred AI provider and model in app_settings (portfolio.db)."""
    data = request.get_json(silent=True) or {}
    provider = (data.get('provider') or '').strip().lower()
    model = (data.get('model') or '').strip()
    if provider and provider not in AI_PROVIDERS:
        return jsonify({'success': False, 'error': f'AI provider not supported: {provider}'}), 400

    conn = get_db()
    try:
        if provider:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('ai_provider', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (provider,)
            )
        if model:
            conn.execute(
                "INSERT INTO app_settings (key, value) VALUES ('ai_model', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (model,)
            )
        conn.commit()
        return jsonify({
            'success': True,
            'saved_provider': provider or None,
            'saved_model': model or None,
            'message': 'AI preferences saved in app_settings (portfolio.db).'
        })
    finally:
        conn.close()


@bp.route('/api/ai/import-config', methods=['POST'])
def api_ai_import_config():
    """Imports a .env or .json file restricted to the whitelist of
    AI keys (29 keys: providers, custom endpoint, Jev, news, default).
    No other key (registrars, ADMIN_PASSWORD, SECRET_KEY...) can enter.

    Body: {content, format?: 'env'|'json'|auto, dry_run?: bool}
    - dry_run=true  : masked preview (last4 only), no write at all
    - dry_run=false : save_ui_config (DB app_settings + sync .env + refresh logs)
    """
    data = request.get_json(silent=True) or {}
    content = str(data.get('content') or '')
    fmt = str(data.get('format') or '')
    dry_run = bool(data.get('dry_run', False))
    if not content.strip():
        return jsonify({'success': False, 'error': 'content is empty'}), 400
    if len(content) > 512 * 1024:
        return jsonify({'success': False, 'error': 'file too large (max 512 KB)'}), 400

    accepted, rejected = CONFIG_STORE.parse_ai_import(content, fmt or None)
    if not accepted:
        return jsonify({
            'success': False,
            'error': 'No authorized AI key detected in the file',
            'rejected': rejected[:50],
        }), 400

    # Masked preview: no raw value ever reaches the DOM.
    preview = []
    for k, v in accepted.items():
        fld = CONFIG_STORE.get_schema_field(k)
        secret = bool(fld and fld.get('secret'))
        if secret and v:
            masked = "••••" + v[-4:] if len(v) > 4 else "••••"
        else:
            masked = v
        preview.append({'key': k, 'secret': secret, 'masked': masked, 'length': len(v or '')})

    if dry_run:
        return jsonify({
            'success': True,
            'dry_run': True,
            'accepted': preview,
            'rejected': rejected[:50],
        })

    conn = get_db()
    try:
        env_path = os.path.join(_APP_DIR, '.env')
        can_sync_env = os.path.isfile(env_path) and os.access(env_path, os.W_OK)
        results = CONFIG_STORE.save_ui_config(
            conn, accepted, sync_to_env=can_sync_env, env_path=env_path,
            master_key=app.secret_key,
        )
        try:
            conn.commit()
        except Exception:
            pass  # autocommit mode — no-op, harmless
        _refresh_env_secret_values()

        changed = [k for k, v in results.items() if v in ('ok', 'cleared')]
        if changed:
            audit_dns(conn, 0, 'config_import', 'System',
                      {'keys': changed, 'sync_to_env': can_sync_env}, 'SUCCESS')

        overview = CONFIG_STORE.get_ui_config_overview(conn)
        return jsonify({
            'success': True,
            'results': results,
            'groups': overview,
            'rejected': rejected[:50],
            'synced_to_env': can_sync_env,
        })
    finally:
        conn.close()


def _run_assistant_chat_job(msg, user, req_provider, req_model, cid):
    """Execute one assistant chat turn, sanitize output, and persist messages to SQLite."""
    t0 = time.time()
    res = ASSISTANT.chat(msg, user=user, provider=req_provider, model=req_model, conversation_id=cid)
    res = ASSISTANT.sanitize_public(res)
    res['duration_ms'] = int((time.time() - t0) * 1000)
    # Collect the multi-actions of the turn (fallback to legacy 'action').
    actions_list = res.get('actions')
    if not isinstance(actions_list, list) or not actions_list:
        _ref = res.get('action')
        actions_list = [_ref] if isinstance(_ref, dict) else []
    action_ids = [int(a['id']) for a in actions_list
                  if isinstance(a, dict) and a.get('id') is not None]
    action_id = action_ids[-1] if action_ids else None
    action_ids_json = json.dumps(action_ids) if action_ids else None
    # Full tool telemetry (read + write tools) persisted with the message so
    # the history reload keeps the "Tools used" trace. Cleaned + scrubbed:
    # tool name, kind, status, duration_ms, short preview - never a secret.
    _clean_events = ASSISTANT.clean_tool_events_for_persistence(res)
    tool_events_json = json.dumps(_clean_events, ensure_ascii=False) if _clean_events else None
    conn = None
    try:
        conn = get_db()
        ts = time.strftime('%Y-%m-%dT%H:%M:%S')
        conn.execute("INSERT INTO assistant_messages (ts, role, content, action_id, action_ids_json, conversation_id, tool_events_json) VALUES (?,?,?,?,?,?,?)",
                     (ts, 'user', msg, None, None, cid, None))
        conn.execute("INSERT INTO assistant_messages (ts, role, content, action_id, action_ids_json, conversation_id, tool_events_json) VALUES (?,?,?,?,?,?,?)",
                     (ts, 'assistant', res.get('reply', ''), action_id, action_ids_json, cid, tool_events_json))
        conn.execute("UPDATE assistant_conversations SET updated_at = ? WHERE id = ?", (ts, cid))
        conn.commit()
    except Exception:
        pass  # history persistence is non critical
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
    _auto_enabled = bool(res.get('auto_execute_enabled', ASSISTANT._DEPS.get('auto_execute', False)))
    return {
        'success': True,
        'conversation_id': cid,
        **res,
        'actions': actions_list,
        'action': res.get('action'),
        'tool_events': res.get('tool_events') or [],
        'truncated': bool(res.get('truncated', False)),
        'hallucinated_action_blocked': bool(res.get('hallucinated_action_blocked', False)),
        'auto_execute_enabled': _auto_enabled,
        'strict_confirmation': bool(res.get('strict_confirmation', not _auto_enabled)),
    }


@bp.route('/api/assistant/chat', methods=['POST'])
def api_assistant_chat():
    data = request.get_json(silent=True) or {}
    msg = (data.get('message') or '').strip()
    if not msg:
        return jsonify({'success': False, 'error': 'message is empty'}), 400
    if len(msg) > 4000:
        return jsonify({'success': False, 'error': 'message too long (max 4000 characters)'}), 400
    async_job = bool(data.get('async_job'))

    conn = get_db()
    try:
        s_map = _get_db_settings_map(conn)
        req_provider = (data.get('provider') or s_map.get('ai_provider') or '').strip().lower() or None
        req_model = (data.get('model') or s_map.get('ai_model') or '').strip() or None
    finally:
        conn.close()

    user = session.get('user') or 'unknown'

    # --- Persistent conversation: resolve existing or create automatically ---
    try:
        cid = int(data.get('conversation_id') or 0)
    except (TypeError, ValueError):
        cid = 0
    conv_row = None
    if cid:
        conn = get_db()
        try:
            conv_row = conn.execute(
                "SELECT id, title FROM assistant_conversations WHERE id = ?", (cid,)).fetchone()
        finally:
            conn.close()
    if not conv_row:
        title = re.sub(r'\s+', ' ', msg)[:60].strip() or 'New Conversation'
        now_ts = time.strftime('%Y-%m-%dT%H:%M:%S')
        conn = get_db()
        try:
            cur = conn.execute(
                "INSERT INTO assistant_conversations (title, created_at, updated_at) VALUES (?,?,?)",
                (title, now_ts, now_ts))
            conn.commit()
            cid = cur.lastrowid
        finally:
            conn.close()
    else:
        cid = conv_row[0]
        # Default title replaced by the first real message of the thread.
        if (conv_row[1] or '') == 'New Conversation':
            newt = re.sub(r'\s+', ' ', msg)[:60].strip()
            if newt and newt != 'New Conversation':
                conn = get_db()
                try:
                    conn.execute(
                        "UPDATE assistant_conversations SET title = ?, updated_at = ? WHERE id = ?",
                        (newt, time.strftime('%Y-%m-%dT%H:%M:%S'), cid))
                    conn.commit()
                finally:
                    conn.close()

    if async_job:
        job_id = _job_start(
            _run_assistant_chat_job,
            msg,
            user,
            req_provider,
            req_model,
            cid,
            job_type='assistant_chat',
        )
        return jsonify({
            'success': True,
            'async': True,
            'job_id': job_id,
            'conversation_id': cid,
        }), 202

    payload = _run_assistant_chat_job(msg, user, req_provider, req_model, cid)
    return jsonify(payload)


@bp.route('/api/assistant/history')
def api_assistant_history():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT ts, role, content, tool_events_json FROM assistant_messages ORDER BY id DESC LIMIT 40").fetchall()
    finally:
        conn.close()

    def _te(raw):
        if not raw:
            return []
        try:
            dec = json.loads(raw)
            if isinstance(dec, list):
                return [e for e in dec if isinstance(e, dict) and str(e.get('tool') or '')]
        except Exception:
            pass
        return []

    return jsonify({'success': True,
                    'messages': [{'ts': r[0], 'role': r[1], 'content': (r[2] or ''),
                                  'tool_events': _te(r[3])}
                                 for r in reversed(rows)]})


@bp.route('/api/assistant/conversations', methods=['GET'])
def api_assistant_conversations_list():
    """Lists the persistent conversations (newest first, max 50)."""
    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   (SELECT COUNT(*) FROM assistant_messages m WHERE m.conversation_id = c.id) AS mc
            FROM assistant_conversations c
            ORDER BY c.updated_at DESC, c.id DESC
            LIMIT 50
        """).fetchall()
        out = []
        for r in rows:
            prev = conn.execute(
                "SELECT content FROM assistant_messages "
                "WHERE conversation_id = ? AND role = 'user' ORDER BY id ASC LIMIT 1",
                (r[0],)).fetchone()
            out.append({
                'id': r[0], 'title': r[1], 'created_at': r[2], 'updated_at': r[3],
                'message_count': r[4],
                'preview': (str(prev[0])[:80] if prev and prev[0] else ''),
            })
    finally:
        conn.close()
    return jsonify({'success': True, 'conversations': out})


@bp.route('/api/assistant/conversations', methods=['POST'])
def api_assistant_conversations_create():
    """Creates an empty conversation (optional title, default 'New Conversation')."""
    data = request.get_json(silent=True) or {}
    title = str(data.get('title') or 'New Conversation').strip()[:120] or 'New Conversation'
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    conn = get_db()
    try:
        cur = conn.execute(
            "INSERT INTO assistant_conversations (title, created_at, updated_at) VALUES (?,?,?)",
            (title, now, now))
        conn.commit()
        cid = cur.lastrowid
    finally:
        conn.close()
    return jsonify({'success': True, 'conversation': {
        'id': cid, 'title': title, 'created_at': now, 'updated_at': now,
        'message_count': 0, 'preview': ''}})


@bp.route('/api/assistant/conversations/<int:cid>', methods=['GET'])
def api_assistant_conversation_get(cid):
    """Returns the full thread of a conversation + the actions linked to it.
    Each message exposes action_ids (list) and the actions carry
    payload/target_domains/summary - the history restores ALL the cards
    of a multi-action turn on reload."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at FROM assistant_conversations WHERE id = ?",
            (cid,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Conversation not found'}), 404
        msgs = conn.execute(
            "SELECT id, ts, role, content, action_id, action_ids_json, tool_events_json "
            "FROM assistant_messages WHERE conversation_id = ? ORDER BY id ASC", (cid,)).fetchall()
        acts = conn.execute(
            "SELECT id, ts, domain, action, payload_json, status, result FROM assistant_actions "
            "WHERE conversation_id = ? ORDER BY id ASC", (cid,)).fetchall()
        mc = len(msgs)
    finally:
        conn.close()
    acts_out = []
    for a in acts:
        try:
            _payload = json.loads(a[4]) if a[4] else {}
        except Exception:
            _payload = {}
        if not isinstance(_payload, dict):
            _payload = {}
        _doms = []
        for _k in ('domains', 'target_domains', 'domains_csv'):
            _v = _payload.get(_k)
            if isinstance(_v, (list, tuple)):
                _doms = [str(x) for x in _v if str(x).strip()]
                break
            if isinstance(_v, str) and _v.strip():
                _doms = [s.strip() for s in _v.split(',') if s.strip()]
                break
        if not _doms and isinstance(_payload.get('domain'), str) and _payload['domain'].strip():
            _doms = [_payload['domain'].strip()]
        if not _doms and a[2] and a[2] != 'portfolio.db':
            _doms = [str(a[2])]
        acts_out.append({
            'id': a[0], 'ts': a[1], 'domain': a[2], 'action': a[3],
            'action_type': a[3], 'payload': _payload, 'target_domains': _doms,
            'summary': a[3], 'status': a[5], 'result': (a[6] or '')[:500]})
    acts_by_id = {a['id']: a for a in acts_out}
    out_msgs = []
    for m in msgs:
        _aids = []
        if m[5]:
            try:
                _dec = json.loads(m[5])
                if isinstance(_dec, list):
                    _aids = [int(x) for x in _dec if str(x).strip().lstrip('-').isdigit()]
            except Exception:
                _aids = []
        if not _aids and m[4] is not None:
            _aids = [int(m[4])]
        _msg_events = []
        if m[2] == 'assistant':
            # Persisted full telemetry (read + write tools) takes PRIORITY.
            # For write entries the LIVE action status is re-attached (in
            # consumption order) so reloaded pills reflect the real
            # approval/execution state, never the stale 'pending' captured at
            # creation time. Legacy rows (tool_events_json NULL/empty) fall
            # back to the action-reconstruction below.
            _saved = []
            if m[6]:
                try:
                    _dec = json.loads(m[6])
                    if isinstance(_dec, list):
                        _saved = [e for e in _dec
                                  if isinstance(e, dict) and str(e.get('tool') or '')]
                except Exception:
                    _saved = []
            if _saved:
                _used_aids = set()
                for _ev in _saved:
                    _item = dict(_ev)
                    if _item.get('kind') == 'write':
                        for aid in _aids:
                            if aid in _used_aids:
                                continue
                            if aid in acts_by_id and acts_by_id[aid]['action'] == _item.get('tool'):
                                _item['status'] = acts_by_id[aid]['status']
                                _item['action_id'] = aid
                                _used_aids.add(aid)
                                break
                    _msg_events.append(_item)
            else:
                _msg_events = [
                    {
                        'tool': acts_by_id[aid]['action'],
                        'kind': 'write',
                        'status': acts_by_id[aid]['status'],
                        'action_id': aid,
                    }
                    for aid in _aids if aid in acts_by_id
                ]
        out_msgs.append({'id': m[0], 'ts': m[1], 'role': m[2],
                         'content': (m[3] or ''),
                         'action_id': m[4], 'action_ids': _aids,
                         'tool_events': _msg_events})
    _auto_enabled = bool(ASSISTANT._DEPS.get('auto_execute', False))
    return jsonify({
        'success': True,
        'conversation': {'id': row[0], 'title': row[1], 'created_at': row[2],
                         'updated_at': row[3], 'message_count': mc, 'preview': ''},
        'messages': out_msgs,
        'actions': acts_out,
        'auto_execute_enabled': _auto_enabled,
        'strict_confirmation': not _auto_enabled,
    })


@bp.route('/api/assistant/conversations/<int:cid>', methods=['DELETE'])
def api_assistant_conversation_delete(cid):
    """Deletes the thread of a conversation (messages + row). The
    assistant_actions rows are kept for audit (their conversation_id becomes orphaned)."""
    conn = get_db()
    try:
        row = conn.execute(
            "SELECT id FROM assistant_conversations WHERE id = ?", (cid,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Conversation not found'}), 404
        conn.execute("DELETE FROM assistant_messages WHERE conversation_id = ?", (cid,))
        conn.execute("DELETE FROM assistant_conversations WHERE id = ?", (cid,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({'success': True})


@bp.route('/api/assistant/confirm', methods=['POST'])
def api_assistant_confirm():
    """Phase B: approval / rejection of a proposed action (writes happen only here).
    Supports action_id (singular, legacy) AND action_ids (list -
    Confirm All / Cancel All on a multi-action turn). The `approve` field
    (bool) is an alias of decision (approve|reject). Conversation isolation
    (SEC-F1): the optional conversation_id must match the conversation that
    proposed every conversation-scoped action; legacy rows
    (conversation_id NULL) stay confirmable without it."""
    data = request.get_json(silent=True) or {}
    decision = (data.get('decision') or '').strip().lower()
    approve = data.get('approve')
    if approve is not None:
        decision = 'approve' if approve else 'reject'
    if decision not in ('approve', 'reject'):
        return jsonify({'success': False, 'error': 'invalid decision (approve or reject)'}), 400
    user = session.get('user') or 'unknown'

    raw_cid = data.get('conversation_id')
    req_cid = None
    if raw_cid is not None and raw_cid != '':
        try:
            req_cid = int(raw_cid)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'Invalid conversation_id'}), 400

    raw_ids = data.get('action_ids')
    if isinstance(raw_ids, (list, tuple)):
        try:
            aids = [int(x) for x in raw_ids]
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'invalid action_ids'}), 400
        if not aids:
            return jsonify({'success': False, 'error': 'invalid action_ids (empty list)'}), 400
        results = [ASSISTANT.confirm_action(a, decision, user=user,
                                            conversation_id=req_cid,
                                            require_conversation_match=True) for a in aids]
        if results and all(r.get('status') == 'blocked_cross_conversation' for r in results):
            return jsonify({'success': False, 'status': 'blocked_cross_conversation',
                            'results': results, 'count': len(results)}), 403
        return jsonify({
            'success': bool(results) and all(('error' not in r) and r.get('status') in ('done', 'rejected') for r in results),
            'results': results, 'count': len(results)
        })

    try:
        aid = int(data.get('action_id'))
    except (TypeError, ValueError):
        return jsonify({'success': False, 'error': 'invalid action_id'}), 400
    res = ASSISTANT.confirm_action(aid, decision, user=user,
                                   conversation_id=req_cid,
                                   require_conversation_match=True)
    if res.get('status') == 'blocked_cross_conversation':
        return jsonify({'success': False, 'status': 'blocked_cross_conversation',
                        'error': res.get('error')}), 403
    if 'error' in res:
        return jsonify({'success': False, **res}), 400
    return jsonify({'success': True, **res})


@bp.route('/api/assistant/actions')
def api_assistant_actions():
    conn = get_db()
    try:
        rows = conn.execute(
            "SELECT id, ts, domain, action, status, result, created_by FROM assistant_actions ORDER BY id DESC LIMIT 20").fetchall()
    finally:
        conn.close()
    return jsonify({'success': True,
                    'actions': [{'id': r[0], 'ts': r[1], 'domain': r[2], 'action': r[3],
                                 'status': r[4], 'result': (r[5] or '')[:500], 'created_by': r[6]}
                                for r in rows]})


@bp.route('/api/wino/status')
def api_wino_status():
    """Multi-model AI configuration state and news quotas (no secret exposed)."""
    conn = get_db()
    try:
        s_map = _get_db_settings_map(conn)
        saved_p = s_map.get('ai_provider')
        saved_m = s_map.get('ai_model')
    finally:
        conn.close()
    return jsonify({'success': True, **wino_status(saved_p, saved_m)})


def _run_wino_generate_job(time_range, fetch_depth, max_words, tld, domain_count,
                           provider, model, evaluate_typesafe, typesafe_model,
                           news_providers, news_strategy):
    """Background worker for the async WinO generation (job_type 'wino_generate').

    Returns the SAME payload as the synchronous route so GET /api/jobs/<id>
    exposes the full final result. Any exception (WinOError included) escapes:
    _job_start records the job as 'error' with the raw message, which the UI
    renders in the persistent Fail-Loud panel (#wino-generate-error + Retry)."""
    result = wino_generate(
        time_range=time_range,
        fetch_depth=fetch_depth,
        max_words=max_words,
        tld=tld,
        domain_count=domain_count,
        provider=provider,
        model=model,
        evaluate_typesafe=evaluate_typesafe,
        typesafe_model=typesafe_model,
        news_providers=news_providers,
        news_strategy=news_strategy,
    )
    return {'success': True, 'data': result}


@bp.route('/api/wino/generate', methods=['POST'])
def api_wino_generate():
    """Full pipeline: news aggregation (.env) -> multi-model LLM synthesis -> brandable domains.

    async_job=true (opt-in, anti-504): the generation runs in a background
    job and this route returns IMMEDIATELY with HTTP 202 + job_id, so a slow
    generation (40-60s+) can never hit the reverse-proxy read timeout. The
    client polls GET /api/jobs/<job_id> for the full result (or the raw error).
    Without async_job (absent/false) the behavior is the exact legacy
    synchronous HTTP 200 - 100% backward compatible."""
    data = request.json or {}
    async_job = bool(data.get('async_job'))
    conn = get_db()
    try:
        s_map = _get_db_settings_map(conn)
        req_provider = (data.get('provider') or s_map.get('ai_provider') or '').strip().lower() or None
        req_model = (data.get('model') or s_map.get('ai_model') or '').strip() or None
        evaluate_typesafe = bool(data.get('evaluate_typesafe', data.get('evaluate_with_typesafe', False)))
        typesafe_model = (data.get('typesafe_model') or '').strip() or None
        # Select the news sources + rotation strategy.
        news_providers = data.get('news_providers') or data.get('newsProviders')
        news_strategy = (data.get('news_strategy') or data.get('newsStrategy') or 'all_selected').strip()
    finally:
        conn.close()

    gen_kwargs = {
        'time_range': data.get('time_range') or data.get('timeRange') or '24h',
        'fetch_depth': data.get('fetch_depth') or data.get('fetchDepth') or 'light',
        'max_words': data.get('max_words') or data.get('maxWords') or 2,
        'tld': data.get('tld') or '.com',
        'domain_count': data.get('domain_count') or data.get('domainCount') or 10,
        'provider': req_provider,
        'model': req_model,
        'evaluate_typesafe': evaluate_typesafe,
        'typesafe_model': typesafe_model,
        'news_providers': news_providers,
        'news_strategy': news_strategy,
    }
    if async_job:
        job_id = _job_start(_run_wino_generate_job, **gen_kwargs, job_type='wino_generate')
        return jsonify({'success': True, 'async': True, 'job_id': job_id}), 202

    try:
        result = wino_generate(**gen_kwargs)
        return jsonify({'success': True, 'data': result})
    except WinOError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except Exception as e:
        import traceback
        traceback.print_exc()
        return jsonify({'success': False, 'error': str(e)[:300]}), 500


@bp.route('/api/wino/whois', methods=['GET', 'POST'])
def api_wino_whois():
    """Domain availability: DNS (DoH) + RDAP - no key required."""
    domain = request.args.get('domain')
    if not domain and request.is_json:
        domain = (request.json or {}).get('domain')
    if not domain or not str(domain).strip():
        return jsonify({'success': False, 'error': 'Parameter "domain" required.'}), 400
    return jsonify({'success': True, 'result': wino_whois(str(domain))})


@bp.route('/api/wino/quotas')
def api_wino_quotas():
    return jsonify({'success': True, 'quotas': wino_status()['news']})


@bp.route('/api/wino/quotas/reset', methods=['POST'])
def api_wino_quotas_reset():
    wino_quotas.reset()
    return jsonify({'success': True, 'message': 'Daily quotas reset.',
                    'quotas': wino_status()['news']})


# ---------------------------------------------------------------------------
# News sources: catalogue, Custom News API (CRUD), one-click test
# ---------------------------------------------------------------------------
@bp.route('/api/wino/news-sources')
def api_wino_news_sources():
    """Catalogue of news sources (builtins with quotas + Custom News API,
    keys masked to last4, rotation strategy) - no secret exposed."""
    return jsonify({'success': True, **wino_list_news_sources()})


@bp.route('/api/wino/news-sources/test', methods=['POST'])
def api_wino_news_sources_test():
    """One-click live test of a source (builtin or custom:<id>): number
    of articles + 1 sample title + latency. Real request = counted quota."""
    data = request.json or {}
    provider = str(data.get('provider') or '').strip()
    if not provider:
        return jsonify({'success': False, 'error': 'Parameter "provider" required.'}), 400
    try:
        res = wino_test_news_source(provider)
        return jsonify({'success': True, **res})
    except WinOError as e:
        return jsonify({'success': False, 'error': str(e)}), 400


@bp.route('/api/wino/custom-news', methods=['POST'])
def api_wino_custom_news_upsert():
    """Adds / updates a Custom News API (JSON REST or RSS/Atom).
    `api_key` absent from the payload = existing key kept; "" = key cleared.
    The URL is validated anti-SSRF BEFORE any persistence (strict
    validate_public_url policy by default - strictly public host; opt-in
    WINO_CUSTOM_NEWS_ALLOW_LOCAL=1 for self-hosted feeds)."""
    data = request.json or {}
    name = str(data.get('name') or '').strip()
    url = str(data.get('url') or '').strip()
    if not name:
        return jsonify({'success': False, 'error': 'Name required.'}), 400
    if not url:
        return jsonify({'success': False, 'error': 'URL required.'}), 400
    try:
        wino_validate_custom_news_url(url)
    except WinOError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    raw_id = data.get('id')
    try:
        custom_id = int(raw_id) if raw_id not in (None, '') else None
    except (TypeError, ValueError):
        custom_id = None
    conn = get_db()
    try:
        row = CONFIG_STORE.upsert_custom_news(
            conn,
            custom_id=custom_id,
            name=name,
            url=url,
            auth_type=str(data.get('auth_type') or 'none'),
            auth_param=str(data.get('auth_param') or ''),
            api_key=(str(data['api_key']) if data.get('api_key') is not None else None),
            enabled=bool(data.get('enabled', True)),
            daily_limit=int(data.get('daily_limit') or 100),
        )
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 400
    finally:
        conn.close()
    return jsonify({'success': True, 'custom': row})


@bp.route('/api/wino/custom-news/<int:custom_id>', methods=['DELETE'])
def api_wino_custom_news_delete(custom_id):
    """Deletes a Custom News API."""
    conn = get_db()
    try:
        ok = CONFIG_STORE.delete_custom_news(conn, custom_id)
    finally:
        conn.close()
    if not ok:
        return jsonify({'success': False, 'error': 'Custom news API not found.'}), 404
    return jsonify({'success': True, 'message': 'Custom news API deleted.'})


@bp.route('/api/wino/add_to_portfolio', methods=['POST'])
def api_wino_add_to_portfolio():
    """Adds a generated domain to the portfolio (default REVIEW decision, AI News category). Idempotent: 409 if already present.
    Automatically attaches the TypeSafe Jev evaluation (ai_domain_evaluations) when provided."""
    data = request.json or {}
    name = (data.get('domain') or '').strip().lower()
    if not re.fullmatch(r'[a-z0-9.-]+', name) or '.' not in name or name.startswith('.') or name.endswith('.'):
        return jsonify({'success': False, 'error': 'Invalid domain name.'}), 400
    reasoning = str(data.get('reasoning') or '')[:1000]
    trend = str(data.get('trend_topic') or '')[:200]
    eval_id = data.get('evaluation_id')
    ts_eval = data.get('typesafe_eval') or {}
    if not eval_id and isinstance(ts_eval, dict):
        eval_id = ts_eval.get('evaluation_id')

    # Optional DNRater BIN estimate from the Wino tools (SPEC_WINO_DN):
    # persisted as the initial Buy Now price of the new portfolio row.
    buy_now_price = None
    raw_bnp = data.get('buy_now_price')
    if raw_bnp not in (None, ''):
        try:
            buy_now_price = float(raw_bnp)
        except (TypeError, ValueError):
            return jsonify({'success': False, 'error': 'buy_now_price must be a number.'}), 400
        if not (0 < buy_now_price <= 10000000):
            return jsonify({'success': False,
                            'error': 'buy_now_price must be between 0.01 and 10,000,000 USD.'}), 400

    jev_conf = 0.5
    if isinstance(ts_eval, dict) and ts_eval.get('recommendation_confidence') is not None:
        try:
            jev_conf = float(ts_eval['recommendation_confidence'])
        except (TypeError, ValueError):
            jev_conf = 0.5

    conn = get_db()
    cursor = conn.cursor()
    try:
        row = cursor.execute("SELECT id, status FROM domains WHERE domain_name = ?", (name,)).fetchone()
        if row:
            return jsonify({'success': False,
                            'error': f'"{name}" is already in the portfolio (id #{row["id"]}, status {row["status"]}).',
                            'existing_id': row['id']}), 409
        tld = '.' + name.rsplit('.', 1)[-1]
        notes = 'Generated by AI: Wino Domain News on ' + datetime.now().strftime('%Y-%m-%d')
        if trend:
            notes += f' | Trend: {trend}'
        if reasoning:
            notes += '\n' + reasoning

        cursor.execute("""
            INSERT INTO domains (domain_name, tld, category, jev_decision, jev_confidence,
                                  status, notes, api_provider, buy_now_price)
            VALUES (?, ?, ?, 'REVIEW', ?, 'Actif', ?, 'wino-ai', ?)
        """, (name, tld, 'AI News', jev_conf, notes, buy_now_price))
        conn.commit()
        new_id = cursor.lastrowid

        if eval_id:
            try:
                conn.execute(
                    "UPDATE ai_domain_evaluations SET domain_id = ? WHERE id = ?",
                    (new_id, int(eval_id))
                )
                conn.commit()
            except Exception:
                pass

        return jsonify({'success': True,
                        'message': f'"{name}" added to the portfolio (id #{new_id}, decision REVIEW).',
                        'domain_id': new_id})
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()


def _wino_dnrater_usage_note(res):
    """Short clean summary stored in domains.dnrater_note (no secret material)."""
    du, dl = res.get('daily_used'), res.get('daily_limit')
    if du is not None and dl is not None:
        return f"DNRater API (daily: {du}/{dl})"
    if res.get('network'):
        return f"DNRater x402 ({res['network']})"
    return "DNRater API"


@bp.route('/api/wino/bin-estimate', methods=['POST'])
def api_wino_bin_estimate():
    """On-demand DNRater BIN valuation for Wino candidate domains (30 DNRater
    coins per lookup) - the domain does NOT need to be in the portfolio.

    Strictly manual: this route is only reached through an explicit user click
    in one of the three Wino tools (Hunter card, Instant WHOIS, Combiner row).
    It is never called at boot, on a cron, or during generate/whois/combine.
    Zero-coin pre-filter: malformed names and unsupported TLDs are rejected
    with 400/422 BEFORE any DNRater network call (the client pre-filters too).

    On success the valuation is traced in ai_domain_evaluations
    (provider='dnrater', evaluation_type='acquisition', raw_response = the
    API payload, no secrets); when the domain is already in the portfolio its
    dnrater_bin_usd / dnrater_estimated_at / dnrater_note columns are
    refreshed and the evaluation row is linked to it (domain_id).
    On failure the previously stored estimate is never touched.

    Body: {"domain": "example.com"}
    """
    data = request.get_json(silent=True) or {}
    clean = normalize_domain_name(data.get('domain', ''))
    if not clean:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400

    # BATCH-2: manual BIN entry (manual_bin / manual_bin_usd) - ZERO network,
    # ZERO coins, ALL TLDs accepted (before the DNRater 6-TLD pre-filter),
    # validated in (0, 10_000_000]. Traced in
    # ai_domain_evaluations (provider='manual', model_requested='manual-user')
    # and, when the domain is in the portfolio, the golden dnrater_* columns
    # are refreshed in the SAME commit.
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
        conn = get_db()
        try:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT id FROM domains WHERE domain_name = ?", (clean,)
            ).fetchone()
            cursor.execute(
                """INSERT INTO ai_domain_evaluations (
                       domain_name, domain_id, evaluation_type, provider, model_requested,
                       model_actual, recommendation, recommendation_confidence,
                       recommendation_probabilities, commercial_score, score_confidence,
                       score_probabilities, brandability_probability, input_tokens,
                       output_tokens, state_snapshot, raw_response, status, created_at
                   ) VALUES (?, ?, 'acquisition', 'manual', 'manual-user', 'manual-user',
                             ?, NULL, '{}', NULL, NULL, '{}', NULL, NULL, NULL, ?, ?, 'completed', ?)""",
                (clean,
                 row['id'] if row is not None else None,
                 'BIN %.2f USD (manual estimate)' % mval_r,
                 json.dumps({'source': 'manual'}, ensure_ascii=False),
                 json.dumps({'source': 'manual', 'manual_bin': mval_r}, ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat())
            )
            eval_id = cursor.lastrowid
            if row is not None:
                cursor.execute(
                    "UPDATE domains SET dnrater_bin_usd = ?, dnrater_estimated_at = ?, dnrater_note = ? "
                    "WHERE id = ?", (mval_r, now_utc, 'Manual Estimate', row['id']))
            conn.commit()
        finally:
            conn.close()
        return jsonify({
            'success': True,
            'domain_name': clean,
            'source': 'manual',
            'dnrater_bin_usd': mval_r,
            'dnrater_estimated_at': now_utc,
            'dnrater_note': 'Manual Estimate',
            'recommended_bin': mval_r,
            'currency': 'USD',
            'in_portfolio': row is not None,
            'evaluation_id': eval_id,
        })

    if not is_tld_supported(clean):
        return jsonify({
            'success': False,
            'domain_name': clean,
            'error_code': 'UNSUPPORTED_TLD',
            'error': 'TLD not supported by DNRater (supported: .ai, .com, .io, .net, .org, .xyz) - no coins were spent.',
        }), 422

    res = DNRATER.appraise(clean, payment_tx=data.get('payment_tx'),
                           payment_network=data.get('payment_network'))
    if res.get('success'):
        now_utc = datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
        bin_usd = float(res['recommended_bin'])
        note = _wino_dnrater_usage_note(res)
        usage_snapshot = json.dumps({
            'daily_used': res.get('daily_used'),
            'daily_limit': res.get('daily_limit'),
            'daily_remaining': res.get('daily_remaining'),
            'coins_remaining': res.get('coins_remaining'),
        }, ensure_ascii=False)
        conn = get_db()
        try:
            cursor = conn.cursor()
            row = cursor.execute(
                "SELECT id FROM domains WHERE domain_name = ?", (clean,)
            ).fetchone()
            # 1) trace the valuation (acquisition context: the candidate may
            #    never enter the portfolio).
            cursor.execute(
                """INSERT INTO ai_domain_evaluations (
                       domain_name, domain_id, evaluation_type, provider, model_requested,
                       model_actual, recommendation, recommendation_confidence,
                       recommendation_probabilities, commercial_score, score_confidence,
                       score_probabilities, brandability_probability, input_tokens,
                       output_tokens, state_snapshot, raw_response, status, created_at
                   ) VALUES (?, ?, 'acquisition', 'dnrater', 'dnrater-appraise', 'dnrater-appraise',
                             ?, NULL, '{}', NULL, NULL, '{}', NULL, NULL, NULL, ?, ?, 'completed', ?)""",
                (clean,
                 row['id'] if row is not None else None,
                 'BIN %.2f USD (recommended resale price)' % bin_usd,
                 usage_snapshot,
                 json.dumps(res, ensure_ascii=False),
                 datetime.now(timezone.utc).isoformat())
            )
            eval_id = cursor.lastrowid
            # 2) portfolio domain already present -> refresh the golden
            #    schema dnrater_* columns (same contract as the
            #    /api/domains/<name>/bin-estimate endpoint).
            if row is not None:
                cursor.execute(
                    "UPDATE domains SET dnrater_bin_usd = ?, dnrater_estimated_at = ?, dnrater_note = ? "
                    "WHERE id = ?", (bin_usd, now_utc, note, row['id']))
            conn.commit()
        finally:
            conn.close()
        return jsonify({
            'success': True,
            'domain_name': clean,
            'dnrater_bin_usd': bin_usd,
            'dnrater_estimated_at': now_utc,
            'dnrater_note': note,
            'recommended_bin': bin_usd,
            'currency': 'USD',
            'usage': {
                'daily_used': res.get('daily_used'),
                'daily_limit': res.get('daily_limit'),
                'daily_remaining': res.get('daily_remaining'),
                'coins_remaining': res.get('coins_remaining'),
            },
            'in_portfolio': row is not None,
            'evaluation_id': eval_id,
        })

    http_code = res.get('status_code') or 502
    error_code = res.get('error_code')
    # A2 (SPEC_WINO_DN): an upstream 401 means "DNRater key missing", not
    # "your CRM session expired" - a raw 401 would fire the global
    # session-expired UI handler. Remap to 503 (valuation unavailable).
    if http_code == 401 or error_code == 'TEST_MODE_BLOCKED':
        http_code = 503
    if http_code == 200:
        http_code = 502  # 200 is reserved for a successful valuation
    return jsonify({
        'success': False,
        'domain_name': clean,
        'error_code': error_code,
        'error': res.get('error'),
        'x402': res.get('x402'),
    }), http_code


@bp.route('/api/wino/combiner-presets')
def api_wino_combiner_presets():
    """Domain Combiner presets: 8 categories (10 words per side) + supported TLDs."""
    return jsonify({'success': True, **wino_combiner_presets()})


@bp.route('/api/wino/combiner-words', methods=['POST'])
def api_wino_combiner_words():
    """Draws prefix/suffix words: lexical bank (default) or LLM (use_ai, transparent fallback)."""
    data = request.json or {}
    try:
        result = wino_combiner_words(
            side=data.get('side') or 'left',
            category=data.get('category') or 'ai_data',
            count=data.get('count', 10),
            use_ai=bool(data.get('use_ai', False)),
            provider=data.get('provider'),
            model=data.get('model'),
        )
    except WinOError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error')}), 400
    return jsonify(result)


@bp.route('/api/wino/combine-check', methods=['POST'])
def api_wino_combine_check():
    """Domain Combiner 100x: up to 100 combinations, deduplicated against portfolio.db (read-only),
    checked in parallel (DoH + RDAP, 10 workers) and scored (local + optional TypeSafe Jev)."""
    data = request.json or {}
    try:
        use_typesafe = bool(data.get('use_typesafe', data.get('evaluate_typesafe', False)))
        result = wino_combine_and_check(
            data.get('left_words') or [],
            data.get('right_words') or [],
            tld=data.get('tld') or '.com',
            use_typesafe=use_typesafe,
            typesafe_model=data.get('typesafe_model'),
        )
    except WinOError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    if not result.get('success'):
        return jsonify({'success': False, 'error': result.get('error')}), 400
    return jsonify(result)


@bp.route('/api/typesafe/status')
def api_typesafe_status():
    """TypeSafe AI connection diagnostic (key validation and accessible models)."""
    return jsonify({'success': True, 'status': TYPESAFE.check_api_status()})


@bp.route('/api/typesafe/evaluate', methods=['POST'])
def api_typesafe_evaluate():
    """Evaluates a candidate (mode='acquisition') or existing (mode='renewal'|'portfolio')
    domain with TypeSafe Jev using a rich evidence dossier.
    Persists the full analysis in the ai_domain_evaluations table of portfolio.db."""
    if not TYPESAFE.is_configured():
        return jsonify({'success': False, 'error': 'TYPESAFE_API_KEY missing from the .env file'}), 400

    data = request.get_json(silent=True) or {}
    raw_domain = data.get('domain') or data.get('domain_name') or ''
    clean_name = normalize_domain_name(raw_domain)
    if not clean_name:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400

    raw_mode = str(data.get('mode') or '').strip().lower()
    eval_type = str(data.get('type') or '').strip().lower()
    req_model = data.get('model')

    conn = get_db()
    try:
        cursor = conn.cursor()
        existing_row = cursor.execute("SELECT * FROM domains WHERE domain_name = ?", (clean_name,)).fetchone()

        if raw_mode in ('renewal', 'portfolio') or eval_type in ('renewal', 'portfolio'):
            effective_mode = 'renewal'
        elif raw_mode == 'acquisition':
            effective_mode = 'acquisition'
        else:
            effective_mode = 'renewal' if existing_row else 'acquisition'

        if effective_mode == 'renewal':
            d_dict = row_to_dict(existing_row) if existing_row else {'domain_name': clean_name}
            did = d_dict.get('id') or 0
            of_info = cursor.execute(
                "SELECT COUNT(*), COALESCE(MAX(amount), 0) FROM offers WHERE domain_id = ?",
                (did,)
            ).fetchone()
            d_dict['offers_count'] = of_info[0] or 0
            d_dict['max_offer'] = float(of_info[1] or 0.0)

            lead_info = cursor.execute(
                "SELECT COUNT(*) FROM leads WHERE domain_id = ? OR lower(domain_name) = ?",
                (did, clean_name)
            ).fetchone()
            d_dict['leads_count'] = int(lead_info[0] or 0) if lead_info else 0

            rc_info = cursor.execute(
                "SELECT COALESCE(SUM(cost), 0) FROM renewal_costs WHERE domain_id = ?",
                (did,)
            ).fetchone()
            d_dict['total_renewal_spend'] = float(rc_info[0] or 0.0) if rc_info else 0.0

            af_row = cursor.execute(
                "SELECT views_30d, leads_30d FROM afternic_sync WHERE domain_name = ?",
                (clean_name,)
            ).fetchone()
            d_dict['views_30d'] = int(af_row[0] or 0) if af_row else 0
            d_dict['leads_30d'] = int(af_row[1] or 0) if af_row else 0

            ev_cnt_row = cursor.execute(
                "SELECT COUNT(*) FROM ai_domain_evaluations WHERE domain_name = ?",
                (clean_name,)
            ).fetchone()
            d_dict['previous_evaluations_count'] = int(ev_cnt_row[0] or 0) if ev_cnt_row else 0

            exp_str = str(d_dict.get('expiration_date') or '')[:10]
            if re.match(r'^\d{4}-\d{2}-\d{2}$', exp_str):
                try:
                    exp_dt = datetime.strptime(exp_str, '%Y-%m-%d').replace(tzinfo=timezone.utc)
                    d_dict['days_until_expiry'] = (exp_dt.date() - datetime.now(timezone.utc).date()).days
                except ValueError:
                    pass

            res = TYPESAFE.evaluate_portfolio(d_dict, model=req_model)
        else:
            evidence = {}
            for k in (
                'source_tool', 'availability', 'investment_thesis', 'buyer_persona',
                'ai_estimated_bin_usd', 'trademark_risk', 'dnrater_bin_usd',
                'registration_cost_usd', 'asking_price_usd', 'local_heuristic_score'
            ):
                if data.get(k) is not None and data.get(k) != '':
                    evidence[k] = data.get(k)

            if evidence.get('dnrater_bin_usd') is None:
                if existing_row and existing_row['dnrater_bin_usd'] is not None:
                    evidence['dnrater_bin_usd'] = float(existing_row['dnrater_bin_usd'])
                else:
                    dnr_ev = cursor.execute(
                        "SELECT recommendation FROM ai_domain_evaluations "
                        "WHERE domain_name = ? AND provider IN ('dnrater', 'manual') "
                        "ORDER BY id DESC LIMIT 1",
                        (clean_name,)
                    ).fetchone()
                    if dnr_ev and dnr_ev[0]:
                        m_bin = re.search(r'BIN\s+([0-9]+(?:\.[0-9]+)?)', str(dnr_ev[0]))
                        if m_bin:
                            evidence['dnrater_bin_usd'] = float(m_bin.group(1))

            res = TYPESAFE.evaluate_acquisition(
                domain_name=clean_name,
                trend_topic=data.get('trend_topic'),
                headline_context=data.get('context') or data.get('reasoning') or data.get('investment_thesis'),
                tld=data.get('tld'),
                model=req_model,
                evidence=evidence or None,
            )
            if existing_row and not res.get('domain_id'):
                res['domain_id'] = existing_row['id']

        cur = conn.cursor()
        cur.execute("""
            INSERT INTO ai_domain_evaluations (
                domain_name, domain_id, evaluation_type, provider, model_requested,
                model_actual, recommendation, recommendation_confidence,
                recommendation_probabilities, commercial_score, score_confidence,
                score_probabilities, brandability_probability, input_tokens,
                output_tokens, state_snapshot, raw_response, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """, (
            res.get('domain_name'),
            res.get('domain_id'),
            res.get('evaluation_type'),
            'typesafe',
            res.get('model_requested'),
            res.get('model_actual'),
            res.get('recommendation'),
            res.get('recommendation_confidence'),
            json.dumps(res.get('recommendation_probabilities') or {}, ensure_ascii=False),
            res.get('commercial_score'),
            res.get('score_confidence'),
            json.dumps(res.get('score_probabilities') or {}, ensure_ascii=False),
            res.get('brandability_probability'),
            res.get('input_tokens'),
            res.get('output_tokens'),
            json.dumps(res.get('state_snapshot') or {}, ensure_ascii=False),
            json.dumps(res.get('raw_response') or {}, ensure_ascii=False),
            'completed'
        ))
        eval_id = cur.lastrowid
        conn.commit()
        res['evaluation_id'] = eval_id
        res['in_portfolio'] = bool(existing_row)
        return jsonify(res)
    except TypeSafeError as tse:
        return jsonify({'success': False, 'error': str(tse)}), 502
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        conn.close()


@bp.route('/api/typesafe/history/<domain_name>')
def api_typesafe_history(domain_name):
    """Returns the TypeSafe evaluation history of a domain from ai_domain_evaluations."""
    clean_name = normalize_domain_name(domain_name)
    if not clean_name:
        return jsonify({'success': False, 'error': 'Invalid domain name'}), 400

    conn = get_db()
    try:
        rows = conn.execute("""
            SELECT id, domain_name, domain_id, evaluation_type, model_actual,
                   recommendation, recommendation_confidence, recommendation_probabilities,
                   commercial_score, score_confidence, brandability_probability,
                   created_at
            FROM ai_domain_evaluations
            WHERE domain_name = ?
            ORDER BY id DESC LIMIT 20
        """, (clean_name,)).fetchall()
        evals = []
        for r in rows:
            d = dict(r)
            try:
                d['recommendation_probabilities'] = json.loads(d['recommendation_probabilities'] or '{}')
            except Exception:
                d['recommendation_probabilities'] = {}
            evals.append(d)
        return jsonify({'success': True, 'domain': clean_name, 'evaluations': evals, 'count': len(evals)})
    finally:
        conn.close()


@bp.route('/api/typesafe/apply_decision/<int:domain_id>', methods=['POST'])
def api_typesafe_apply_decision(domain_id):
    """Applies a validated TypeSafe decision (RENEW, REVIEW or DROP) to domains.jev_decision.
    Never modifies dns_audit_logs (strict separation of responsibilities)."""
    data = request.get_json(silent=True) or {}
    decision = str(data.get('decision') or 'REVIEW').strip().upper()
    if decision not in ('RENEW', 'REVIEW', 'DROP'):
        return jsonify({'success': False, 'error': 'Invalid decision (RENEW | REVIEW | DROP expected)'}), 400

    try:
        confidence = float(data.get('confidence') if data.get('confidence') is not None else 0.5)
    except (TypeError, ValueError):
        confidence = 0.5

    conn = get_db()
    try:
        row = conn.execute("SELECT id, domain_name, status FROM domains WHERE id = ?", (domain_id,)).fetchone()
        if not row:
            return jsonify({'success': False, 'error': 'Domain not found'}), 404

        conn.execute(
            "UPDATE domains SET jev_decision = ?, jev_confidence = ? WHERE id = ?",
            (decision, round(confidence, 4), domain_id)
        )
        conn.commit()
        return jsonify({
            'success': True,
            'domain_id': domain_id,
            'domain_name': row['domain_name'],
            'decision': decision,
            'confidence': round(confidence, 4),
            'message': f"Decision {decision} (confidence: {round(confidence * 100, 1)}%) saved for {row['domain_name']}."
        })
    finally:
        conn.close()

