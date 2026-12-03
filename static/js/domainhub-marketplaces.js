/* MpHub (6 marketplaces) + price drift + marketplace cell badge - extracted from domainhub-core.js
   Loading: after domainhub-core.js (shared helpers via window.*). */
(function () {
    'use strict';

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    var DH_MP_CELL_MAP = {
        mp_afternic: { priceKey: "afternic_price", presenceKey: "afternic" },
        mp_sedo: { priceKey: "sedo_price", presenceKey: "sedo" },
        mp_atom: { priceKey: "atom_price", presenceKey: "atom" },
        mp_spaceship: { priceKey: "sellerhub_price", presenceKey: "sellerhub" },
        mp_dynadot: { priceKey: "dynadot_price", presenceKey: "dynadot" },
        mp_unstoppable: { priceKey: "unstoppable_price", presenceKey: "unstoppable" }
    };

    window.getMarketplaceCellBadgeHtml = function (d, mpKey) {
        var cfg = DH_MP_CELL_MAP[mpKey];
        if (!cfg) return '<span style="color:var(--dh-text-muted);">-</span>';
        var price = Number(d[cfg.priceKey] || 0);
        var presence = !!(d.mp_sync_presence && d.mp_sync_presence[cfg.presenceKey]);
        var bin = Number(d.buy_now_price || 0);

        if (!presence && price <= 0) {
            return '<span style="color:var(--dh-text-muted);">-</span>';
        }
        if (price <= 0) {
            return '<span class="dh-badge dh-badge-amber" title="Present in the ' + escapeHtml(cfg.presenceKey) + ' mirror but no active price in portfolio.db">No Price</span>';
        }
        if (bin > 0 && Math.abs(price - bin) >= 0.5) {
            return '<span class="dh-badge dh-badge-amber" title="Listed at ' + escapeHtml(formatUsd(price)) + ' while the BIN target is ' + escapeHtml(formatUsd(bin)) + ' (price drift)">' + escapeHtml(formatUsd(price)) + " (Drift)</span>";
        }
        return '<span class="dh-badge dh-badge-listed" title="Listed at ' + escapeHtml(formatUsd(price)) + '">' + escapeHtml(formatUsd(price)) + "</span>";
    };

    var _mpHubCurrentKey = "afternic";
    var _MP_HUB_KEYS = ["afternic", "sellerhub", "atom", "sedo", "dynadot", "unstoppable"];
    window._mpHubCurrentKey = function () {
        var active = document.querySelector("#mp-hub-tabs [data-mp-hub].active");
        return active ? active.getAttribute("data-mp-hub") : _mpHubCurrentKey;
    };

    window.switchMpHub = function (mpKey, btnEl) {
        if (_MP_HUB_KEYS.indexOf(mpKey) === -1) mpKey = "afternic";
        _mpHubCurrentKey = mpKey;
        var tabs = document.querySelectorAll("#mp-hub-tabs [data-mp-hub]");
        for (var i = 0; i < tabs.length; i++) {
            tabs[i].classList.toggle("active", tabs[i].getAttribute("data-mp-hub") === mpKey);
        }
        if (btnEl) btnEl.classList.add("active");
        window.loadMpHub(mpKey);
    };

    window.loadMpHub = function (mpKey) {
        if (mpKey && _MP_HUB_KEYS.indexOf(mpKey) !== -1) {
            _mpHubCurrentKey = mpKey;
            var tabs = document.querySelectorAll("#mp-hub-tabs [data-mp-hub]");
            for (var i = 0; i < tabs.length; i++) {
                tabs[i].classList.toggle("active", tabs[i].getAttribute("data-mp-hub") === mpKey);
            }
        }
        var mp = _mpHubCurrentKey;
        var tbody = document.getElementById("mp-hub-tbody");
        if (!tbody) return;
        tbody.innerHTML = '<tr><td colspan="6" style="padding:14px 12px; color:var(--dh-text-muted);">Loading ' +
            escapeHtml(mp) + ' hub...</td></tr>';
        fetch("/api/hub/" + encodeURIComponent(mp), { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="6" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load the " + mp + " hub.") + "</td></tr>";
                    return;
                }
                var k = d.kpis || {};
                var kpis = document.getElementById("mp-hub-kpis");
                if (kpis) {
                    kpis.innerHTML =
                        '<span class="dh-hub-kpi">Active: ' + escapeHtml(String(d.total_active != null ? d.total_active : (k.total_active || 0))) + "</span>" +
                        '<span class="dh-hub-kpi">Listed on ' + escapeHtml(mp) + ": " + escapeHtml(String(k.listed != null ? k.listed : d.listed)) + "</span>" +
                        '<span class="dh-hub-kpi">Not listed: ' + escapeHtml(String(k.non_listed != null ? k.non_listed : d.non_listed)) + "</span>" +
                        '<span class="dh-hub-kpi">Hub value: ' + escapeHtml(formatUsd(k.buy_now_total || 0)) + "</span>";
                }
                var items = d.domains || [];
                if (items.length > 200) items = items.slice(0, 200);
                if (!items.length) {
                    tbody.innerHTML = '<tr><td colspan="6" style="padding:14px 12px; color:var(--dh-text-muted);">No active domain in portfolio.db.</td></tr>';
                    return;
                }
                var html = "";
                items.forEach(function (it) {
                    var listed = !!it.listed;
                    var mpPrice = (it.mp_price === null || it.mp_price === undefined) ? null : Number(it.mp_price);
                    var crm = Number(it.crm_price || 0);
                    var diff = it.price_diff;
                    var diffCell = diff === null || diff === undefined
                        ? '<span style="color:var(--dh-text-muted);">-</span>'
                        : Number(diff) === 0
                            ? '<span class="dh-badge dh-badge-listed">0</span>'
                            : '<span class="dh-badge dh-badge-cf">' + escapeHtml((Number(diff) > 0 ? "+" : "") + diff) + "</span>";
                    var actions = "";
                    var base = ' data-mp="' + mp + '" data-domain-id="' + escapeHtml(String(it.domain_id)) +
                        '" data-domain="' + escapeHtml(it.domain_name) + '"' +
                        ' data-domain-price="' + escapeHtml(String(it.crm_price || 0)) + '"' +
                        ' data-domain-min="' + escapeHtml(String(it.crm_min_offer || 0)) + '"' +
                        ' onclick="mpHubAction(this)" type="button" class="dh-btn dh-btn-sm dh-btn-outline" style="margin-right:6px;"';
                    var label;
                    if (mp === "sedo") {
                        if (listed) {
                            actions += '<button' + base + ' data-mp-action="sedoPush">Push Price</button>';
                            actions += '<button' + base + ' data-mp-action="sedoDel" style="color:#be123c; border-color:#fecdd3;">Remove</button>';
                        } else {
                            actions += '<button' + base + ' data-mp-action="omni">List (Omni)</button>';
                        }
                    } else if (mp === "dynadot") {
                        if (listed) {
                            actions += '<button' + base + ' data-mp-action="dyPrice">Set Price</button>';
                            actions += '<button' + base + ' data-mp-action="dyVerify">Verify TXT</button>';
                            actions += '<button' + base + ' data-mp-action="dyDel" style="color:#be123c; border-color:#fecdd3;">Remove</button>';
                        } else {
                            actions += '<button' + base + ' data-mp-action="dyImport">Add to Dynadot</button>';
                            actions += '<button' + base + ' data-mp-action="dyVerify">Verify TXT</button>';
                        }
                    } else if (mp === "unstoppable") {
                        if (listed) {
                            actions += '<button' + base + ' data-mp-action="udPrice">Set Price</button>';
                            actions += '<button' + base + ' data-mp-action="udCancel" style="color:#be123c; border-color:#fecdd3;">Cancel Listing</button>';
                            actions += '<button' + base + ' data-mp-action="udOpen">Open in UD</button>';
                        } else {
                            actions += '<button' + base + ' data-mp-action="omni">List (Omni)</button>';
                            actions += '<button' + base + ' data-mp-action="udOpen">Open in UD</button>';
                        }
                    } else if (mp === "sellerhub") {
                        actions += '<button' + base + ' data-mp-action="checkout">Checkout Link</button>';
                        label = listed ? "Re-price (Omni)" : "List (Omni)";
                        actions += '<button' + base + ' data-mp-action="omni">' + label + "</button>";
                    } else {
                        label = listed ? "Re-price (Omni)" : "List (Omni)";
                        actions += '<button' + base + ' data-mp-action="omni">' + label + "</button>";
                    }
                    html += '<tr style="border-top:1px solid var(--dh-border);">' +
                        '<td style="padding:8px 12px; font-weight:600;">' + escapeHtml(it.domain_name) +
                        '<div style="font-size:11px; color:var(--dh-text-muted); font-weight:400;">' +
                        escapeHtml(it.registrar || "-") + (it.is_cloudflare ? ' <span style="color:#0e7490;">(Cloudflare-locked)</span>' : "") +
                        "</div></td>" +
                        "<td style=\"padding:8px 12px;\">" + escapeHtml(formatUsd(crm)) + "</td>" +
                        "<td style=\"padding:8px 12px;\">" +
                        (mpPrice !== null && mpPrice > 0 ? escapeHtml(formatUsd(mpPrice)) : '<span style="color:var(--dh-text-muted);">Not Listed</span>') +
                        "</td>" +
                        "<td style=\"padding:8px 12px;\">" + diffCell + "</td>" +
                        "<td style=\"padding:8px 12px;\">" +
                        (listed ? '<span class="dh-badge dh-badge-listed">Listed</span>' : '<span class="dh-badge dh-badge-amber">Not Listed</span>') +
                        "</td>" +
                        '<td style="padding:8px 12px; white-space:nowrap;">' + actions + "</td>" +
                        "</tr>";
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="6" style="padding:14px 12px; color:#b91c1c;">Error: ' +
                    escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.mpHubAction = function (btn) {
        var mp = btn.getAttribute("data-mp") || "";
        var action = btn.getAttribute("data-mp-action") || "";
        var id = Number(btn.getAttribute("data-domain-id"));
        var dom = btn.getAttribute("data-domain") || "";
        var price = Number(btn.getAttribute("data-domain-price") || 0);
        var minOffer = Number(btn.getAttribute("data-domain-min") || 0);
        if (!id) {
            window.showDhToast("Invalid domain reference.", true);
            return;
        }
        var done = function (okMsg) {
            window.showDhToast(okMsg);
            if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
            window.loadMpHub(mp);
        };
        var fail = function (msg) {
            window.showDhToast(msg, true);
        };
        var post = function (url, payload, okMsg) {
            return _runAct("mpHub:" + action + ":" + id, function () {
                return fetch(url, {
                    method: "POST",
                    headers: { "Content-Type": "application/json", Accept: "application/json" },
                    body: JSON.stringify(payload)
                })
                    .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                    .then(function (res) {
                        if (!res.ok || !res.d || res.d.success === false) {
                            fail((res.d && (res.d.error || res.d.message)) || window._dhPlainHttp(res.code));
                        } else if (action === "checkout" && res.d.url) {
                            window.showDhToast("Checkout link ready for " + dom + " - opening...");
                            window.open(res.d.url, "_blank", "noopener");
                            window.loadMpHub(mp);
                        } else if (action === "sedoLink" && res.d.link) {
                            window.showDhToast("Sedo partner link for " + dom + " - opening...");
                            window.open(res.d.link, "_blank", "noopener");
                            window.loadMpHub(mp);
                        } else {
                            done((res.d && res.d.message) || okMsg || (dom + " : action applied."));
                        }
                    })
                    .catch(function (e) { fail("Network error: " + e); });
            }, { btn: btn, label: "Marketplace Hub (" + action + ")", domain: dom });
        };
        if (action === "omni") {
            var mpAlias = mp === "sellerhub" ? "spaceship" : mp;
            if (typeof window.alignSingleDomain5Marketplaces === "function") {
                window.alignSingleDomain5Marketplaces(dom, [mpAlias]);
            }
            return; // omni-list handles its own toast + reload
        }
        if (action === "sedoPush") {
            if (!window.confirm("Push the CRM price (" + formatUsd(price) + ") to Sedo for " + dom + "?")) return;
            post("/api/hub/sedo/push", { domain_id: id, price: price, min_price: minOffer || null }, "Sedo price pushed.");
        } else if (action === "sedoDel") {
            if (!window.confirm("Remove " + dom + " from Sedo?")) return;
            post("/api/hub/sedo/delete", { domain_id: id }, "Removed from Sedo.");
        } else if (action === "checkout") {
            post("/api/hub/sellerhub/checkout", { domain_id: id }, "SellerHub checkout link generated.");
        } else if (action === "dyPrice") {
            if (!window.confirm("Set the Dynadot price to " + formatUsd(price) + (minOffer ? " (min offer " + formatUsd(minOffer) + ")" : "") + " for " + dom + "?")) return;
            post("/api/hub/dynadot/price", { domain_id: id, buy_now_price: price, min_offer_price: minOffer || null }, "Dynadot price updated.");
        } else if (action === "dyVerify") {
            post("/api/hub/dynadot/verify", { domain_id: id }, "Dynadot TXT verification started.");
        } else if (action === "dyDel") {
            if (!window.confirm("Remove " + dom + " from Dynadot (other-registrar)?")) return;
            post("/api/hub/dynadot/delete", { domain_id: id }, "Removed from Dynadot.");
        } else if (action === "dyImport") {
            if (!window.confirm("Add " + dom + " to Dynadot (other-registrar)? Verify the TXT afterwards.")) return;
            post("/api/hub/dynadot/import", { domain_id: id }, "Added to Dynadot (verify TXT afterwards).");
        } else if (action === "udPrice") {
            if (!window.confirm("Set the Unstoppable price to " + formatUsd(price) + (minOffer ? " (min offer " + formatUsd(minOffer) + ")" : "") + " for " + dom + "?")) return;
            post("/api/hub/unstoppable/price", { domain_id: id, buy_now_price: price, min_offer_price: minOffer || null }, "Unstoppable price updated.");
        } else if (action === "udCancel") {
            if (!window.confirm("Cancel the Unstoppable listing for " + dom + "?")) return;
            post("/api/hub/unstoppable/cancel", { domain_id: id }, "Unstoppable listing cancelled.");
        } else if (action === "udOpen") {
            window.open("https://unstoppabledomains.com/manage?domain=" + encodeURIComponent(dom), "_blank", "noopener");
            return;
        } else {
            window.showDhToast("Unknown hub action.", true);
        }
    };

    window._dhHasPriceDriftOrMissing = function (d) {
        var ask = Math.round(Number(d.buy_now_price || d.target_price || 0));
        var prices = [d.afternic_price, d.sellerhub_price, d.atom_price, d.sedo_price, d.dynadot_price, d.unstoppable_price];
        for (var i = 0; i < prices.length; i++) {
            var p = prices[i];
            if (p === null || p === undefined || Number(p) <= 0) return true;
            if (ask > 0 && Math.round(Number(p)) !== ask) return true;
        }
        return false;
    };

    window.fixAllPriceDrift = function () {
        var list = (window.DH_STATE.domains || []).filter(function (d) {
            return (d.status || "Actif") === "Actif";
        });
        var modeEl = document.getElementById("mp-drift-filter");
        var mode = modeEl ? modeEl.value : "all";
        if (mode === "nslocked") {
            window.showDhToast("Fix Price Drift applies to the 'All Active Domains' or 'Price Drift or Unlisted' filters.", true);
            return;
        }
        var drifted = list.filter(function (d) {
            return mode === "drift" ? window._dhHasPriceDriftOrMissing(d) : true;
        });
        // Target: domains at least partially listed or with a real price gap
        // (avoids listing hundreds of never-for-sale domains in one go).
        var targets = drifted.filter(function (d) {
            var pres = d.mp_sync_presence || {};
            var any = pres.afternic || pres.sellerhub || pres.atom || pres.sedo || pres.dynadot || pres.unstoppable;
            var ask = Math.round(Number(d.buy_now_price || d.target_price || 0));
            var mismatch = [d.afternic_price, d.sellerhub_price, d.atom_price, d.sedo_price, d.dynadot_price, d.unstoppable_price]
                .some(function (p) {
                    return p !== null && p !== undefined && Number(p) > 0 && ask > 0 && Math.round(Number(p)) !== ask;
                });
            return any || mismatch;
        });
        if (!targets.length) {
            window.showDhToast("No drifted domain to fix in the current view.", true);
            return;
        }
        if (!window.confirm("Fix Price Drift (Align All to CRM) on " + targets.length + " domain(s)?\n" +
            "Omni-List re-pushes the CRM prices + TXT verifications on the marketplaces where they are listed " +
            "(Cloudflare-locked domains keep their Nameservers).")) {
            return;
        }
        var ids = [];
        targets.forEach(function (d) {
            var id = Number(d.id);
            if (id) ids.push(id);
        });
        _runAct("fixPriceDrift", function () {
            return new Promise(function (resolve) {
                fetch("/api/marketplace/fix_price_drift", {
                    method: "POST",
                    headers: { "Content-Type": "application/json", Accept: "application/json" },
                    body: JSON.stringify({ domain_ids: ids })
                })
                    .then(function (r) {
                        return r.json().catch(function () { return {}; }).then(function (d2) {
                            if (d2 && typeof d2 === "object") d2._httpStatus = r.status;
                            return d2;
                        });
                    })
                    .then(function (d2) {
                        var doneCb = function (res) { finish(res); resolve(res); };
                        var errCb = function (err) { window.showDhToast(err, true); resolve({ error: err }); };
                        if (window.handleJobRejected(d2, function (existingId) {
                            window.pollJob(existingId, doneCb, errCb, { label: "Price Drift Fix", timeoutMs: 1800000 });
                        })) {
                            if (!(d2 && d2.existing_job_id)) resolve(d2);
                            return;
                        }
                        if (d2 && d2.async && d2.job_id) {
                            window.pollJob(d2.job_id, doneCb, errCb, { label: "Price Drift Fix", timeoutMs: 1800000 });
                            return;
                        }
                        doneCb(d2);
                    })
                    .catch(function (e) {
                        window.showDhToast("Network error: " + e, true);
                        resolve({ error: String(e) });
                    });
            });
        }, { label: "Price Drift Fix" });
        function finish(d2) {
            if (!d2 || !d2.success) {
                window.showDhToast((d2 && d2.error) || "Fix Price Drift failed.", true);
                return;
            }
            var bad = (d2.results || []).filter(function (x) { return !x.success; });
            if (bad.length) {
                var names = bad.slice(0, 3).map(function (b) { return b.domain; }).join(", ");
                window.showDhToast(d2.aligned + "/" + d2.processed + " aligned - issues on " + bad.length + " (" + names + "...)", true);
            } else {
                window.showDhToast(d2.aligned + "/" + d2.processed + " domain(s) aligned to CRM prices.");
            }
            window.loadPortfolioFromDb();
            if (typeof window.renderMarketplaceMirrorTable === "function") window.renderMarketplaceMirrorTable();
            if (typeof window.loadMpHub === "function") window.loadMpHub();
        }
    };

    /* ==================== Global search (#dh-global-search) -> 6-Marketplace Price Mirror ====================
       The Mirror table is rendered by renderMarketplaceMirrorTable (domainhub-modals.js,
       out of scope): its rendering is NEVER duplicated here - we DECORATE it to
       re-apply the global post-filter after every local render (change of the
       #mp-drift-filter, marketplace sync, drift fix, view entry...).
       The global query matches on: domain_name, display_name, registrar, tld,
       current_nameservers, marketplaces (presence) and statuses (drift / not
       listed / no price / synced). The local filter (#mp-drift-filter) stays
       the master of the rendered row set; the search never overrides it. */

    function _mpMirrorGlobalQuery() {
        var el = document.getElementById("dh-global-search");
        var v = el ? el.value : ((window.DH_STATE && window.DH_STATE.searchQuery) || "");
        return String(v == null ? "" : v).trim().toLowerCase();
    }

    function _mpMirrorDomainHaystack(d) {
        var pres = d.mp_sync_presence || {};
        var parts = [
            d.domain_name, d.display_name, d.registrar, d.tld,
            d.current_nameservers,
            Object.keys(pres).join(" ")
        ];
        // Marketplace cell statuses (same semantics as the Mirror rendering)
        var ask = Math.round(Number(d.buy_now_price || d.target_price || 0));
        var priceKeys = ["afternic_price", "sellerhub_price", "atom_price", "sedo_price", "dynadot_price", "unstoppable_price"];
        var presKeys = ["afternic", "sellerhub", "atom", "sedo", "dynadot", "unstoppable"];
        for (var i = 0; i < priceKeys.length; i++) {
            var p = d[priceKeys[i]];
            var present = !!pres[presKeys[i]];
            if (p === null || p === undefined || Number(p) <= 0) {
                parts.push(present ? "no price" : "not listed");
            } else if (ask > 0 && Math.round(Number(p)) !== ask) {
                parts.push("drift");
            } else {
                parts.push("synced");
            }
        }
        return parts.map(function (x) { return String(x == null ? "" : x).toLowerCase(); }).join(" ");
    }

    function _mpMirrorApplyRowFilter() {
        var tbody = document.getElementById("dh-mp-mirror-tbody");
        if (!tbody) return;
        var q = _mpMirrorGlobalQuery();
        var rows = tbody.querySelectorAll("tr");
        var dataRows = 0;
        var visible = 0;
        for (var i = 0; i < rows.length; i++) {
            var row = rows[i];
            if (row.id === "dh-mp-mirror-nomatch") continue; // handled below (idempotent)
            var btn = row.querySelector("button[data-domain]");
            if (!btn) continue; // state row (loading / local empty): leave untouched
            dataRows++;
            var domName = String(btn.getAttribute("data-domain") || "").toLowerCase();
            var d = null;
            var domains = (window.DH_STATE && window.DH_STATE.domains) || [];
            for (var j = 0; j < domains.length; j++) {
                if (String(domains[j].domain_name || "").toLowerCase() === domName) { d = domains[j]; break; }
            }
            var match = !q || domName.indexOf(q) !== -1 || (d && _mpMirrorDomainHaystack(d).indexOf(q) !== -1);
            row.style.display = match ? "" : "none";
            if (match) visible++;
        }
        // Clean empty state (English) when the global query hides existing rows
        var shouldShow = !!q && dataRows > 0 && visible === 0;
        var existing = tbody.querySelector ? tbody.querySelector("#dh-mp-mirror-nomatch") : null;
        if (shouldShow && !existing) {
            var nr = document.createElement("tr");
            nr.id = "dh-mp-mirror-nomatch";
            var td = document.createElement("td");
            td.setAttribute("colspan", "9");
            td.setAttribute("style", "text-align:center; padding:24px; color:var(--dh-text-muted);");
            td.textContent = "No domain matching \u201C" + q + "\u201D in the current Mirror filter.";
            nr.appendChild(td);
            tbody.appendChild(nr);
        } else if (existing) {
            existing.style.display = shouldShow ? "" : "none";
        }
    }

    window.applyMarketplaceMirrorFilters = function () {
        // 1) Mirror render per the local filter (#mp-drift-filter) - the original
        //    function (modals.js), never rewritten here.
        if (typeof window.renderMarketplaceMirrorTable === "function") {
            window.renderMarketplaceMirrorTable();
        }
        // 2) post-filter by the global query #dh-global-search
        _mpMirrorApplyRowFilter();
    };

    function _mpMirrorBindWrapper() {
        var orig = window.renderMarketplaceMirrorTable;
        if (!orig || orig.__mpSearchWrapped) return;
        var wrapped = function () {
            var r = orig.apply(this, arguments);
            _mpMirrorApplyRowFilter();
            return r;
        };
        wrapped.__mpSearchWrapped = true;
        window.renderMarketplaceMirrorTable = wrapped;
    }
    // base.html loads marketplaces.js BEFORE modals.js: the bind must wait for
    // DOMContentLoaded (all deferred scripts executed) to see the original function.
    if (document.readyState === "complete") {
        _mpMirrorBindWrapper();
    } else {
        document.addEventListener("DOMContentLoaded", _mpMirrorBindWrapper);
    }

})();
