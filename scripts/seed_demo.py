#!/usr/bin/env python
# -*- coding: ascii -*-
"""seed_demo.py - generate a fully FICTIONAL demo portfolio.db for the
AssetCurators OS dashboard (docker-compose demo start).

Usage:
    python -X utf8 scripts/seed_demo.py [--output ./demo_data/portfolio.db] [--force]

Safety:
  - NEVER touches the live <repo root>/portfolio.db: writing to that exact
    path is REFUSED even with --force.
  - Refuses to overwrite an existing --output file unless --force is given.
  - 100% fictional / anonymous data: no real domain, no personal email, no
    personal IP. All e-mails use @example.com / @assetcurators.example, all
    hostnames use the documentation-only .example TLD, all IPs are in the
    TEST-NET-3 range (203.0.113.0/24).
  - Demo account (documented here and in docker-compose.yml, NOT stored in
    the DB - auth comes from ADMIN_USERNAME / ADMIN_PASSWORD env vars):
        admin / demo-admin-change-me
  - The golden 37-table schema is built by calling the REAL app._ensure_schema()
    on a fresh connection (imported under CRM_NO_BOOT=1 / CRM_TEST_MODE=1 with
    CRM_DATA_DIR pointed at a throwaway temp dir, so the live DB is never
    opened) - the demo DB therefore stays 100% in sync with app.py.
  - No secret (cfg:*) value is ever written to app_settings.
"""
import argparse
import json
import os
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

TS = '2026-12-03T00:00:00'  # deterministic demo timestamp (single value everywhere)


# --------------------------------------------------------------------------
# Demo data definitions (100% fictional)
# --------------------------------------------------------------------------

# Per-registrar fictional base nameservers (documentation .example TLD).
_BASE_NS = {
    'Spaceship': 'ns1.spaceship-demo.example,ns2.spaceship-demo.example',
    'GoDaddy': 'ns1.godaddy-demo.example,ns2.godaddy-demo.example',
    'Namecheap': 'dns1.demo-dns.example,dns2.demo-dns.example',
    'Dynadot': 'ns1.dynadot-demo.example,ns2.dynadot-demo.example',
    'Porkbun': 'ns1.porkbun-demo.example,ns2.porkbun-demo.example',
    'Unstoppable Domains': 'ns1.ud-demo.example,ns2.ud-demo.example',
}

# Marketplace preset NS (mirrors app.DNS_PRESETS).
_PRESET_NS = {
    'afternic': 'ns1.afternic.com,ns2.afternic.com',
    'sedo': 'ns1.sedoparking.com,ns2.sedoparking.com',
    'spaceship': 'launch1.spaceship.net,launch2.spaceship.net',
    'atom': 'ns1.atom.com,ns2.atom.com',
}

CF_NS = {
    14: 'demo1.ns.cloudflare.com,demo2.ns.cloudflare.com',
    15: 'demo3.ns.cloudflare.com,demo4.ns.cloudflare.com',
}

# name, tld, registrar, status, sales_lander, mode, min_offer, floor,
# target, buy_now, purchase_cost, jev_decision, jev_confidence, renewal_cost
DOMAINS = [
    ('novaflux.com',        '.com', 'Spaceship',           'Actif', 'afternic',  'ns_lander',   400,  900, 1400, 1999, 12.00, 'REVIEW', 0.56,  10.49),
    ('agenticvault.ai',     '.ai',  'GoDaddy',             'Actif', 'sovereign', 'keep',        750, 1750, 2800, 3999, 18.00, 'RENEW',  0.71,  75.98),
    ('veridianops.io',      '.io',  'Namecheap',           'Actif', 'afternic',  'redirect',    500, 1100, 1700, 2499, 15.50, 'REVIEW', 0.49,  24.89),
    ('alpinemesh.si',       '.si',  'Dynadot',             'Actif', 'sedo',      'ns_lander',   150,  350,  550,  799,  9.25, 'REVIEW', 0.44,  15.48),
    ('quantumpulse.net',    '.net', 'Porkbun',             'Actif', 'spaceship', 'ns_lander',   250,  600,  950, 1499, 11.00, 'RENEW',  0.62,  18.78),
    ('finledger.org',       '.org', 'Namecheap',           'Actif', 'atom',      'ns_lander',   300,  700, 1100, 1699, 10.75, 'REVIEW', 0.51,  19.18),
    ('orbitscale.com',      '.com', 'Spaceship',           'Vendu', '',          'sold',       1000, 2400, 3600, 4999, 12.00, 'N/A',    0.00,   9.89),
    ('meridianpay.ai',      '.ai',  'GoDaddy',             'Actif', 'sovereign', 'keep',        600, 1400, 2200, 3299, 18.00, 'RENEW',  0.66,  75.98),
    ('kinetichub.si',       '.si',  'Dynadot',             'Actif', 'afternic',  'redirect',    200,  450,  700,  999,  9.25, 'REVIEW', 0.47,  15.48),
    ('synthforge.com',      '.com', 'Unstoppable Domains', 'Vendu', '',          'sold',        800, 1900, 2900, 3999,  8.50, 'N/A',    0.00,   9.89),
    ('vectorgrid.io',       '.io',  'Porkbun',             'Actif', 'unstoppable', 'keep',      350,  800, 1300, 1899, 14.50, 'REVIEW', 0.53,  24.89),
    ('beaconstack.com',     '.com', 'Namecheap',           'Actif', '',          'plain',       900, 2000, 3000, 4499, 13.25, 'RENEW',  0.58,  21.49),
    ('lumenflow.com',       '.com', 'Spaceship',           'Actif', '',          'plain',       700, 1600, 2500, 3599, 11.75, 'REVIEW', 0.52,  10.49),
    ('assetflowdemo.com',   '.com', 'Dynadot',             'Actif', '',          'cloudflare',  500, 1100, 1800, 2599, 12.50, 'REVIEW', 0.48,  17.98),
    ('cloudpulsedemo.io',   '.io',  'GoDaddy',             'Actif', '',          'cloudflare',  400,  900, 1500, 2299, 15.75, 'RENEW',  0.57,  24.89),
]

AFTERNIC_SYNC = [
    # domain_name, list_status, buynow, minbid, floor, intake_style, landing, fast_transfer, views, leads
    ('novaflux.com', 'Listed', 1999, 400, 900, 'buy_now', 'afternic', 'enabled', 42, 3),
    ('veridianops.io', 'Listed', 2499, 500, 1100, 'buy_now', 'afternic', 'enabled', 18, 1),
    ('kinetichub.si', 'Listed', 999, 200, 450, 'buy_now', 'afternic', 'disabled', 7, 0),
]

SELLERHUB_SYNC = [
    # domain_name, display_name, description, status, bin, bin_on, min, min_on
    # (SellerHub is Spaceship's OWN console: only Spaceship-registered domains)
    ('novaflux.com', 'NovaFlux', 'Demo brandable flux name', 'Active', 1999, 1, 400, 1),
    ('lumenflow.com', 'LumenFlow', 'Demo infra brand', 'Active', 3599, 1, 700, 0),
]

ATOM_SYNC = [
    # domain_name, listing_id, status, full_price, selling_price, category, listing_type
    ('finledger.org', 48210, 'active', 1699, 1699, 'Commercial', 'fixed'),
    ('lumenflow.com', 48211, 'active', 3599, 3599, 'Commercial', 'fixed'),
]

SEDO_SYNC = [
    # domain_name, price, min_price, fixed, for_sale
    ('alpinemesh.si', 799, 350, 1, 'yes'),
    ('lumenflow.com', 3599, 1600, 1, 'yes'),
]

DYNA_DOT_SYNC = [
    # domain_name, verify_status, for_sale_type, price, min_offer
    ('alpinemesh.si', 'verified', 'buy_now', 799, 150),
    ('kinetichub.si', 'verified', 'buy_now', 999, 200),
]

UD_SYNC = [
    # domain_name, listing_id, listing_status, price, min_offer
    ('vectorgrid.io', 90210, 'active', 1899, 350),
    ('agenticvault.ai', 90211, 'active', 3999, 750),
]

# leads: domain_name, source, type, buyer_name, buyer_email, buyer_ip,
#        message, status, offer_amount, counter_offer_amount
LEADS = [
    ('novaflux.com', 'afternic', 'Inquiry', 'Demo Buyer', 'demo-buyer@example.com',
     '203.0.113.10', 'Is the BIN on novaflux.com negotiable? We are evaluating a rebrand.',
     'Negotiating', 1200, 1600),
    ('quantumpulse.net', 'lander', 'Offer', 'Lander Visitor', 'demo-buyer2@example.com',
     '203.0.113.21', 'Offer of 1,100 USD for quantumpulse.net, best and final.',
     'Countered', 1100, 1499),
    ('finledger.org', 'manual', 'Inquiry', 'Manual Enquiry', 'demo-inquiry@example.com',
     '203.0.113.33', 'Can you share more details about finledger.org availability?',
     'Contacted', None, None),
]

# offers: domain_name, amount, source, note, buyer_name, buyer_email, buyer_ip, status
OFFERS = [
    ('novaflux.com', 1200, 'Afternic', 'Offer on BIN, room to negotiate', 'Demo Buyer',
     'demo-buyer@example.com', '203.0.113.10', 'Negotiating'),
    ('quantumpulse.net', 1100, 'Sales Lander', 'Lander form offer', 'Lander Visitor',
     'demo-buyer2@example.com', '203.0.113.21', 'Countered'),
]

# sales: domain_name, sale_price, channel, marketplace, outbound_method,
#        closing_method, sale_date, purchase_cost, commission_rate, buyer_info
SALES = [
    ('orbitscale.com', 4999, 'Inbound', 'Afternic', None, 'manual',
     '2026-09-18', 12.00, 0.075, 'demo-buyer@example.com (Afternic escrow)'),
    ('synthforge.com', 3999, 'Outbound', None, 'email', 'manual',
     '2026-10-27', 8.50, 0.075, 'demo-lto@example.com (direct, manual transfer)'),
]

# LTO: domain_name, buyer, total, commission_rate, months_total, months_paid,
#      started_at, next_payment_due, last_payment_at, final_transfer_date
LTO_PLAN = (
    'vectorgrid.io', 'LTO Demo Buyer', 'demo-lto@example.com', 1899.00, 0.075,
    12, 4, '2026-07-01', '2026-11-01', '2026-10-01', '2027-07-31',
)

# expenses: item, amount, type, platform, domain_name, expense_date
EXPENSES = [
    ('Register novaflux.com (1yr)', 12.00, 'Register', 'Spaceship', 'novaflux.com', '2025-03-14'),
    ('Renew beaconstack.com (1yr)', 21.49, 'Renew', 'Namecheap', 'beaconstack.com', '2026-01-20'),
    ('Afternic commission - orbitscale.com sale', 374.93, 'Commission', 'Afternic', 'orbitscale.com', '2026-09-18'),
    ('Demo tooling subscription (Q3)', 19.00, 'Tooling', '', '', '2026-06-05'),
]

# renewal_costs: domain_name, year_number, cost, note
RENEWAL_COSTS = [
    ('novaflux.com', 2025, 9.89, '1st year'),
    ('novaflux.com', 2026, 10.49, '2nd year'),
    ('beaconstack.com', 2025, 20.99, '1st year'),
    ('beaconstack.com', 2026, 21.49, '2nd year'),
    ('alpinemesh.si', 2026, 15.48, '1st year'),
]

# price history: domain_name, field_name, old_value, new_value, changed_at
PRICE_HISTORY = [
    ('novaflux.com', 'buy_now_price', 1799, 1999, '2026-05-02'),
    ('meridianpay.ai', 'target_price', 2000, 2200, '2026-06-11'),
    ('kinetichub.si', 'min_offer', 150, 200, '2026-07-19'),
]

# watchlist: domain_name, target_budget, reason, status, first_available_at,
#            last_check_result
WATCHLIST = [
    ('agentmesh.ai', 2500, 'Strong AI agent niche, short and brandable', 'watching', None, 'taken'),
    ('vaultpilot.com', 1800, 'Security niche, brandable, 2-word', 'watching', None, 'taken'),
    ('ledgerops.io', 950, 'Fintech ops niche, clean 2-word', 'available', '2026-11-28', 'available'),
]

# archive: domain_name, tld, registrar, purchase_cost, renewal_cost, last_bin,
#          reg_date, exp_date, archive_type, reason, lifecycle_stage, recoverable,
#          archived_at
ARCHIVE = [
    ('oldbrandone.com', '.com', 'Spaceship', 15.50, 10.99, 999,
     '2022-04-02', '2026-04-02', 'dropped',
     'Expired - not renewed (low liquidity)', 'redeemable', 1, '2026-04-20'),
    ('oldbrandtwo.net', '.net', 'Porkbun', 11.25, 12.40, 499,
     '2021-09-15', '2025-09-15', 'deleted',
     'Manual purge - duplicate brand', 'unknown', 0, '2025-10-02'),
]

# evaluations: domain_name, domain_id, eval_type, recommendation, confidence,
#              probabilities_json, commercial, score_conf, brandability,
#              input_tokens, output_tokens, created_at
EVALUATIONS = [
    ('novaflux.com', 1, 'portfolio', 'REVIEW', 0.56,
     '{"REVIEW": 0.66, "RENEW": 0.27, "DROP": 0.05, "INSUFFICIENT_DATA": 0.02}',
     0.93, 0.50, 0.97, 1450, 220, '2026-12-01T10:15:00'),
    ('beaconstack.com', 12, 'portfolio', 'RENEW', 0.71,
     '{"RENEW": 0.71, "REVIEW": 0.22, "DROP": 0.05, "INSUFFICIENT_DATA": 0.02}',
     1.80, 0.58, 0.91, 1480, 205, '2026-12-01T10:20:00'),
    ('agentmesh.ai', None, 'acquisition', 'WATCHLIST', 0.44,
     '{"WATCHLIST": 0.55, "SKIP": 0.30, "BUY_NOW": 0.15, "INSUFFICIENT_DATA": 0.00}',
     2.03, 0.44, 0.83, 980, 190, '2026-12-02T09:05:00'),
    ('vaultpilot.com', None, 'acquisition', 'BUY_NOW', 0.61,
     '{"BUY_NOW": 0.61, "WATCHLIST": 0.25, "SKIP": 0.12, "INSUFFICIENT_DATA": 0.02}',
     2.75, 0.55, 0.88, 965, 185, '2026-12-02T09:10:00'),
]

# DNRater manual estimates (demo, 0 coin): domain_name, bin, estimated_at, note
DNRATER = [
    ('novaflux.com', 1278, '2026-11-30', 'Manual demo estimate (no coin spent)'),
    ('beaconstack.com', 950, '2026-11-30', 'Manual demo estimate (no coin spent)'),
    ('agenticvault.ai', 2450, '2026-12-01', 'Manual demo estimate (no coin spent)'),
]

WHITE_LABEL = {
    'white_label_brand_name': 'AssetCurators OS Demo',
    'white_label_accent_color': '#10b742',
    'white_label_storefront_domain': 'store.demo.local',
    'white_label_show_price': '1',
    'white_label_footer': 'AssetCurators OS - Demo Storefront (fictional data)',
}


# --------------------------------------------------------------------------
# Seed logic
# --------------------------------------------------------------------------

def _j(obj):
    return json.dumps(obj, ensure_ascii=False)


def _domain_row_ids(conn):
    ids = {}
    for (name,) in conn.execute('SELECT domain_name FROM domains').fetchall():
        row = conn.execute('SELECT id FROM domains WHERE domain_name = ?', (name,)).fetchone()
        ids[name] = row[0]
    return ids


def seed(output_path):
    """Builds the 37-table schema (real app DDL) + the demo rows. Returns the
    counters dict used for the console summary."""
    conn = sqlite3.connect(output_path)
    counters = {}
    try:
        # 1. Golden schema - the REAL app DDL, 100% in sync with app.py.
        crm._ensure_schema(conn)
        conn.commit()

        # 2. DNS presets (mirrors app.DNS_PRESETS) - UI NS preset list.
        presets = crm.DNS_PRESETS
        n_presets = 0
        for key, p in presets.items():
            ns = p['nameservers']
            conn.execute(
                'INSERT OR IGNORE INTO dns_presets '
                '(name, category, nameserver_1, nameserver_2, nameserver_3, nameserver_4, description) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (key, 'Marketplace', ns[0], ns[1], ns[2] if len(ns) > 2 else None,
                 ns[3] if len(ns) > 3 else None, p['name']))
            n_presets += 1
        counters['dns_presets'] = n_presets

        # 3. Domains (15 fictional, 6 registrars, all price invariants hold).
        # Marketplaces column is derived from the mirror rows above, so the
        # portfolio view and the *sync mirrors always agree.
        mp_members = {}
        for _rows, _mp in ((AFTERNIC_SYNC, 'afternic'), (SELLERHUB_SYNC, 'spaceship'),
                           (ATOM_SYNC, 'atom'), (SEDO_SYNC, 'sedo'),
                           (DYNA_DOT_SYNC, 'dynadot'), (UD_SYNC, 'unstoppable')):
            for _r in _rows:
                mp_members.setdefault(_r[0], set()).add(_mp)
        for idx, (name, tld, registrar, status, sales_lander, mode, min_o,
                  flr, tgt, binp, pcost, jev_d, jev_c, rcost) in enumerate(DOMAINS, start=1):
            if mode == 'ns_lander':
                cur_ns = _PRESET_NS[sales_lander]
                mps = {sales_lander}
            elif mode == 'redirect':
                cur_ns = _BASE_NS[registrar]
                mps = {'afternic'}
            elif mode == 'cloudflare':
                cur_ns = CF_NS[idx]
                mps = set()
            else:  # keep / plain / sold -> base registrar NS
                cur_ns = _BASE_NS[registrar]
                mps = set()
            mps |= mp_members.get(name, set())
            marketplaces = ','.join(sorted(mps))
            dns_provider = 'Cloudflare' if mode == 'cloudflare' else registrar
            _d_cols = ['domain_name', 'tld', 'category', 'jev_decision', 'jev_confidence',
                       'renewal_cost', 'buy_now_price', 'floor_price', 'min_offer',
                       'target_price', 'purchase_cost', 'renewal_date', 'expiration_date',
                       'days_until_expiry', 'length', 'status', 'registrar',
                       'dns_provider', 'dns_configured', 'notes', 'current_nameservers',
                       'base_nameservers', 'marketplaces', 'sales_lander', 'ns_locked',
                       'display_name', 'catchall_status']
            _d_vals = [name, tld, 'Brandable', jev_d, jev_c, rcost, binp, flr, min_o,
                       tgt, pcost,
                       '2027-03-14' if status == 'Actif' else None,
                       '2027-03-14' if status == 'Actif' else None,
                       101 if status == 'Actif' else None,
                       len(name) - len(tld), status, registrar, dns_provider,
                       1 if mode != 'sold' else 0,
                       'Cloudflare production site (demo) - NS locked' if mode == 'cloudflare'
                       else 'Demo domain (fictional data)',
                       cur_ns, _BASE_NS[registrar], marketplaces, sales_lander,
                       1 if mode == 'cloudflare' else 0, name.split('.')[0].title(),
                       'disabled' if mode in ('ns_lander', 'cloudflare', 'redirect') else '']
            assert len(_d_cols) == len(_d_vals), 'domains INSERT mismatch'
            conn.execute(
                'INSERT INTO domains (%s) VALUES (%s)' % (
                    ', '.join(_d_cols), ', '.join('?' * len(_d_cols))), _d_vals)
        counters['domains'] = len(DOMAINS)
        counters['domains_actif'] = sum(1 for d in DOMAINS if d[3] == 'Actif')
        counters['domains_vendu'] = sum(1 for d in DOMAINS if d[3] == 'Vendu')
        counters['cloudflare_ns_locked'] = sum(1 for d in DOMAINS if d[5] == 'cloudflare')

        # DNRater demo estimates on the domains rows.
        for name, binv, at, note in DNRATER:
            conn.execute(
                'UPDATE domains SET dnrater_bin_usd = ?, dnrater_estimated_at = ?, dnrater_note = ? '
                'WHERE domain_name = ?', (binv, at, note, name))
        counters['dnrater_estimates'] = len(DNRATER)

        dids = _domain_row_ids(conn)

        # 4. Marketplace sync mirrors (prices mirror the demo BIN).
        for (name, lst, bn, mb, fl, intake, landing, ft, views, leads) in AFTERNIC_SYNC:
            conn.execute(
                'INSERT INTO afternic_sync (domain_name, list_status, buynow_price, minbid_price, '
                'floor_price, intake_style, landing_page, fast_transfer_status, views_30d, leads_30d, '
                'raw_json, last_synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
                (name, lst, bn, mb, fl, intake, landing, ft, views, leads,
                 _j({'demo': True, 'domain': name, 'buynow': bn}), TS))
        counters['afternic_sync'] = len(AFTERNIC_SYNC)
        for (name, disp, desc, st, binp, bin_on, minp, min_on) in SELLERHUB_SYNC:
            conn.execute(
                'INSERT INTO sellerhub_sync (domain_name, display_name, description, status, '
                'bin_price, bin_price_enabled, min_price, min_price_enabled, raw_json, last_synced_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (name, disp, desc, st, binp, bin_on, minp, min_on,
                 _j({'demo': True, 'domain': name}), TS))
        counters['sellerhub_sync'] = len(SELLERHUB_SYNC)
        for (name, lid, st, full, sell, cat, ltype) in ATOM_SYNC:
            conn.execute(
                'INSERT INTO atom_sync (domain_name, listing_id, status, full_price, selling_price, '
                'category, listing_type, description, raw_json, last_synced_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?)',
                (name, lid, st, full, sell, cat, ltype, 'Demo listing (fictional)',
                 _j({'demo': True, 'domain': name, 'listing_id': lid}), TS))
        counters['atom_sync'] = len(ATOM_SYNC)
        for (name, price, minp, fixed, forsale) in SEDO_SYNC:
            conn.execute(
                'INSERT INTO sedo_sync (domain_name, price, min_price, fixed_price, for_sale, '
                'currency, raw_json, last_synced_at) VALUES (?,?,?,?,?,?,?,?)',
                (name, price, minp, fixed, forsale, 'USD',
                 _j({'demo': True, 'domain': name}), TS))
        counters['sedo_sync'] = len(SEDO_SYNC)
        for (name, verify, fst, price, mino) in DYNA_DOT_SYNC:
            conn.execute(
                'INSERT INTO dynadot_sync (domain_name, verify_status, for_sale_type, price, '
                'min_offer, raw_json, last_synced_at) VALUES (?,?,?,?,?,?,?)',
                (name, verify, fst, price, mino,
                 _j({'demo': True, 'domain': name}), TS))
        counters['dynadot_sync'] = len(DYNA_DOT_SYNC)
        for (name, lid, lst, price, mino) in UD_SYNC:
            conn.execute(
                'INSERT INTO ud_sync (domain_name, listing_id, listing_status, price, min_offer, '
                'raw_json, last_synced_at) VALUES (?,?,?,?,?,?,?)',
                (name, lid, lst, price, mino,
                 _j({'demo': True, 'domain': name, 'listing_id': lid}), TS))
        counters['ud_sync'] = len(UD_SYNC)

        # 5. Sales pipeline: leads, offers, sales, LTO.
        for (name, source, ltype, bname, bmail, bip, msg, st, offer, counter) in LEADS:
            conn.execute(
                'INSERT INTO leads (domain_name, domain_id, source, type, buyer_name, buyer_email, '
                'buyer_ip, message, status, offer_amount, counter_offer_amount, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (name, dids[name], source, ltype, bname, bmail, bip, msg, st,
                 offer, counter, TS, TS))
        counters['leads'] = len(LEADS)
        counters['leads_lander_source'] = sum(1 for l in LEADS if l[1] == 'lander')
        for (name, amount, source, note, bname, bmail, bip, st) in OFFERS:
            conn.execute(
                'INSERT INTO offers (domain_id, amount, source, note, buyer_name, buyer_email, '
                'buyer_ip, status, created_at) VALUES (?,?,?,?,?,?,?,?,?)',
                (dids[name], amount, source, note, bname, bmail, bip, st, TS))
        counters['offers'] = len(OFFERS)
        for (name, price, channel, mp, outm, close_m, sdate, pcost, comm_r, buyer) in SALES:
            comm = round(price * comm_r, 2)
            net = round(price - pcost - comm, 2)
            roi = round(net / pcost * 100, 1) if pcost else 0.0
            conn.execute(
                'INSERT INTO domain_sales (domain_id, sale_price, sale_channel, marketplace, '
                'outbound_method, closing_method, sale_date, purchase_cost, net_profit, '
                'roi_percentage, buyer_info, notes, commission_amount, gross_revenue, currency, '
                'transfer_status) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (dids[name], price, channel, mp, outm, close_m, sdate, pcost, net, roi,
                 buyer, 'Demo sale (fictional)', comm, price, 'USD', 'Completed'))
        counters['domain_sales'] = len(SALES)
        (name, bname, bmail, total, comm_r, months, paid, started, next_due,
         last_pay, final_date) = LTO_PLAN
        per_month = round(total / months, 2)
        comm = round(total * comm_r, 2)
        pcost = 14.50
        payments = _j([{'month': i + 1, 'paid_at': '%d-0%d-01' % (2026, 7 + i),
                        'amount': per_month} for i in range(paid)])
        conn.execute(
            'INSERT INTO installment_plans (domain_name, domain_id, buyer_name, buyer_email, '
            'total_amount, currency, commission_rate, commission_amount, gross_revenue, net_profit, '
            'months_total, months_paid, amount_per_month, started_at, next_payment_due, '
            'last_payment_at, final_transfer_date, status, payments_json, created_at, updated_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (name, dids[name], bname, bmail, total, 'USD', comm_r, comm, total,
             round(total - pcost - comm, 2), months, paid, per_month, started, next_due,
             last_pay, final_date, 'active', payments, TS, TS))
        counters['installment_plans'] = 1

        # 6. Financial journal + renewal history + price history.
        for (item, amount, etype, platform, dname, edate) in EXPENSES:
            conn.execute(
                'INSERT INTO expenses (item, amount, currency, type, direction, platform, '
                'domain_name, expense_date, notes, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                (item, amount, 'USD', etype, 'expense', platform, dname, edate,
                 'Demo ledger entry (fictional)', TS))
        counters['expenses'] = len(EXPENSES)
        for (name, year, cost, note) in RENEWAL_COSTS:
            conn.execute(
                'INSERT INTO renewal_costs (domain_id, year_number, cost, currency, note, created_at) '
                'VALUES (?,?,?,?,?,?)', (dids[name], year, cost, 'USD', note, TS))
        counters['renewal_costs'] = len(RENEWAL_COSTS)
        for (name, field, old_v, new_v, changed) in PRICE_HISTORY:
            conn.execute(
                'INSERT INTO domain_price_history (domain_id, domain_name, field_name, old_value, '
                'new_value, source, changed_at) VALUES (?,?,?,?,?,?,?)',
                (dids[name], name, field, old_v, new_v, 'manual', changed))
        counters['domain_price_history'] = len(PRICE_HISTORY)

        # 7. Watchlist + deleted/dropped archive (with snapshots).
        for (name, budget, reason, st, first_av, last_res) in WATCHLIST:
            conn.execute(
                'INSERT INTO domain_watchlist (domain_name, target_budget, reason, status, '
                'first_available_at, last_checked_at, last_check_result, created_at, updated_at) '
                'VALUES (?,?,?,?,?,?,?,?,?)',
                (name, budget, reason, st, first_av, '2026-12-02T23:00:00', last_res, TS, TS))
        counters['domain_watchlist'] = len(WATCHLIST)
        for (name, tld, reg, pc, rc, lbin, rdate, edate, atype, reason, stage,
             rec, archived) in ARCHIVE:
            snap = _j({'demo': True, 'status_before': 'Actif',
                       'prices': {'min_offer': None, 'floor_price': None,
                                  'target_price': None, 'buy_now_price': lbin},
                       'registrar': reg})
            conn.execute(
                'INSERT INTO deleted_domains_archive (original_domain_id, domain_name, tld, '
                'registrar, purchase_cost, renewal_cost, last_buy_now_price, registration_date, '
                'expiration_date, archive_type, reason, snapshot_json, archived_at, '
                'lifecycle_stage, recoverable) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (None, name, tld, reg, pc, rc, lbin, rdate, edate, atype, reason, snap,
                 archived, stage, rec))
        counters['deleted_domains_archive'] = len(ARCHIVE)

        # 8. AI evaluations (TypeSafe Jev demo rows).
        for (name, did, etype, rec, conf, probs, comm_s, s_conf, brand, tin, tout, at) in EVALUATIONS:
            conn.execute(
                'INSERT INTO ai_domain_evaluations (domain_name, domain_id, evaluation_type, '
                'provider, model_requested, model_actual, recommendation, '
                'recommendation_confidence, recommendation_probabilities, commercial_score, '
                'score_confidence, score_probabilities, brandability_probability, input_tokens, '
                'output_tokens, state_snapshot, raw_response, status, created_at) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (name, did, etype, 'typesafe', 'jev-latest', 'jev-1.14.0', rec, conf, probs,
                 comm_s, s_conf, probs, brand, tin, tout,
                 _j({'demo': True, 'domain': name}), _j({'demo': True}), 'completed', at))
        counters['ai_domain_evaluations'] = len(EVALUATIONS)

        # 9. White-label demo settings (NO cfg:* secret ever written).
        for key, value in WHITE_LABEL.items():
            conn.execute(
                'INSERT OR REPLACE INTO app_settings (key, value) VALUES (?,?)', (key, value))
        counters['white_label_settings'] = len(WHITE_LABEL)

        conn.commit()
        return counters
    finally:
        conn.close()


def main(argv=None):
    p = argparse.ArgumentParser(
        description='Generate a fully fictional demo portfolio.db (AssetCurators OS).')
    p.add_argument('--output', default='./demo_data/portfolio.db',
                   help='Target SQLite path (default: ./demo_data/portfolio.db)')
    p.add_argument('--force', action='store_true',
                   help='Overwrite the target file if it already exists')
    args = p.parse_args(argv)

    target = os.path.abspath(args.output)
    root_db = os.path.abspath(os.path.join(ROOT, 'portfolio.db'))

    # Safety 1: NEVER write the live root database, even with --force.
    if os.path.abspath(target) == root_db:
        print('REFUSED: target is the live root database (%s) - use a different '
              '--output path (e.g. ./demo_data/portfolio.db).' % root_db)
        return 2
    # Safety 2: no silent overwrite without --force.
    if os.path.isdir(target):
        print('REFUSED: %s is a directory.' % target)
        return 2
    if os.path.exists(target) and not args.force:
        print('REFUSED: %s already exists (use --force to overwrite).' % target)
        return 2

    parent = os.path.dirname(target)
    if parent:
        os.makedirs(parent, exist_ok=True)

    # Isolated import of the REAL app (CRM_NO_BOOT=1: no boot side effects).
    # CRM_DATA_DIR points at a throwaway temp dir so app.DB_PATH can never be
    # the live root portfolio.db. An EMPTY placeholder portfolio.db is created
    # first so the import-time first-deployment copy (app.py: live root DB ->
    # DATA_DIR) is skipped entirely - the demo DB stays 100% fictional.
    # CRM_TEST_MODE=1: fail-closed guards active.
    os.environ['CRM_NO_BOOT'] = '1'
    os.environ['CRM_TEST_MODE'] = '1'
    _isolate = tempfile.mkdtemp(prefix='crm_seed_isolate_')
    os.environ['CRM_DATA_DIR'] = _isolate
    open(os.path.join(_isolate, 'portfolio.db'), 'a').close()
    sys.path.insert(0, ROOT)
    os.chdir(ROOT)
    global crm  # module-level so seed() can call crm._ensure_schema()
    import app as crm  # noqa: E402 (must come after the env setup above)

    counters = seed(target)

    # Delete the throwaway isolation volume (it holds a throwaway DB copy).
    try:
        import shutil
        shutil.rmtree(_isolate, ignore_errors=True)
    except Exception:
        pass

    _chk = sqlite3.connect(target)
    try:
        n_tables = _chk.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchone()[0]
    finally:
        _chk.close()
    print('DEMO DB WRITTEN: %s' % target)
    print('  tables: %d (golden schema, in sync with app.py)' % n_tables)
    print('  domains: %d (%d Actif / %d Vendu) - %d registrars, %d Cloudflare ns_locked=1'
          % (counters['domains'], counters['domains_actif'], counters['domains_vendu'],
             len({d[2] for d in DOMAINS}), counters['cloudflare_ns_locked']))
    for key in ('afternic_sync', 'sellerhub_sync', 'atom_sync', 'sedo_sync',
                'dynadot_sync', 'ud_sync'):
        print('  %s: %d' % (key, counters[key]))
    print('  leads: %d (incl. %d source=lander) | offers: %d | sales: %d | LTO plans: %d'
          % (counters['leads'], counters['leads_lander_source'], counters['offers'],
             counters['domain_sales'], counters['installment_plans']))
    print('  expenses: %d | renewal_costs: %d | price_history: %d | watchlist: %d | '
          'archive: %d | evaluations: %d'
          % (counters['expenses'], counters['renewal_costs'],
             counters['domain_price_history'], counters['domain_watchlist'],
             counters['deleted_domains_archive'], counters['ai_domain_evaluations']))
    print('  white_label settings: %d (zero cfg:* secrets)' % counters['white_label_settings'])
    print('  demo account (env-driven, not stored): admin / demo-admin-change-me')
    print('  100% fictional data - no real domain, e-mail, IP or secret.')
    return 0


if __name__ == '__main__':
    sys.exit(main())
