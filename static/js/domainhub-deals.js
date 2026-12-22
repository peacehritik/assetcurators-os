/* Deal Desk (leads/offers/sales/LTO/comps) + Finances (ledger, expenses, insights)
   Loaded after domainhub-core.js (shared helpers via window.*). */
(function () {
    'use strict';

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    var _ddCurrentTab = "leads";
    var _ddSearchTimer = null;
    var _DD_LEAD_STATUSES = ["New", "Contacted", "Negotiating", "Countered", "Accepted", "Declined", "Spam", "Closed"];
    var _DD_OFFER_STATUSES = ["New", "Negotiating", "Countered", "Accepted", "Declined", "Spam"];
    var _DD_TRANSFER_STATUSES = ["Pending EPP", "In Progress", "Completed"];

    window._ddActiveTabName = function () {
        var active = document.querySelector("#deal-desk-tabs [data-deals-tab].active");
        return active ? active.getAttribute("data-deals-tab") : _ddCurrentTab;
    };

    window._ddSearchDebounce = function (tab) {
        if (_ddSearchTimer) clearTimeout(_ddSearchTimer);
        _ddSearchTimer = setTimeout(function () {
            _ddSearchTimer = null;
            window.loadDealsTabContent(tab);
        }, 400);
    };

    window.loadDealDeskOverview = function () {
        fetch("/api/deal_desk", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    // CON-F10 (BATCH-2): an overview failure must be VISIBLE.
                    var k0 = document.getElementById("dd-kpis");
                    if (k0) k0.innerHTML = '<span class="dh-dd-kpi" style="color:#b91c1c;">Deal Desk overview unavailable (' +
                        escapeHtml((d && d.error) || "unknown error") + ') - reload the view to retry.</span>';
                    return;
                }
                var openLeads = (d.leads.counts.New || 0) + (d.leads.counts.Contacted || 0) +
                    (d.leads.counts.Negotiating || 0) + (d.leads.counts.Countered || 0);
                var openOffers = (d.offers.counts.New || 0) + (d.offers.counts.Negotiating || 0) +
                    (d.offers.counts.Countered || 0);
                var kpis = document.getElementById("dd-kpis");
                if (kpis) {
                    kpis.innerHTML =
                        '<span class="dh-dd-kpi">Open leads: ' + openLeads + ' (' + formatUsdKpi(d.leads.open_pipeline_value) + ' pipeline)</span>' +
                        '<span class="dh-dd-kpi">Open offers: ' + openOffers + ' (net ' + formatUsdKpi(d.offers.open_value) + ')</span>' +
                        '<span class="dh-dd-kpi">Sales this month: ' + d.sales.month.count + ' (net ' + formatUsdKpi(d.sales.month.net) + ')</span>' +
                        '<span class="dh-dd-kpi">All-time sales: ' + d.sales.all.count + ' (net ' + formatUsdKpi(d.sales.all.net) + ' / fees ' + formatUsdKpi(d.sales.all.commissions) + ')</span>' +
                        '<span class="dh-dd-kpi">LTO active: ' + d.installments.active + ' (' + formatUsdKpi(d.installments.active_value) + ')</span>' +
                        '<span class="dh-dd-kpi">Market comps: ' + d.market_comps.count + '</span>';
                }
                var setCount = function (id, v) {
                    var el = document.getElementById(id);
                    if (el) el.textContent = String(v);
                };
                setCount("dd-count-leads", openLeads);
                setCount("dd-count-offers", openOffers);
                setCount("dd-count-sales", d.sales.all.count);
                setCount("dd-count-lto", d.installments.active);
                setCount("dd-count-comps", d.market_comps.count);
                var sb = document.getElementById("sb-count-deals");
                if (sb) sb.textContent = String(openLeads + openOffers);
            })
            .catch(function (e) {
                // CON-F10 (BATCH-2): network failures must be VISIBLE.
                var k = document.getElementById("dd-kpis");
                if (k) k.innerHTML = '<span class="dh-dd-kpi" style="color:#b91c1c;">Deal Desk overview unavailable (' +
                    escapeHtml(e && e.message ? e.message : "network error") + ') - reload the view to retry.</span>';
            });
    };

    window.switchDealsTab = function (tab, btnEl) {
        var allowed = ["leads", "offers", "sales", "lto", "comps"];
        if (allowed.indexOf(tab) === -1) tab = "leads";
        _ddCurrentTab = tab;
        var tabs = document.querySelectorAll("#deal-desk-tabs [data-deals-tab]");
        for (var i = 0; i < tabs.length; i++) {
            tabs[i].classList.toggle("active", tabs[i].getAttribute("data-deals-tab") === tab);
        }
        if (btnEl) btnEl.classList.add("active");
        var panels = { leads: "dd-panel-leads", offers: "dd-panel-offers", sales: "dd-panel-sales",
                       lto: "dd-panel-lto", comps: "dd-panel-comps" };
        for (var key in panels) {
            var el = document.getElementById(panels[key]);
            if (el) el.style.display = (key === tab) ? "" : "none";
        }
        window.loadDealsTabContent(tab);
    };

    window.loadDealsTabContent = function (tab) {
        if (tab === "offers") window.loadDealsOffers();
        else if (tab === "sales") window.loadDealsSales();
        else if (tab === "lto") window.loadDealsLto();
        else if (tab === "comps") window.loadDealsComps();
        else window.loadDealsLeads();
    };

    function _ddStatusOptions(current, statuses) {
        var html = '<option value="">change...</option>';
        for (var i = 0; i < statuses.length; i++) {
            html += '<option value="' + escapeHtml(statuses[i]) + '"' +
                (statuses[i] === current ? ' selected' : '') + '>' + escapeHtml(statuses[i]) + '</option>';
        }
        return html;
    }
    window._ddStatusOptions = _ddStatusOptions;

    // ---- LEADS ----
    window.loadDealsLeads = function () {
        var tbody = document.getElementById("dd-leads-tbody");
        if (!tbody) return;
        var stEl = document.getElementById("dd-lead-status-filter");
        var srcEl = document.getElementById("dd-lead-source-filter");
        var seEl = document.getElementById("dd-lead-search");
        var qs = "/api/leads?limit=200";
        if (stEl && stEl.value) qs += "&status=" + encodeURIComponent(stEl.value);
        if (srcEl && srcEl.value) qs += "&source=" + encodeURIComponent(srcEl.value);
        if (seEl && seEl.value.trim()) qs += "&search=" + encodeURIComponent(seEl.value.trim());
        tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading leads...</td></tr>';
        fetch(qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="9" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load leads.") + "</td></tr>";
                    return;
                }
                if (!d.items.length) {
                    tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No lead for this filter.</td></tr>';
                    return;
                }
                var html = "";
                d.items.forEach(function (it) {
                    var msg = it.message || "";
                    var msgShort = msg.length > 90 ? msg.slice(0, 90) + "..." : msg;
                    var buyer = [it.buyer_name, it.buyer_email].filter(Boolean).join(" / ") || "-";
                    var canConvert = (it.status !== "Closed") && (it.status !== "Spam") && (it.status !== "Declined");
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(it.domain_name) +
                            (it.domain_status ? '<div style="font-size:10.5px; color:var(--dh-text-muted); font-weight:400;">domain: ' + escapeHtml(it.domain_status) + '</div>' : '') + '</td>' +
                        '<td>' + escapeHtml(buyer) + '</td>' +
                        '<td>' + escapeHtml(it.source) + ' / ' + escapeHtml(it.type || "Inquiry") + '</td>' +
                        '<td style="max-width:230px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="' + escapeHtml(msg) + '">' + escapeHtml(msgShort || "-") + '</td>' +
                        '<td>' + (it.offer_amount != null ? escapeHtml(formatUsd(it.offer_amount)) : "-") + '</td>' +
                        '<td>' + (it.counter_offer_amount != null ? escapeHtml(formatUsd(it.counter_offer_amount)) : "-") + '</td>' +
                        '<td><select style="font-size:11px; padding:3px 4px;" data-dd-lead-id="' + escapeHtml(String(it.id)) + '" onchange="dealLeadStatus(this)">' +
                            _ddStatusOptions(it.status, _DD_LEAD_STATUSES) + '</select></td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(it.created_at || "").replace("T", " ").slice(0, 16)) + '</td>' +
                        '<td style="white-space:nowrap;">' +
                            (canConvert ? '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" data-dd-lead-id="' + escapeHtml(String(it.id)) +
                                '" data-dd-lead-offer="' + escapeHtml(String(it.offer_amount != null ? it.offer_amount : "")) +
                                '" onclick="dealLeadConvert(this)">Convert to Sale</button>' : "") +
                        '</td></tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="9" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.dealLeadStatus = function (sel) {
        var id = Number(sel.getAttribute("data-dd-lead-id"));
        var status = sel.value;
        if (!id || !status) return;
        var body = { status: status };
        if (status === "Countered") {
            var v = window.prompt("Counter offer amount (USD) for this lead (leave empty for no amount):");
            if (v !== null && v.trim() !== "") {
                var n = Number(v);
                if (isNaN(n) || n < 0) {
                    window.showDhToast("Invalid counter-offer amount.", true);
                    return;
                }
                body.counter_offer_amount = n;
            }
        }
        fetch("/api/leads/" + id + "/status", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(body)
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast("Lead #" + id + " status -> " + status + ".");
                window.loadDealsLeads();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
    };

    window.dealLeadConvert = function (btn) {
        var id = Number(btn.getAttribute("data-dd-lead-id"));
        var offerAttr = btn.getAttribute("data-dd-lead-offer");
        var offer = (offerAttr !== null && offerAttr !== "") ? Number(offerAttr) : 0;
        var pv = window.prompt("Sale price (USD):", offer > 0 ? String(offer) : "");
        if (pv === null) return;
        var priceNum = Number(pv);
        if (isNaN(priceNum) || priceNum <= 0) {
            window.showDhToast("A positive sale price is required.", true);
            return;
        }
        var cv = window.prompt("Marketplace commission rate in % (e.g. 10 for SellerHub, 15/20 Afternic - empty = 0):", "10");
        var comm = 0;
        if (cv !== null && cv.trim() !== "") {
            var cn = Number(cv);
            if (isNaN(cn) || cn < 0 || cn > 100) {
                window.showDhToast("Commission rate must be between 0 and 100.", true);
                return;
            }
            comm = cn;
        }
        if (!window.confirm("Convert lead #" + id + " into a sale at " + formatUsd(priceNum) + " (commission " + comm + "%)?\n" +
            "The domain will be set to 'Vendu' and delisted everywhere (Universal Cascade Delist).")) {
            return;
        }
        _runAct("dealLeadConvert:" + id, function () {
            return fetch("/api/leads/" + id + "/convert", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ price: priceNum, commission_rate: comm })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast(res.d.message + " (net " + formatUsd(res.d.net_profit) + ")");
                if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
                    window.loadDealsLeads();
                    window.loadDealDeskOverview();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Convert Lead to Sale" });
    };

    window.dealLeadAdd = function () {
        var domEl = document.getElementById("dd-lead-new-domain");
        var buyerEl = document.getElementById("dd-lead-new-buyer");
        var emailEl = document.getElementById("dd-lead-new-email");
        var amountEl = document.getElementById("dd-lead-new-amount");
        var msgEl = document.getElementById("dd-lead-new-message");
        var dom = domEl ? domEl.value.trim() : "";
        if (!dom) {
            window.showDhToast("Enter the domain the lead is about.", true);
            return;
        }
        var amount = null;
        if (amountEl && amountEl.value !== "") {
            amount = Number(amountEl.value);
            if (isNaN(amount) || amount < 0) amount = null;
        }
        _runAct("dealLeadAdd:" + dom, function () {
            return fetch("/api/leads", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                domain_name: dom,
                source: "manual",
                type: "Inquiry",
                buyer_name: buyerEl ? buyerEl.value.trim() : "",
                buyer_email: emailEl ? emailEl.value.trim() : "",
                offer_amount: amount,
                message: msgEl ? msgEl.value.trim() : ""
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                if (domEl) domEl.value = "";
                if (buyerEl) buyerEl.value = "";
                if (emailEl) emailEl.value = "";
                if (amountEl) amountEl.value = "";
                if (msgEl) msgEl.value = "";
                window.showDhToast("Lead created for " + res.d.domain + ".");
                window.loadDealsLeads();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
        }, { label: "Add Lead", domain: dom });
    };

    // ---- OFFERS ----
    window.loadDealsOffers = function () {
        var tbody = document.getElementById("dd-offers-tbody");
        if (!tbody) return;
        var stEl = document.getElementById("dd-offer-status-filter");
        var seEl = document.getElementById("dd-offer-search");
        var qs = "/api/offers?limit=200";
        if (stEl && stEl.value) qs += "&status=" + encodeURIComponent(stEl.value);
        if (seEl && seEl.value.trim()) qs += "&search=" + encodeURIComponent(seEl.value.trim());
        tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading offers...</td></tr>';
        fetch(qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load offers.") + "</td></tr>";
                    return;
                }
                if (!d.items.length) {
                    tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No offer for this filter.</td></tr>';
                    return;
                }
                var html = "";
                d.items.forEach(function (it) {
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(it.domain_name || ("domain #" + it.domain_id)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(it.amount)) + '</td>' +
                        '<td>' + escapeHtml(it.source || "-") + '</td>' +
                        '<td>' + escapeHtml(it.buyer_email || "-") + '</td>' +
                        '<td><select style="font-size:11px; padding:3px 4px;" data-dd-offer-id="' + escapeHtml(String(it.id)) + '" onchange="dealOfferStatus(this)">' +
                            _ddStatusOptions(it.status || "New", _DD_OFFER_STATUSES) + '</select></td>' +
                        '<td>' + (it.counter_offer_amount != null ? escapeHtml(formatUsd(it.counter_offer_amount)) : "-") + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(it.created_at || "").replace("T", " ").slice(0, 16)) + '</td>' +
                        '<td style="white-space:nowrap;">' +
                            (it.domain_id ? '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" data-dd-domain-id="' + escapeHtml(String(it.domain_id)) +
                                '" data-dd-offer-amount="' + escapeHtml(String(it.amount)) +
                                '" data-dd-offer-source="' + escapeHtml(it.source || "") +
                                '" data-dd-offer-domain="' + escapeHtml(it.domain_name || "") +
                                '" onclick="dealOfferRecordSale(this)">Record Sale</button>' : "") +
                        '</td></tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.dealOfferStatus = function (sel) {
        var id = Number(sel.getAttribute("data-dd-offer-id"));
        var status = sel.value;
        if (!id || !status) return;
        var body = { status: status };
        if (status === "Countered") {
            var v = window.prompt("Counter offer amount (USD) (leave empty for no amount):");
            if (v !== null && v.trim() !== "") {
                var n = Number(v);
                if (isNaN(n) || n < 0) {
                    window.showDhToast("Invalid counter-offer amount.", true);
                    return;
                }
                body.counter_offer_amount = n;
            }
        }
        fetch("/api/offers/" + id + "/status", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(body)
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast("Offer #" + id + " status -> " + status + ".");
                window.loadDealsOffers();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
    };

    window.dealOfferRecordSale = function (btn) {
        var domId = Number(btn.getAttribute("data-dd-domain-id"));
        var amount = Number(btn.getAttribute("data-dd-offer-amount") || 0);
        var src = btn.getAttribute("data-dd-offer-source") || "";
        var dom = btn.getAttribute("data-dd-offer-domain") || "";
        if (!domId) return;
        var pv = window.prompt("Sale price for " + dom + " (USD):", amount > 0 ? String(amount) : "");
        if (pv === null) return;
        var priceNum = Number(pv);
        if (isNaN(priceNum) || priceNum <= 0) {
            window.showDhToast("A positive sale price is required.", true);
            return;
        }
        if (!window.confirm("Record the sale of " + dom + " at " + formatUsd(priceNum) + " (source: " + (src || "unknown") + ")?\n" +
            "The domain will be set to 'Vendu' and delisted everywhere (Universal Cascade Delist).")) {
            return;
        }
        _runAct("dealOfferSale:" + domId, function () {
            return fetch("/api/record_sale", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ domain_id: domId, sale_price: priceNum, sale_channel: "Inbound", marketplace: src })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast(res.d.message || (dom + " : sale recorded."));
                if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
                    window.loadDealsOffers();
                    window.loadDealDeskOverview();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Record Sale", domain: dom });
    };

    // ---- SALES & TRANSFERS ----
    window.loadDealsSales = function () {
        var tbody = document.getElementById("dd-sales-tbody");
        if (!tbody) return;
        var seEl = document.getElementById("dd-sale-search");
        var qs = "/api/sales?limit=200";
        if (seEl && seEl.value.trim()) qs += "&search=" + encodeURIComponent(seEl.value.trim());
        tbody.innerHTML = '<tr><td colspan="11" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading sales...</td></tr>';
        fetch(qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load sales.") + "</td></tr>";
                    return;
                }
                var t = d.totals || {};
                var kpis = document.getElementById("dd-sales-kpis");
                if (kpis) {
                    kpis.innerHTML =
                        '<span class="dh-dd-kpi">Sales: ' + (t.count || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Gross: ' + formatUsdKpi(t.gross || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Net: ' + formatUsdKpi(t.net || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Marketplace fees: ' + formatUsdKpi(t.commissions || 0) + '</span>';
                }
                if (!d.items.length) {
                    tbody.innerHTML = '<tr><td colspan="11" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No sale recorded yet.</td></tr>';
                    return;
                }
                var html = "";
                d.items.forEach(function (s) {
                    var comm = Number(s.commission_amount || 0);
                    var price = Number(s.sale_price || 0);
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(s.domain_name || ("domain #" + s.domain_id)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(price)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(comm)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(s.gross_revenue != null ? s.gross_revenue : price - comm)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(Number(s.purchase_cost || 0))) + '</td>' +
                        '<td style="font-weight:700; color:' + (Number(s.net_profit || 0) >= 0 ? 'var(--dh-emerald-600)' : '#be123c') + ';">' +
                            escapeHtml(formatUsd(Number(s.net_profit || 0))) + '</td>' +
                        '<td>' + escapeHtml(s.currency || "USD") + '</td>' +
                        '<td>' + escapeHtml(s.sale_platform || s.marketplace || s.sale_channel || "-") + '</td>' +
                        '<td style="max-width:180px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="' + escapeHtml(s.buyer_info || "") + '">' +
                            escapeHtml(s.buyer_info || "-") + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(s.sale_date || "").slice(0, 10)) + '</td>' +
                        '<td><select style="font-size:11px; padding:3px 4px;" data-dd-sale-id="' + escapeHtml(String(s.id)) + '" onchange="dealSaleTransfer(this)">' +
                            _ddStatusOptions(s.transfer_status || "Pending EPP", _DD_TRANSFER_STATUSES) + '</select></td>' +
                        '</tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.dealSaleTransfer = function (sel) {
        var id = Number(sel.getAttribute("data-dd-sale-id"));
        var status = sel.value;
        if (!id || !status) return;
        fetch("/api/sales/" + id + "/transfer", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ transfer_status: status })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast("Sale #" + id + " transfer -> " + status + ".");
                window.loadDealsSales();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
    };

    // ---- LTO / INSTALLMENTS ----
    window.loadDealsLto = function () {
        var tbody = document.getElementById("dd-lto-tbody");
        if (!tbody) return;
        var stEl = document.getElementById("dd-lto-status-filter");
        var finEl = document.getElementById("dd-lto-finished-cb");
        var seEl = document.getElementById("dd-lto-search");
        var qs = "/api/installments?limit=200";
        if (stEl && stEl.value) qs += "&status=" + encodeURIComponent(stEl.value);
        if (finEl && finEl.checked) qs += "&finished=1";
        if (seEl && seEl.value.trim()) qs += "&search=" + encodeURIComponent(seEl.value.trim());
        tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading installment plans...</td></tr>';
        fetch(qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="10" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load installment plans.") + "</td></tr>";
                    return;
                }
                var t = d.totals || {};
                var kpis = document.getElementById("dd-lto-kpis");
                if (kpis) {
                    kpis.innerHTML =
                        '<span class="dh-dd-kpi">Active plans: ' + (t.active || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Total value: ' + formatUsdKpi(t.total_value || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Paid: ' + formatUsdKpi(t.paid || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Remaining: ' + formatUsdKpi(t.remaining || 0) + '</span>';
                }
                if (!d.items.length) {
                    tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No installment plan for this filter.</td></tr>';
                    return;
                }
                var html = "";
                d.items.forEach(function (p) {
                    var stColor = p.status === "active" ? "#1d4ed8" : (p.status === "completed" ? "#047857" : "#be123c");
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(p.domain_name) +
                            (p.buyer_name ? '<div style="font-size:10.5px; color:var(--dh-text-muted); font-weight:400;">' + escapeHtml(p.buyer_name) + '</div>' : '') + '</td>' +
                        '<td>' + escapeHtml(formatUsd(p.total_amount)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(p.paid_amount || 0)) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(p.amount_per_month)) + '</td>' +
                        '<td>' + (p.months_paid || 0) + " / " + p.months_total + '</td>' +
                        '<td><select style="font-size:11px; padding:3px 4px;" data-dd-plan-id="' + escapeHtml(String(p.id)) + '" onchange="dealLtoStatus(this)">' +
                            '<option value="">change...</option>' +
                            '<option value="active"' + (p.status === "active" ? " selected" : "") + '>active</option>' +
                            '<option value="completed"' + (p.status === "completed" ? " selected" : "") + '>completed</option>' +
                            '<option value="defaulted"' + (p.status === "defaulted" ? " selected" : "") + '>defaulted</option>' +
                            '</select></td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(p.final_transfer_date || "-") + '</td>' +
                        '<td style="color:' + (p.status === "active" ? stColor : "var(--dh-text-muted)") + ';">' + escapeHtml(p.next_payment_due || "-") + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(p.started_at || "").slice(0, 10)) + '</td>' +
                        '<td style="white-space:nowrap;">' +
                            (p.status === "active"
                                ? '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" data-dd-plan-id="' + escapeHtml(String(p.id)) +
                                    '" data-dd-per-month="' + escapeHtml(String(p.amount_per_month)) +
                                    '" onclick="dealLtoPayment(this)">Record Payment</button>'
                                : '<span style="font-size:11px; color:var(--dh-text-muted);">' + escapeHtml(p.status) + '</span>') +
                        '</td></tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="10" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.dealLtoAdd = function () {
        var domEl = document.getElementById("dd-lto-new-domain");
        var buyerEl = document.getElementById("dd-lto-new-buyer");
        var totalEl = document.getElementById("dd-lto-new-total");
        var monthsEl = document.getElementById("dd-lto-new-months");
        var commEl = document.getElementById("dd-lto-new-comm");
        var finalEl = document.getElementById("dd-lto-new-final");
        var dom = domEl ? domEl.value.trim() : "";
        var total = Number(totalEl && totalEl.value);
        var months = Number(monthsEl && monthsEl.value);
        if (!dom) {
            window.showDhToast("Enter the domain sold on installments.", true);
            return;
        }
        if (isNaN(total) || total <= 0) {
            window.showDhToast("A positive total amount is required.", true);
            return;
        }
        if (isNaN(months) || months < 1 || months > 60) {
            window.showDhToast("Months must be between 1 and 60.", true);
            return;
        }
        var comm = 0;
        if (commEl && commEl.value !== "") {
            comm = Number(commEl.value);
            if (isNaN(comm) || comm < 0 || comm > 100) {
                window.showDhToast("Commission rate must be between 0 and 100.", true);
                return;
            }
        }
        _runAct("dealLtoAdd:" + dom, function () {
            return fetch("/api/installments", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                domain_name: dom,
                buyer_name: buyerEl ? buyerEl.value.trim() : "",
                total_amount: total,
                months_total: months,
                commission_rate: comm,
                final_transfer_date: finalEl ? finalEl.value : ""
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                if (domEl) domEl.value = "";
                if (buyerEl) buyerEl.value = "";
                if (totalEl) totalEl.value = "";
                if (commEl) commEl.value = "";
                if (finalEl) finalEl.value = "";
                window.showDhToast("LTO plan created: " + formatUsd(res.d.amount_per_month) + " x " + months +
                    " months (net " + formatUsd(res.d.net_profit) + ").");
                window.loadDealsLto();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
        }, { label: "Create LTO Plan", domain: dom });
    };

    window.dealLtoPayment = function (btn) {
        var id = Number(btn.getAttribute("data-dd-plan-id"));
        var perMonth = Number(btn.getAttribute("data-dd-per-month") || 0);
        if (!id) return;
        var pv = window.prompt("Payment amount (USD) - default: " + formatUsd(perMonth) + ":", perMonth > 0 ? String(perMonth) : "");
        if (pv === null) return;
        var amount = Number(pv);
        if (isNaN(amount) || amount <= 0) {
            window.showDhToast("A positive amount is required.", true);
            return;
        }
        _runAct("dealLtoPay:" + id, function () {
            return fetch("/api/installments/" + id + "/payment", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ amount: amount, method: "manual" })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                var msg = "Payment " + formatUsd(amount) + " recorded (" + res.d.months_paid + " month(s) paid";
                if (res.d.status === "completed") {
                    msg += ") - plan COMPLETED, final transfer due.";
                } else {
                    msg += ") - next payment due " + (res.d.next_payment_due || "-") + " (" + formatUsd(res.d.remaining_amount) + " remaining)";
                }
                window.showDhToast(msg);
                    window.loadDealsLto();
                    window.loadDealDeskOverview();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Record LTO Payment" });
    };

    window.dealLtoStatus = function (sel) {
        var id = Number(sel.getAttribute("data-dd-plan-id"));
        var status = sel.value;
        if (!id || !status) return;
        if (status === "completed" && !window.confirm("Mark this plan as completed? The final transfer date will be set to today.")) return;
        if (status === "defaulted" && !window.confirm("Mark this plan as DEFAULTED (buyer stopped paying)?")) return;
        fetch("/api/installments/" + id + "/status", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ status: status })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast("Plan #" + id + " status -> " + status + ".");
                window.loadDealsLto();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
    };

    // ---- MARKET COMPS (NameBio / web) ----
    window.loadDealsComps = function () {
        var tbody = document.getElementById("dd-comps-tbody");
        if (!tbody) return;
        tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading market comps...</td></tr>';
        fetch("/api/market_sales", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load market comps.") + "</td></tr>";
                    return;
                }
                var st = d.stats || {};
                var kpis = document.getElementById("dd-comps-kpis");
                if (kpis) {
                    var bs = st.by_source || {};
                    kpis.innerHTML =
                        '<span class="dh-dd-kpi">Comps: ' + (st.count || 0) + ' (NameBio ' + (bs.namebio || 0) + ' / web ' + (bs.web || 0) + ')</span>' +
                        '<span class="dh-dd-kpi">Total value: ' + formatUsdKpi(st.total_value || 0) + '</span>' +
                        '<span class="dh-dd-kpi">Average: ' + formatUsdKpi(st.avg_price || 0) + '</span>';
                }
                if (!d.sales.length) {
                    tbody.innerHTML = '<tr><td colspan="8" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No market comp recorded yet.</td></tr>';
                    return;
                }
                var html = "";
                d.sales.forEach(function (s) {
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(s.domain_name) + '</td>' +
                        '<td>' + escapeHtml(formatUsd(s.sale_price)) + '</td>' +
                        '<td>' + escapeHtml(s.platform || "-") + '</td>' +
                        '<td>' + escapeHtml(s.source) + '</td>' +
                        '<td>' + escapeHtml(s.domainer || "-") + '</td>' +
                        '<td style="max-width:220px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="' + escapeHtml(s.notes || "") + '">' + escapeHtml(s.notes || "-") + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(s.sale_date || "").slice(0, 10)) + '</td>' +
                        '<td><button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-dd-comp-id="' + escapeHtml(String(s.id)) +
                            '" data-dd-comp-domain="' + escapeHtml(s.domain_name) +
                            '" onclick="dealCompDelete(this)" style="color:#be123c; border-color:#fecdd3;">Delete</button></td>' +
                        '</tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.dealCompAdd = function () {
        var domEl = document.getElementById("dd-comp-new-domain");
        var priceEl = document.getElementById("dd-comp-new-price");
        var platEl = document.getElementById("dd-comp-new-platform");
        var srcEl = document.getElementById("dd-comp-new-source");
        var domainerEl = document.getElementById("dd-comp-new-domainer");
        var notesEl = document.getElementById("dd-comp-new-notes");
        var dom = domEl ? domEl.value.trim() : "";
        var price = Number(priceEl && priceEl.value);
        if (!dom) {
            window.showDhToast("Enter the sold domain.", true);
            return;
        }
        if (isNaN(price) || price <= 0) {
            window.showDhToast("A positive sale price is required.", true);
            return;
        }
        _runAct("dealCompAdd:" + dom, function () {
            return fetch("/api/market_sales", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                domain: dom,
                sale_price: price,
                platform: platEl ? platEl.value.trim() : "",
                source: srcEl ? srcEl.value : "namebio",
                domainer: domainerEl ? domainerEl.value.trim() : "",
                notes: notesEl ? notesEl.value.trim() : ""
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                if (domEl) domEl.value = "";
                if (priceEl) priceEl.value = "";
                if (platEl) platEl.value = "";
                if (domainerEl) domainerEl.value = "";
                if (notesEl) notesEl.value = "";
                window.showDhToast("Market comp added: " + dom + " @" + formatUsd(price) + ".");
                window.loadDealsComps();
                window.loadDealDeskOverview();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
        }, { label: "Add Market Comp", domain: dom });
    };

    window.dealCompDelete = function (btn) {
        var id = Number(btn.getAttribute("data-dd-comp-id"));
        var dom = btn.getAttribute("data-dd-comp-domain") || "";
        if (!id) return;
        if (!window.confirm("Delete the market comp for " + dom + "?")) return;
        _runAct("dealCompDelete:" + id, function () {
            return fetch("/api/market_sales", {
                method: "DELETE",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ id: id })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                window.showDhToast("Market comp deleted (" + dom + ").");
                    window.loadDealsComps();
                    window.loadDealDeskOverview();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Delete Market Comp", domain: dom });
    };

    // ============ FINANCES & INSIGHTS (Phase 6B: financial ledger + analytics) ============
    var _finCurrentTab = "ledger";
    var _finSearchTimer = null;

    window._finActiveTabName = function () {
        var active = document.querySelector("#fin-tabs [data-fin-tab].active");
        return active ? active.getAttribute("data-fin-tab") : _finCurrentTab;
    };

    window._finSearchDebounce = function () {
        if (_finSearchTimer) clearTimeout(_finSearchTimer);
        _finSearchTimer = setTimeout(function () {
            _finSearchTimer = null;
            window.loadFinancesLedger();
        }, 400);
    };

    window.switchFinancesTab = function (tab, btnEl) {
        if (tab !== "insights") tab = "ledger";
        _finCurrentTab = tab;
        var tabs = document.querySelectorAll("#fin-tabs [data-fin-tab]");
        for (var i = 0; i < tabs.length; i++) {
            tabs[i].classList.toggle("active", tabs[i].getAttribute("data-fin-tab") === tab);
        }
        if (btnEl) btnEl.classList.add("active");
        var ledgerEl = document.getElementById("fin-panel-ledger");
        var insightsEl = document.getElementById("fin-panel-insights");
        if (ledgerEl) ledgerEl.style.display = (tab === "ledger") ? "" : "none";
        if (insightsEl) insightsEl.style.display = (tab === "insights") ? "" : "none";
        window.loadFinancesView();
    };

    window.loadFinancesView = function () {
        if (_finActiveTabName() === "insights") {
            window.loadFinancesInsights();
        } else {
            window.loadFinancesLedger();
        }
    };

    function _finBarList(elId, rows, valueFmt) {
        var el = document.getElementById(elId);
        if (!el) return;
        if (!rows || !rows.length) {
            el.innerHTML = '<div style="font-size:12px; color:var(--dh-text-muted);">No data.</div>';
            return;
        }
        var max = 0;
        for (var i = 0; i < rows.length; i++) {
            if (rows[i].value > max) max = rows[i].value;
        }
        var html = "";
        for (var j = 0; j < rows.length; j++) {
            var r = rows[j];
            var pct = max > 0 ? Math.max(2, Math.round((r.value / max) * 100)) : 0;
            var fmt = valueFmt || function (v) { return String(v); };
            html += '<div class="fin-bar-row">' +
                '<span class="fin-bar-label" title="' + escapeHtml(r.label) + '">' + escapeHtml(r.label) + '</span>' +
                '<span class="fin-bar-track"><span class="fin-bar-fill" style="width:' + pct + '%;"></span></span>' +
                '<span class="fin-bar-val">' + escapeHtml(fmt(r.value)) + (r.sub ? ' <span style="opacity:.7;">(' + escapeHtml(r.sub) + ')</span>' : '') + '</span>' +
                '</div>';
        }
        el.innerHTML = html;
    }
    window._finBarList = _finBarList;

    window.loadFinancesLedger = function () {
        var tbody = document.getElementById("fin-ledger-tbody");
        if (!tbody) return;
        var tEl = document.getElementById("fin-filter-type");
        var dEl = document.getElementById("fin-filter-direction");
        var pEl = document.getElementById("fin-filter-platform");
        var mEl = document.getElementById("fin-filter-month");
        var sEl = document.getElementById("fin-filter-search");
        var qs = "/api/expenses?limit=200";
        if (tEl && tEl.value) qs += "&type=" + encodeURIComponent(tEl.value);
        if (dEl && dEl.value) qs += "&direction=" + encodeURIComponent(dEl.value);
        if (pEl && pEl.value) qs += "&platform=" + encodeURIComponent(pEl.value);
        if (mEl && mEl.value) qs += "&month=" + encodeURIComponent(mEl.value);
        if (sEl && sEl.value.trim()) qs += "&search=" + encodeURIComponent(sEl.value.trim());
        tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading finance records...</td></tr>';
        fetch(qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="9" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load finance records.") + "</td></tr>";
                    return;
                }
                var s = d.summary || {};
                var kpis = document.getElementById("fin-kpis");
                if (kpis) {
                    var netCol = s.net >= 0 ? "var(--dh-emerald-600)" : "#be123c";
                    kpis.innerHTML =
                        '<span class="fin-kpi">Income: <strong>' + escapeHtml(formatUsd(s.total_income || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Expense: <strong>' + escapeHtml(formatUsd(s.total_expense || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Net: <strong style="color:' + netCol + ';">' + escapeHtml(formatUsd(s.net || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">This month: <strong>' + escapeHtml(formatUsd(s.month_income || 0)) +
                            '</strong> in / <strong>' + escapeHtml(formatUsd(s.month_expense || 0)) + '</strong> out</span>' +
                        '<span class="fin-kpi">Records (filtered): <strong>' + d.total + '</strong></span>';
                }
                var chart = document.getElementById("fin-month-chart");
                if (chart) {
                    var bm = s.by_month || [];
                    var mmax = 0;
                    for (var i = 0; i < bm.length; i++) {
                        if (bm[i].income > mmax) mmax = bm[i].income;
                        if (bm[i].expense > mmax) mmax = bm[i].expense;
                    }
                    var ch = "";
                    for (var k = 0; k < bm.length; k++) {
                        var hi = mmax > 0 ? Math.round((bm[k].income / mmax) * 50) : 0;
                        var he = mmax > 0 ? Math.round((bm[k].expense / mmax) * 50) : 0;
                        var mlab = String(bm[k].month).slice(2).replace("-", "/");
                        ch += '<div class="fin-monthcol" title="' + escapeHtml(bm[k].month) +
                            ' : income ' + escapeHtml(formatUsd(bm[k].income)) + ' / expense ' + escapeHtml(formatUsd(bm[k].expense)) + '">' +
                            '<div class="fin-monthbars">' +
                            '<div class="fin-mb fin-mb-inc" style="height:' + Math.max(hi, bm[k].income > 0 ? 2 : 0) + 'px;"></div>' +
                            '<div class="fin-mb fin-mb-exp" style="height:' + Math.max(he, bm[k].expense > 0 ? 2 : 0) + 'px;"></div>' +
                            '</div>' +
                            '<div class="fin-monthlabel">' + mlab + '</div></div>';
                    }
                    chart.innerHTML = ch;
                }
                if (!d.items.length) {
                    tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No finance records for this filter (like Sudos: "No finance records found").</td></tr>';
                    return;
                }
                var html = "";
                d.items.forEach(function (it) {
                    var isInc = it.direction === "income";
                    html += '<tr>' +
                        '<td style="font-weight:600;">' + escapeHtml(it.item) +
                            (it.notes ? '<div style="font-size:10.5px; color:var(--dh-text-muted); font-weight:400;" title="' + escapeHtml(it.notes) + '">' + escapeHtml(it.notes.length > 60 ? it.notes.slice(0, 60) + "..." : it.notes) + '</div>' : '') + '</td>' +
                        '<td style="font-weight:700; color:' + (isInc ? "var(--dh-emerald-600)" : "#be123c") + ';">' +
                            (isInc ? "+" : "-") + escapeHtml(formatUsd(it.amount)) + '</td>' +
                        '<td>' + escapeHtml(it.type) + '</td>' +
                        '<td>' + (isInc ? '<span style="color:var(--dh-emerald-600); font-weight:700;">Income</span>' : '<span style="color:#be123c; font-weight:700;">Expense</span>') + '</td>' +
                        '<td>' + escapeHtml(it.platform || "-") + '</td>' +
                        '<td>' + escapeHtml(it.domain_name || "-") + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(it.expense_date || "").slice(0, 10)) + '</td>' +
                        '<td style="color:var(--dh-text-muted);">' + escapeHtml(String(it.created_at || "").replace("T", " ").slice(0, 10)) + '</td>' +
                        '<td><button type="button" class="dh-btn dh-btn-sm dh-btn-outline" style="color:#be123c; border-color:#fecdd3;" data-fin-id="' + escapeHtml(String(it.id)) +
                            '" data-fin-item="' + escapeHtml(it.item) + '" onclick="finDeleteExpense(this)">Delete</button></td>' +
                        '</tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="9" style="padding:14px 12px; color:#b91c1c;">Error: ' + escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.finAddExpense = function () {
        var itemEl = document.getElementById("fin-new-item");
        var amtEl = document.getElementById("fin-new-amount");
        var typeEl = document.getElementById("fin-new-type");
        var dirEl = document.getElementById("fin-new-direction");
        var platEl = document.getElementById("fin-new-platform");
        var domEl = document.getElementById("fin-new-domain");
        var dateEl = document.getElementById("fin-new-date");
        var notesEl = document.getElementById("fin-new-notes");
        var item = itemEl ? itemEl.value.trim() : "";
        var amount = Number(amtEl && amtEl.value);
        if (!item) {
            window.showDhToast("Enter the item (what this record is about).", true);
            return;
        }
        if (isNaN(amount) || amount <= 0) {
            window.showDhToast("A positive amount is required.", true);
            return;
        }
        _runAct("finAddExpense", function () {
            return fetch("/api/expenses", {
                method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                item: item,
                amount: amount,
                type: typeEl ? typeEl.value : "Other",
                direction: dirEl ? dirEl.value : "expense",
                platform: platEl ? platEl.value : "",
                domain_name: domEl ? domEl.value.trim() : "",
                expense_date: dateEl && dateEl.value ? dateEl.value : "",
                notes: notesEl ? notesEl.value.trim() : ""
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                if (itemEl) itemEl.value = "";
                if (amtEl) amtEl.value = "";
                if (domEl) domEl.value = "";
                if (notesEl) notesEl.value = "";
                window.showDhToast("Finance record added (" + formatUsd(amount) + ").");
                window.loadFinancesLedger();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
        }, { label: "Add Finance Record" });
    };

    window.finDeleteExpense = function (btn) {
        var id = Number(btn.getAttribute("data-fin-id"));
        var item = btn.getAttribute("data-fin-item") || "";
        if (!id) return;
        if (!window.confirm("Delete the finance record \"" + item + "\"?")) return;
        _runAct("finDeleteExpense:" + id, function () {
            return fetch("/api/expenses/" + id, {
                method: "DELETE",
                headers: { Accept: "application/json" }
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                    window.showDhToast("Finance record deleted.");
                    window.loadFinancesLedger();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Delete Finance Record" });
    };

    window.loadFinancesInsights = function () {
        var tbody = document.getElementById("fin-traffic-tbody");
        if (tbody) {
            tbody.innerHTML = '<tr><td colspan="7" style="text-align:center; padding:24px; color:var(--dh-text-muted);">Loading insights...</td></tr>';
        }
        fetch("/api/analytics", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    if (tbody) tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load analytics.") + "</td></tr>";
                    return;
                }
                var k = d.kpis || {};
                var kpis = document.getElementById("fin-insight-kpis");
                if (kpis) {
                    kpis.innerHTML =
                        '<span class="fin-kpi">Domains: <strong>' + (k.active_domains || 0) +
                            '</strong> active / ' + (k.total_domains || 0) + ' total (' + (k.sold_domains || 0) + ' sold)</span>' +
                        '<span class="fin-kpi">Portfolio value: <strong>' + escapeHtml(formatUsd(k.buy_now_total || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Total invested: <strong>' + escapeHtml(formatUsd(k.total_invested || 0)) + '</strong> (purchases ' +
                            escapeHtml(formatUsd(k.purchase_cost_total || 0)) + ' + renewals ' + escapeHtml(formatUsd(k.renewal_history_total || 0)) + ')</span>' +
                        '<span class="fin-kpi">Annual renewal runrate: <strong>' + escapeHtml(formatUsd(k.annual_renewal_runrate || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Drop savings: <strong>' + escapeHtml(formatUsd(k.annual_drop_savings || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Sales revenue: <strong>' + escapeHtml(formatUsd(k.sales_revenue_total || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Sales net profit: <strong>' + escapeHtml(formatUsd(k.sales_profit_total || 0)) + '</strong></span>' +
                        '<span class="fin-kpi">Avg sale: <strong>' + escapeHtml(formatUsd(k.avg_sale_price || 0)) +
                            '</strong> (ROI ' + (k.avg_roi_pct || 0) + '%, sell-through ' + (k.sell_through_rate_pct || 0) + '%)</span>' +
                        '<span class="fin-kpi">Health: <strong>' + (k.health_score_pct || 0) + '%</strong></span>';
                }
                _finBarList("fin-tld-bars", (d.tld_distribution || []).slice(0, 8).map(function (r) {
                    return { label: r.tld, value: r.count, sub: formatUsd(r.total_value || 0) };
                }), function (v) { return String(v); });
                _finBarList("fin-category-bars", (d.category_distribution || []).slice(0, 8).map(function (r) {
                    return { label: r.category, value: r.count, sub: formatUsd(r.total_value || 0) };
                }), function (v) { return String(v); });
                _finBarList("fin-registrar-bars", (d.registrar_distribution || []).slice(0, 8).map(function (r) {
                    return { label: r.registrar, value: r.count, sub: formatUsd(r.annual_cost || 0) + "/yr" };
                }), function (v) { return String(v); });
                _finBarList("fin-mp-bars", (d.marketplace_coverage || []).map(function (r) {
                    return { label: r.label, value: r.total, sub: r.active + " act / " + r.pending + " pend" };
                }), function (v) { return String(v); });
                // Sales timeline
                var tl = document.getElementById("fin-sales-timeline");
                if (tl) {
                    var tlrows = d.sales_timeline || [];
                    if (!tlrows.length) {
                        tl.innerHTML = '<div style="font-size:12px; color:var(--dh-text-muted);">No recorded sales.</div>';
                    } else {
                        var tlmax = 0;
                        for (var t = 0; t < tlrows.length; t++) {
                            if (tlrows[t].revenue > tlmax) tlmax = tlrows[t].revenue;
                        }
                        var tlh = "";
                        for (var u = 0; u < tlrows.length; u++) {
                            var tr = tlrows[u];
                            var tpct = tlmax > 0 ? Math.max(3, Math.round((tr.revenue / tlmax) * 100)) : 0;
                            tlh += '<div class="fin-bar-row">' +
                                '<span class="fin-bar-label">' + escapeHtml(tr.month) + '</span>' +
                                '<span class="fin-bar-track"><span class="fin-bar-fill" style="width:' + tpct + '%;"></span></span>' +
                                '<span class="fin-bar-val">' + escapeHtml(formatUsd(tr.revenue || 0)) +
                                ' <span style="opacity:.7;">(' + (tr.sales_count || 0) + ' sales, net ' + escapeHtml(formatUsd(tr.profit || 0)) + ')</span></span>' +
                                '</div>';
                        }
                        tl.innerHTML = tlh;
                    }
                }
                // Expiry forecast
                _finBarList("fin-expiry-bars", (d.expiry_forecast || []).filter(function (r) {
                    return r.total_count > 0 || r.estimated_cost_usd > 0;
                }).slice(0, 12).map(function (r) {
                    return { label: r.month, value: r.estimated_cost_usd, sub: r.total_count + " exp (" + r.renew_count + " renew)" };
                }), function (v) { return formatUsd(v); });
                // Top traffic
                if (tbody) {
                    var tf = d.top_traffic_domains || [];
                    if (!tf.length) {
                        tbody.innerHTML = '<tr><td colspan="7" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No active domains.</td></tr>';
                    } else {
                        var th = "";
                        tf.slice(0, 10).forEach(function (t) {
                            var dcol = t.jev_decision === "RENEW" ? "var(--dh-emerald-600)" :
                                (t.jev_decision === "DROP" ? "#be123c" : "var(--dh-text-muted)");
                            th += '<tr>' +
                                '<td style="font-weight:600;">' + escapeHtml(t.domain_name) + '</td>' +
                                '<td>' + escapeHtml(formatUsd(t.buy_now_price || 0)) + '</td>' +
                                '<td>' + (t.views_30d || 0) + '</td>' +
                                '<td>' + (t.leads_30d || 0) + '</td>' +
                                '<td>' + (t.max_offer > 0 ? escapeHtml(formatUsd(t.max_offer)) : "-") + '</td>' +
                                '<td>' + (t.marketplaces_count || 0) + '</td>' +
                                '<td style="color:' + dcol + '; font-weight:700;">' + escapeHtml(t.jev_decision || "-") + '</td>' +
                                '</tr>';
                        });
                        tbody.innerHTML = th;
                    }
                }
                var sb = document.getElementById("sb-fin-badge");
                if (sb) sb.textContent = "OK";
            })
            .catch(function (e) {
                if (tbody) tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:#b91c1c;">Error: ' +
                    escapeHtml(String(e)) + "</td></tr>";
            });
    };

})();
