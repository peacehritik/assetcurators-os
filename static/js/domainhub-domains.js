/* Portfolio by domain: ns-lock, columns/visibility, pagination, bulk actions, archive
   Loaded after domainhub-core.js (shared helpers via window.*). */
(function () {
    'use strict';

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    window.hasCloudflareNameservers = function (d) {
        if (!d) return false;
        // BATCH-2: the backend single source of truth (is_cloudflare, computed
        // by _resolve_domain_dns_policy) comes FIRST; the raw columns are only
        // a fallback for rows served before that field existed.
        if (d.is_cloudflare === true) return true;
        var ns = String(d.current_nameservers || "").toLowerCase();
        var prov = String(d.dns_provider || "").toLowerCase();
        return prov === "cloudflare" || ns.indexOf(".ns.cloudflare.com") !== -1 || ns === "ns.cloudflare.com";
    };

    window.isDomainNsLocked = function (d) {
        if (!d) return false;
        // Faithful DB state: backend effective_ns_locked reflects the real
        // ns_locked column (CF defaults to 1 on first discovery, unlockable by operator).
        if (d.effective_ns_locked !== undefined && d.effective_ns_locked !== null) {
            return d.effective_ns_locked === true || Number(d.effective_ns_locked) === 1;
        }
        if (d.ns_locked !== undefined && d.ns_locked !== null && d.ns_locked !== "") {
            return Number(d.ns_locked) === 1 || d.ns_locked === true || String(d.ns_locked).toLowerCase() === "true";
        }
        return false;
    };

    window.canPushRecordsOnActiveNs = function (d) {
        if (!d) return true;
        // BATCH-2: the backend's effective_records_unlocked (single source
        // of truth) is preferred over the raw records_unlocked column.
        if (d.effective_records_unlocked !== undefined && d.effective_records_unlocked !== null) {
            return d.effective_records_unlocked === true || Number(d.effective_records_unlocked) === 1;
        }
        if (d.records_unlocked !== undefined && d.records_unlocked !== null) {
            return Number(d.records_unlocked) === 1 || d.records_unlocked === true;
        }
        return !window.isDomainNsLocked(d);
    };

    window.isCatchallActive = function (d) {
        if (!d) return false;
        var st = String(d.catchall_status || "").trim();
        if (st === "Disabled" || st === "") return false;
        var hasRule = st === "Active" || st === "Pending DNS" || st === "Manual DNS" || !!d.pm_synced;
        if (!hasRule) return false;
        var pm = d.pm_dns || null;
        if (pm && pm.last_synced_at && pm.in_purelymail !== undefined) {
            return !!(pm.in_purelymail && pm.fully_healthy);
        }
        return true;
    };

    window.resolveActiveDnsTarget = function (d) {
        if (!d) return { provider: "Unknown", mode: "registrar" };
        var ns = String(d.current_nameservers || "").toLowerCase();
        if (window.hasCloudflareNameservers(d)) {
            // BATCH-2: prefer the backend route label; the raw NS column is
            // the summary only when present (NULL on desynced rows).
            var cfProvider = d.effective_dns_route || "Cloudflare API";
            var cfSummary = (d.current_nameservers && String(d.current_nameservers).trim())
                ? d.current_nameservers : "Cloudflare NS";
            return { provider: cfProvider, mode: "cloudflare", nsSummary: cfSummary };
        }
        // BATCH-2: the backend route label (effective_dns_route) wins before
        // the local NS heuristics (single source of truth).
        if (d.effective_dns_route) {
            var regSummary = (d.current_nameservers && String(d.current_nameservers).trim())
                ? String(d.current_nameservers).split(",")[0]
                : (d.registrar || "Registrar") + " NS";
            return { provider: d.effective_dns_route, mode: "registrar", nsSummary: regSummary };
        }
        if (ns.indexOf("spaceship.net") !== -1) {
            return { provider: "Spaceship DNS", mode: "registrar", nsSummary: "Spaceship NS" };
        }
        if (ns.indexOf("unstoppabledomains.com") !== -1) {
            return { provider: "Unstoppable DNS", mode: "registrar", nsSummary: "Unstoppable NS" };
        }
        if (ns.indexOf("registrar-servers.com") !== -1) {
            return { provider: "Namecheap DNS", mode: "registrar", nsSummary: "Namecheap NS" };
        }
        if (ns.indexOf("dynadot.com") !== -1) {
            return { provider: "Dynadot DNS", mode: "registrar", nsSummary: "Dynadot NS" };
        }
        if (ns.indexOf("porkbun.com") !== -1) {
            return { provider: "Porkbun DNS", mode: "registrar", nsSummary: "Porkbun NS" };
        }
        if (ns.indexOf("domaincontrol.com") !== -1) {
            return { provider: "GoDaddy DNS", mode: "registrar", nsSummary: "GoDaddy NS" };
        }
        // Premium Atom imposes its own NS (ns1/ns2.atom.com): the active DNS is NOT the registrar's.
        if (ns.indexOf("atom.com") !== -1) {
            return { provider: "Atom NS", mode: "atom", nsSummary: "NS Atom (premium)" };
        }
        var reg = d.registrar || "Registrar";
        return { provider: reg + " DNS", mode: "registrar", nsSummary: ns ? ns.split(",")[0] : (reg + " NS") };
    };

    window.toggleDomainNsLock = function (domainName) {
        var d = window.DH_STATE.domains.find(function (item) {
            return String(item.domain_name || "").toLowerCase() === String(domainName || "").toLowerCase();
        });
        if (!d) return;

        var isCf = window.hasCloudflareNameservers(d);
        var currentlyLocked = window.isDomainNsLocked(d);
        var confirmFn = (typeof window !== "undefined" && typeof window.confirm === "function")
            ? window.confirm
            : (typeof confirm === "function" ? confirm : null);
        if (isCf && currentlyLocked && confirmFn) {
            var okUnlock = confirmFn(
                "Warning: " + d.domain_name + " uses Cloudflare nameservers (active website). " +
                "Unlocking nameservers allows changing or restoring NS away from Cloudflare. " +
                "Direct DNS-Safe Sales Landers remain blocked (403). Continue?"
            );
            if (!okUnlock) return;
        }
        // Operator can freely lock (1) or unlock (0) NS on Cloudflare domains too;
        // records_unlocked stays independent on CF.
        var nextLocked = currentlyLocked ? 0 : 1;
        var nextRecordsUnlocked = isCf
            ? (Number(d.records_unlocked) === 1 ? 1 : 0)
            : (nextLocked === 0 ? 1 : 0);

        var prevLocked = d.ns_locked;
        var prevEffLocked = d.effective_ns_locked;
        var prevRecordsUnlocked = d.records_unlocked;
        d.ns_locked = nextLocked;
        d.effective_ns_locked = Boolean(nextLocked);
        d.records_unlocked = nextRecordsUnlocked;
        window.applyPortfolioFilters();

        _runAct("nsLock:" + d.domain_name, function () {
            return fetch("/api/domains/" + encodeURIComponent(d.domain_name) + "/ns-lock", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    domain_name: d.domain_name,
                    ns_locked: nextLocked,
                    records_unlocked: nextRecordsUnlocked,
                    keep_ns_and_push_records: true
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, code: r.status, data: j || {} };
                    });
                })
                .then(function (out) {
                    var target = window.resolveActiveDnsTarget(d);
                    if (out.ok && out.data.success !== false) {
                        if (isCf) {
                            window.showDhToast(d.domain_name + " : Cloudflare nameservers " +
                                (nextLocked ? "locked" : "unlocked") + " in portfolio.db.");
                        } else if (nextLocked === 1) {
                            window.showDhToast(d.domain_name + " : Nameservers locked in portfolio.db (DNS route: " + target.provider + ").");
                        } else {
                            window.showDhToast(d.domain_name + " : Domain unlocked in portfolio.db (" + target.provider + ").");
                        }
                        window.loadPortfolioFromDb();
                    } else {
                        d.ns_locked = prevLocked;
                        d.effective_ns_locked = prevEffLocked;
                        d.records_unlocked = prevRecordsUnlocked;
                        window.applyPortfolioFilters();
                        window.showDhToast((out.data && out.data.error) || ("NS lock update failed for " + d.domain_name + ": " + window._dhPlainHttp(out.code)), true);
                    }
                })
                .catch(function (e) {
                    d.ns_locked = prevLocked;
                    d.effective_ns_locked = prevEffLocked;
                    d.records_unlocked = prevRecordsUnlocked;
                    window.applyPortfolioFilters();
                    window.showDhToast("NS lock request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Update NS Lock", domain: d.domain_name });
    };

    window.bulkSetNsLockSelected = function (lockState) {
        var selected = Array.from(window.DH_STATE.selectedDomains);
        if (!selected.length) return;
        var allowCfUnlock = false;
        if (!lockState) {
            var selSet = {};
            selected.forEach(function (n) { selSet[String(n || "").toLowerCase()] = true; });
            var cfToUnlock = (window.DH_STATE.domains || []).filter(function (item) {
                var nm = String(item.domain_name || "").toLowerCase();
                return selSet[nm] && window.hasCloudflareNameservers(item) && window.isDomainNsLocked(item);
            }).map(function (item) { return item.domain_name; });
            if (cfToUnlock.length) {
                var confirmFn = (typeof window !== "undefined" && typeof window.confirm === "function")
                    ? window.confirm
                    : (typeof confirm === "function" ? confirm : null);
                if (confirmFn) {
                    var okBulk = confirmFn(
                        "Warning: " + cfToUnlock.length + " selected domain(s) use Cloudflare nameservers (active website): " +
                        cfToUnlock.join(", ") + ". Unlocking nameservers allows changing NS away from Cloudflare. Continue?"
                    );
                    if (!okBulk) return;
                }
                allowCfUnlock = true;
            }
        }
        // No optimistic state change: the table is re-synchronized from the
        // server only after the backend confirms.
        _runAct("bulkNsLock", function () {
            return fetch("/api/domains/bulk-ns-lock", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    domains: selected,
                    ns_locked: lockState ? 1 : 0,
                    records_unlocked: lockState ? 0 : 1,
                    allow_cloudflare_unlock: allowCfUnlock
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (d) {
                        return { ok: r.ok, code: r.status, data: d || {} };
                    });
                })
                .then(function (out) {
                    if (out.ok && out.data.success !== false) {
                        var updated = out.data.updated != null ? out.data.updated : selected.length;
                        var summary = updated + " of " + selected.length + " domain(s) " +
                            (lockState ? "locked" : "unlocked") + " in portfolio.db.";
                        if (out.data.skipped_cloudflare) {
                            summary += " " + out.data.skipped_cloudflare + " Cloudflare domain(s) skipped (confirmation required).";
                        }
                        window.showDhToast(summary);
                        window.loadPortfolioFromDb();
                    } else {
                        window.showDhToast((out.data && out.data.error) || ("Bulk NS lock failed: " + window._dhPlainHttp(out.code)), true);
                    }
                })
                .catch(function (e) {
                    window.showDhToast("Bulk NS lock request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Bulk NS Lock" });
    };

    var DH_PORTFOLIO_COLUMNS = [
        { key: "select", label: "Select", defaultVisible: true, locked: true },
        { key: "domain", label: "Domain", defaultVisible: true, locked: true },
        { key: "status", label: "Status", defaultVisible: true, locked: false },
        { key: "folder", label: "Folder", defaultVisible: false, locked: false },
        { key: "category", label: "Category", defaultVisible: false, locked: false },
        { key: "decision", label: "Decision", defaultVisible: false, locked: false },
        { key: "lander", label: "Marketplace & Lander", defaultVisible: true, locked: false },
        { key: "prices", label: "Price (BIN / Floor)", defaultVisible: true, locked: false },
        { key: "mp_afternic", label: "Afternic", defaultVisible: true, locked: false },
        { key: "mp_sedo", label: "Sedo", defaultVisible: true, locked: false },
        { key: "mp_atom", label: "Atom", defaultVisible: true, locked: false },
        { key: "mp_spaceship", label: "SellerHub", defaultVisible: true, locked: false },
        { key: "mp_dynadot", label: "Dynadot", defaultVisible: true, locked: false },
        { key: "mp_unstoppable", label: "Unstoppable", defaultVisible: true, locked: false },
        { key: "purchase_cost", label: "Purchase", defaultVisible: false, locked: false },
        { key: "renewal_cost", label: "Renewal/yr", defaultVisible: false, locked: false },
        { key: "views_30d", label: "Views 30d", defaultVisible: false, locked: false },
        { key: "offers", label: "Offers", defaultVisible: false, locked: false },
        { key: "registrar", label: "Registrar", defaultVisible: true, locked: false },
        { key: "dns_target", label: "Active DNS Target", defaultVisible: false, locked: false },
        { key: "ns_lock", label: "NS Lock & Record Policy", defaultVisible: true, locked: false },
        { key: "expiry_pm", label: "Expiration / Catch-All", defaultVisible: true, locked: false },
        { key: "actions", label: "Actions", defaultVisible: true, locked: true }
    ];
    window.DH_PORTFOLIO_COLUMNS = DH_PORTFOLIO_COLUMNS;

    window.togglePortfolioColumn = function (colKey, checked) {
        if (typeof colKey !== "string" || !colKey) return;
        var col = null;
        for (var i = 0; i < DH_PORTFOLIO_COLUMNS.length; i++) {
            if (DH_PORTFOLIO_COLUMNS[i].key === colKey) { col = DH_PORTFOLIO_COLUMNS[i]; break; }
        }
        if (!col || col.locked) return;
        window.DH_PORTFOLIO_COLUMN_STATE[colKey] = !!checked;
        applyColumnVisibility();
    };

    window.applyColumnVisibility = function () {
        document.querySelectorAll("#dh-portfolio-table th[data-col]").forEach(function (th) {
            th.style.display = _colIsVisible(th.getAttribute("data-col")) ? "" : "none";
        });
        document.querySelectorAll("#dh-portfolio-tbody td[data-col]").forEach(function (td) {
            td.style.display = _colIsVisible(td.getAttribute("data-col")) ? "" : "none";
        });
        // Keep the empty/loading state colspan aligned with the visible width.
        var visibleCount = getVisibleColumnCount();
        document.querySelectorAll("#dh-portfolio-tbody td[colspan]").forEach(function (td) {
            if (!td.getAttribute("data-col")) td.setAttribute("colspan", String(visibleCount));
        });
    };

    var DH_COL_TO_BACKEND = {
        domain: "domain",
        status: "status",
        folder: "folder",
        category: "category",
        lander: "lander",
        prices: "price",
        mp_afternic: "afternic",
        mp_sedo: "sedo",
        mp_atom: "atom",
        mp_spaceship: "spaceship",
        mp_dynadot: "dynadot",
        purchase_cost: "purchase",
        renewal_cost: "renew",
        views_30d: "views",
        registrar: "registrar",
        expiry_pm: "exp_date"
    };
    window.DH_COL_TO_BACKEND = DH_COL_TO_BACKEND;

    window.savePortfolioColumnPrefs = function () {
        // localStorage stores the full internal layout (all 22 keys).
        var cols = [];
        DH_PORTFOLIO_COLUMNS.forEach(function (c) {
            if (_colIsVisible(c.key)) cols.push(c.key);
        });
        try { localStorage.setItem("dh_portfolio_columns", JSON.stringify(cols)); } catch (e) {}
        renderColumnChecklist();
        applyColumnVisibility();
        // The backend only accepts its own (Sudos-style) names.
        var backendCols = [];
        cols.forEach(function (k) {
            var bc = DH_COL_TO_BACKEND[k];
            if (bc && backendCols.indexOf(bc) === -1) backendCols.push(bc);
        });
        fetch("/api/settings/ui-preferences", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ columns: backendCols, density: "comfortable" })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                window.showDhToast(res && res.success ? "Column layout saved." : "Layout applied locally.");
            })
            .catch(function () {
                window.showDhToast("Column layout applied locally.");
            });
    };

    window.resetPortfolioColumnPrefs = function () {
        DH_PORTFOLIO_COLUMNS.forEach(function (c) {
            window.DH_PORTFOLIO_COLUMN_STATE[c.key] = c.defaultVisible;
        });
        try { localStorage.removeItem("dh_portfolio_columns"); } catch (e) {}
        renderColumnChecklist();
        applyColumnVisibility();
        window.showDhToast("Columns reset to the default layout.");
    };

    window.loadPortfolioColumnPrefs = function () {
        // 1) Instant localStorage fallback, so the table is never rendered
        //    with a stale layout while the backend round-trip is pending.
        try {
            var ls = localStorage.getItem("dh_portfolio_columns");
            if (ls) _applyColumnList(JSON.parse(ls));
        } catch (e) {}
        renderColumnChecklist();
        applyColumnVisibility();
        // 2) Authoritative backend preferences (translated to internal keys).
        fetch("/api/settings/ui-preferences", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (res) {
                if (res && res.success && Array.isArray(res.columns) && res.columns.length) {
                    _applyBackendColumnList(res.columns);
                    renderColumnChecklist();
                    applyColumnVisibility();
                }
            })
            .catch(function () {});
    };

    window.changePortfolioPage = function (delta) {
        var total = window.DH_STATE.filteredDomains.length;
        var maxPage = Math.max(1, Math.ceil(total / window.DH_STATE.pageSize));
        var next = window.DH_STATE.currentPage + delta;
        if (next >= 1 && next <= maxPage) {
            window.DH_STATE.currentPage = next;
            renderPortfolioTableRows();
        }
    };

    window.changePortfolioPageSize = function (size) {
        window.DH_STATE.pageSize = parseInt(size, 10) || 25;
        window.DH_STATE.currentPage = 1;
        renderPortfolioTableRows();
    };

    window.toggleSelectDomain = function (domain, isChecked) {
        if (isChecked) window.DH_STATE.selectedDomains.add(domain);
        else window.DH_STATE.selectedDomains.delete(domain);
        updateBulkBar();
    };

    window.toggleSelectAllDomains = function (isChecked) {
        window.DH_STATE.filteredDomains.forEach(function (d) {
            if (isChecked) window.DH_STATE.selectedDomains.add(d.domain_name);
            else window.DH_STATE.selectedDomains.delete(d.domain_name);
        });
        updateBulkBar();
        renderPortfolioTableRows();
    };

    window.clearBulkSelection = function () {
        window.DH_STATE.selectedDomains.clear();
        var allCb = document.getElementById("dh-select-all");
        if (allCb) allCb.checked = false;
        updateBulkBar();
        renderPortfolioTableRows();
    };

    window.openBulkActionsModal = function () {
        var modal = document.getElementById("dh-bulk-modal");
        if (!modal) return;
        var n = window.DH_STATE.selectedDomains.size;
        if (n === 0) {
            window.showDhToast("Select at least one domain in the portfolio table first.", true);
            return;
        }
        var countEl = document.getElementById("bulk-modal-count");
        var previewEl = document.getElementById("bulk-modal-preview");
        if (countEl) countEl.textContent = n;
        if (previewEl) {
            var names = Array.from(window.DH_STATE.selectedDomains).sort();
            var shown = names.slice(0, 8).join(", ");
            previewEl.textContent = shown + (names.length > 8 ? "  + " + (names.length - 8) + " more" : "");
        }
        // Reset form state
        var fi = document.getElementById("bulk-folder-input");
        if (fi) fi.value = "";
        var pc = document.getElementById("bulk-price-percent");
        if (pc) pc.value = "";
        var pb = document.getElementById("bulk-price-bin");
        if (pb) pb.value = "";
        var del = document.getElementById("bulk-delete-confirm");
        if (del) del.checked = false;
        var rec = document.getElementById("bulk-price-recalibrate");
        if (rec) rec.checked = true;
        var actionSel = document.getElementById("bulk-modal-action");
        if (actionSel) actionSel.value = "set_folder";
        window.onBulkModalActionChange();
        modal.classList.add("open");
    };

    window.closeBulkActionsModal = function () {
        var modal = document.getElementById("dh-bulk-modal");
        if (modal) modal.classList.remove("open");
    };

    window.onBulkPriceModeChange = function () {
        var pmSel = document.getElementById("bulk-price-mode");
        var mode = pmSel ? pmSel.value : "percent";
        var pctWrap = document.getElementById("bulk-price-percent-wrap");
        var fixWrap = document.getElementById("bulk-price-fixed-wrap");
        if (pctWrap) pctWrap.style.display = mode === "percent" ? "block" : "none";
        if (fixWrap) fixWrap.style.display = mode === "fixed_bin" ? "block" : "none";
    }

    window.onBulkModalActionChange = function () {
        var sel = document.getElementById("bulk-modal-action");
        var action = sel ? sel.value : "";
        _showBulkParamPanel({
            set_folder: "folder",
            set_category: "category",
            set_decision: "decision",
            update_capitalization: "cap",
            adjust_prices: "prices",
            fetch_nameservers: "info",
            sync_registrars: "info",
            delete: "delete"
        }[action] || "info");
        if (action === "adjust_prices") onBulkPriceModeChange();
        var btn = document.getElementById("bulk-modal-submit-btn");
        if (btn) {
            btn.textContent = action === "delete" ? "Execute Delete" : "Execute Bulk Action";
        }
    };

    window.executeBulkActionFromModal = function () {
        var sel = document.getElementById("bulk-modal-action");
        var action = sel ? sel.value : "";
        if (!action) return;

        // Map the selected domain names to their numeric ids (portfolio.db).
        var names = Array.from(window.DH_STATE.selectedDomains);
        var ids = [];
        (window.DH_STATE.domains || []).forEach(function (d) {
            if (d.id != null && names.indexOf(d.domain_name) !== -1) ids.push(d.id);
        });
        if (!ids.length) {
            window.showDhToast("No valid domain IDs found for the current selection.", true);
            return;
        }

        var payload = { action: action, domain_ids: ids };
        if (action === "set_folder") {
            payload.value = String((document.getElementById("bulk-folder-input") || {}).value || "").trim();
            if (!payload.value) { window.showDhToast("Enter a folder name first.", true); return; }
        } else if (action === "set_category") {
            payload.value = (document.getElementById("bulk-category-select") || {}).value || "Other";
        } else if (action === "set_decision") {
            payload.value = (document.getElementById("bulk-decision-select") || {}).value || "REVIEW";
        } else if (action === "update_capitalization") {
            payload.mode = (document.getElementById("bulk-cap-mode") || {}).value || "title";
        } else if (action === "adjust_prices") {
            var mode = (document.getElementById("bulk-price-mode") || {}).value || "percent";
            payload.mode = mode;
            if (mode === "percent") {
                payload.percent = Number((document.getElementById("bulk-price-percent") || {}).value || 0);
                if (!isFinite(payload.percent) || payload.percent === 0) {
                    window.showDhToast("Enter a non-zero percent (e.g. 10 or -15).", true);
                    return;
                }
            } else if (mode === "fixed_bin") {
                payload.buy_now_price = Number((document.getElementById("bulk-price-bin") || {}).value || 0);
                if (!(payload.buy_now_price > 0)) {
                    window.showDhToast("Enter a valid Buy Now price.", true);
                    return;
                }
            }
            var recCb = document.getElementById("bulk-price-recalibrate");
            payload.recalibrate = recCb ? recCb.checked : true;
        } else if (action === "delete") {
            var conf = document.getElementById("bulk-delete-confirm");
            if (!conf || !conf.checked) {
                window.showDhToast("You must tick the explicit confirmation before deleting.", true);
                return;
            }
        }

        var btn = document.getElementById("bulk-modal-submit-btn");
        _runAct("bulkAction:" + action, function () {
            return fetch("/api/bulk_action", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify(payload)
            })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    // CON-F4: the backend answers success:false + partial:true with
                    // an errors[] list on a partially failing bulk delete. We must
                    // show an honest error toast (naming the failed domains) and
                    // still reload, so the remaining (undeleted) rows are visible.
                    var failed = (res && Array.isArray(res.errors)) ? res.errors : [];
                    if (res && (res.success || res.partial)) {
                        if (failed.length) {
                            var names = failed.map(function (e) {
                                return (e && (e.domain_name || e.domain_id)) || "?";
                            }).join(", ");
                            window.showDhToast(
                                "Bulk action partially failed: " + (res.deleted != null ? res.deleted : 0) +
                                " deleted, " + (res.failed != null ? res.failed : failed.length) +
                                " failed (" + names + "). The failed domains were NOT deleted.", true);
                        } else {
                            var extra = "";
                            if (res.updated != null) {
                                extra = " (" + res.updated + " updated" + (res.skipped ? ", " + res.skipped + " skipped" : "") + ")";
                            }
                            window.showDhToast((res.message || "Bulk action applied.") + extra);
                        }
                        window.closeBulkActionsModal();
                        window.loadPortfolioFromDb();
                    } else {
                        var errDetail = (res && res.error) || "Unknown error";
                        if (failed.length) {
                            errDetail = errDetail + " | " + failed.map(function (e) {
                                return (e && (e.domain_name || e.domain_id)) || "?";
                            }).join(", ");
                        }
                        window.showDhToast("Bulk action failed: " + errDetail, true);
                    }
                })
                .catch(function (e) {
                    window.showDhToast("Bulk action network error: " + e, true);
                });
        }, { btn: btn, label: "Bulk Action (" + action + ")" });
    };

    var _dhArchiveDebounceTimer = null;

    window.switchDomainsSubView = function (mode, btnEl) {
        if (mode !== 'archive' && mode !== 'expiring') mode = 'portfolio';
        var tabs = document.querySelectorAll('#dh-domains-subtabs [data-domains-subview]');
        for (var i = 0; i < tabs.length; i++) {
            var on = tabs[i].getAttribute('data-domains-subview') === mode;
            if (on) tabs[i].classList.add('active');
            else tabs[i].classList.remove('active');
        }
        if (btnEl) btnEl.classList.add('active');
        var slot = document.getElementById('dh-domains-Mirror-Slot');
        var panel = document.getElementById('dh-domains-archive-panel');
        var expPanel = document.getElementById('dh-domains-expiring-panel');
        if (mode === 'archive') {
            if (slot) slot.style.display = 'none';
            if (panel) panel.style.display = '';
            if (expPanel) expPanel.style.display = 'none';
            if (typeof window.loadDomainsArchive === 'function') window.loadDomainsArchive();
        } else if (mode === 'expiring') {
            if (slot) slot.style.display = 'none';
            if (panel) panel.style.display = 'none';
            if (expPanel) expPanel.style.display = '';
            if (typeof window.loadExpiringDomains === 'function') window.loadExpiringDomains();
        } else {
            if (panel) panel.style.display = 'none';
            if (expPanel) expPanel.style.display = 'none';
            if (slot) slot.style.display = '';
        }
    };

    // "Expiring <= 7 Days" sub-view: active domains whose registrar
    // expiry date is within 7 days (already expired sorted first).
    // Source: window.DH_STATE.domains (portfolio already loaded - no request),
    // falling back to /api/portfolio when memory is empty. Day semantics
    // aligned with the "Expiring7" filter in domainhub-core.js (days <= 7).
    window._dhExpiringDaysLeft = function (expDate) {
        if (!expDate) return null;
        var d = new Date(String(expDate).slice(0, 10) + 'T00:00:00');
        if (isNaN(d.getTime())) return null;
        var now = new Date();
        var today = new Date(now.getFullYear(), now.getMonth(), now.getDate());
        return Math.round((d.getTime() - today.getTime()) / 86400000);
    };

    window._dhExpiringList = function () {
        var doms = (window.DH_STATE && window.DH_STATE.domains) || [];
        var out = [];
        doms.forEach(function (d) {
            if (String(d.status || '') === 'Vendu') return; // vendus = hors lifecycle
            var days = window._dhExpiringDaysLeft(d.expiration_date);
            if (days === null || days > 7) return;
            out.push({ d: d, days: days });
        });
        out.sort(function (a, b) { return a.days - b.days; });
        return out;
    };

    window.updateExpiringSoonBadge = function () {
        var badge = document.getElementById('dh-expiring-total-badge');
        if (badge) badge.textContent = String(window._dhExpiringList().length);
    };

    // Cheap badge-only hydration for the "Deleted & Dropped Archive"
    // sub-tab counter: /api/archive/domains with limit=1 returns the
    // global (unfiltered) counts {deleted, dropped} plus a single row.
    // Keeps the badge off its default "0" from the initial portfolio
    // load and re-syncs it after every portfolio reload (mutations).
    window.loadArchiveBadgeCounts = function () {
        var badge = document.getElementById('dh-archive-total-badge');
        if (!badge) return;
        fetch('/api/archive/domains?limit=1', { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) return;
                var counts = d.counts || { deleted: 0, dropped: 0 };
                badge.textContent = String((counts.deleted || 0) + (counts.dropped || 0));
            })
            .catch(function () { /* non-fatal: keep the previous badge value */ });
    };

    window.loadExpiringDomains = function () {
        var tbody = document.getElementById('dh-expiring-tbody');
        if (!tbody) return;
        var render = function (items) {
            window.updateExpiringSoonBadge();
            if (!items.length) {
                tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:var(--dh-text-muted);">No domain expires within the next 7 days.</td></tr>';
                return;
            }
            var html = '';
            items.forEach(function (it) {
                var d = it.d;
                var days = it.days;
                var daysBadge;
                if (days < 0) {
                    daysBadge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(220,38,38,.14); color:#be123c;">EXPIRED ' + Math.abs(days) + ' d</span>';
                } else if (days <= 3) {
                    daysBadge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(220,38,38,.12); color:#be123c;">' + days + ' d left</span>';
                } else {
                    daysBadge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(217,119,6,.16); color:#b45309;">' + days + ' d left</span>';
                }
                var name = d.domain_name || '';
                var inspect = (typeof window.openDomainInspectModal === 'function')
                    ? '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" onclick="openDomainInspectModal(\'' + escapeHtml(name).replace(/'/g, '\\\'') + '\')">Inspect</button>'
                    : '<span style="color:var(--dh-text-muted);">-</span>';
                html += '<tr>' +
                    '<td style="padding:8px 12px; font-weight:600;"><code>' + escapeHtml(name) + '</code></td>' +
                    '<td style="padding:8px 12px;">' + escapeHtml(d.registrar || '-') + '</td>' +
                    '<td style="padding:8px 12px;">' + escapeHtml(d.status || '-') + '</td>' +
                    '<td style="padding:8px 12px;">' + (Number(d.buy_now_price) > 0 ? formatUsd(d.buy_now_price) : '-') + '</td>' +
                    '<td style="padding:8px 12px;">' + (Number(d.floor_price) > 0 ? formatUsd(d.floor_price) : '-') + '</td>' +
                    '<td style="padding:8px 12px;">' + escapeHtml(String(d.expiration_date || '-').slice(0, 10)) + '</td>' +
                    '<td style="padding:8px 12px;">' + daysBadge + '</td>' +
                    '<td style="padding:8px 12px;">' + inspect + '</td>' +
                    '</tr>';
            });
            tbody.innerHTML = html;
        };
        var doms = (window.DH_STATE && window.DH_STATE.domains) || [];
        if (doms.length) {
            render(window._dhExpiringList());
            return;
        }
        // Fallback: portfolio not yet loaded in memory.
        tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:var(--dh-text-muted);">Loading portfolio...</td></tr>';
        fetch('/api/portfolio', { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                var items = (d && (d.domains || d.items)) || [];
                if (items.length && (!window.DH_STATE || !window.DH_STATE.domains || !window.DH_STATE.domains.length)) {
                    window.DH_STATE.domains = items;
                }
                render(window._dhExpiringList());
            })
            .catch(function () {
                tbody.innerHTML = '<tr><td colspan="8" style="padding:14px 12px; color:#b91c1c;">Unable to load the portfolio.</td></tr>';
            });
    };

    window.loadDomainsArchive = function () {
        var tbody = document.getElementById('dh-archive-tbody');
        if (!tbody) return;
        var typeEl = document.getElementById('archive-type-filter');
        var searchEl = document.getElementById('archive-search-input');
        var type = (typeEl && typeEl.value) ? typeEl.value : 'all';
        var search = (searchEl && searchEl.value) ? searchEl.value.trim() : '';
        var qs = '/api/archive/domains?type=' + encodeURIComponent(type) +
            (search ? '&search=' + encodeURIComponent(search) : '') + '&limit=200';
        tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:var(--dh-text-muted);">Loading archive...</td></tr>';
        fetch(qs, { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || 'Unable to load the archive.') + '</td></tr>';
                    return;
                }
                var counts = d.counts || { deleted: 0, dropped: 0 };
                var badge = document.getElementById('dh-archive-total-badge');
                if (badge) badge.textContent = String((counts.deleted || 0) + (counts.dropped || 0));
                var items = d.items || [];
                var selAll = document.getElementById('archive-select-all');
                if (selAll) selAll.checked = false;
                if (!items.length) {
                    tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:var(--dh-text-muted);">No archived domains found.</td></tr>';
                    return;
                }
                var html = '';
                items.forEach(function (it) {
                    var isDropped = (it.archive_type === 'dropped');
                    var typeBadge = isDropped
                        ? '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(217,119,6,.16); color:#b45309;">Dropped (Expired)</span>'
                        : '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(220,38,38,.12); color:#be123c;">Deleted</span>';
                    // Post-expiration lifecycle stage + "Recovery = Yes/No" gate
                    var isRecoverable = (it.recoverable !== 0 && it.recoverable !== false);
                    var stageCell = it.stage_label
                        ? '<span style="font-size:11px; font-weight:600; color:' + (isRecoverable ? '#15803d' : '#be123c') + ';">' +
                          escapeHtml(it.stage_label) + '</span>' +
                          '<div style="font-size:10.5px; color:var(--dh-text-muted); margin-top:1px;">Recovery: ' +
                          escapeHtml(it.recover_label || '-') + '</div>'
                        : '<span style="color:var(--dh-text-muted);">-</span>';
                    var restoreAttrs = isRecoverable
                        ? 'style="margin-right:6px;"'
                        : 'title="' + escapeHtml(it.stage_detail || 'Recovery impossible') +
                          '" style="margin-right:6px; opacity:.75;"';
                    html += '<tr style="border-top:1px solid var(--dh-border);">' +
                        '<td style="padding:8px 12px;"><input type="checkbox" class="dh-archive-row-cb" data-archive-id="' +
                            escapeHtml(String(it.id)) + '" aria-label="Select ' + escapeHtml(it.domain_name) + '"></td>' +
                        '<td style="padding:8px 12px; font-weight:600;">' + escapeHtml(it.domain_name) + '</td>' +
                        '<td style="padding:8px 12px;">' + typeBadge + '</td>' +
                        '<td style="padding:8px 12px;">' + escapeHtml(it.last_buy_now_price != null ? '$' + it.last_buy_now_price : '-') + '</td>' +
                        '<td style="padding:8px 12px;">' + escapeHtml(it.purchase_cost != null ? '$' + it.purchase_cost : '-') + '</td>' +
                        '<td style="padding:8px 12px;">' + escapeHtml(it.registrar || '-') + '</td>' +
                        '<td style="padding:8px 12px;">' + escapeHtml(it.expiration_date || '-') + '</td>' +
                        '<td style="padding:8px 12px;">' + stageCell + '</td>' +
                        '<td style="padding:8px 12px; max-width:180px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="' +
                            escapeHtml(it.reason || '') + '">' + escapeHtml(it.reason || '-') + '</td>' +
                        '<td style="padding:8px 12px;">' + escapeHtml(String(it.archived_at || '').replace('T', ' ').slice(0, 16)) + '</td>' +
                        '<td style="padding:8px 12px; white-space:nowrap;">' +
                        '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-archive-id="' + escapeHtml(String(it.id)) +
                            '" data-archive-domain="' + escapeHtml(it.domain_name) +
                            '" onclick="restoreArchivedDomainFromBtn(this)" ' + restoreAttrs + '>Restore</button>' +
                        '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-archive-id="' + escapeHtml(String(it.id)) +
                            '" data-archive-domain="' + escapeHtml(it.domain_name) +
                            '" onclick="purgeSingleArchivedDomainFromBtn(this)" style="color:#be123c; border-color:#fecdd3;">Purge</button>' +
                        '</td>' +
                        '</tr>';
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="11" style="padding:14px 12px; color:#b91c1c;">Error: ' +
                    escapeHtml(String(e)) + '</td></tr>';
            });
    };

    window._dhArchiveDebounce = function () {
        if (_dhArchiveDebounceTimer) clearTimeout(_dhArchiveDebounceTimer);
        _dhArchiveDebounceTimer = setTimeout(function () {
            _dhArchiveDebounceTimer = null;
            if (typeof window.loadDomainsArchive === 'function') window.loadDomainsArchive();
        }, 400);
    };

    window.restoreArchivedDomainFromBtn = function (btn) {
        var id = Number(btn.getAttribute('data-archive-id'));
        var dom = btn.getAttribute('data-archive-domain') || '';
        if (!id) {
            window.showDhToast('Invalid archive entry.', true);
            return;
        }
        if (!window.confirm('Restore ' + dom + ' back into active portfolio.db?\n\n' +
            'The live renewal is verified first (registrar + RDAP). On success the ' +
            'marketplaces, Catch-All and Sales Lander are re-aligned automatically.')) return;
        _runAct('archiveRestore:' + id, function () {
            return fetch('/api/archive/domains/restore', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({ archive_id: id })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                    var d = res.d || {};
                    if (!res.ok || !d.success) {
                        if (d.error_code === 'RENEWAL_NOT_DETECTED') {
                            window.showDhToast('Renewal not detected for "' + dom + '": live expiration ' +
                                (d.live_expiration_date || 'unknown') + ' vs archived ' +
                                (d.archived_expiration_date || 'n/a') +
                                '. Renew the domain at the registrar first, then restore.', true);
                        } else {
                            window.showDhToast('Restore failed: ' + (d.error || window._dhPlainHttp(res.code)), true);
                        }
                        return;
                    }
                    var newExp = d.expiration_date || '';
                    // BATCH-4: track the automatic re-alignment job in the
                    // Operation Center through the alignment tracker: live
                    // 6-marketplace progress in #dh-op-pill + modal-op-progress,
                    // persistent final state (SUCCESS / PARTIAL / ERROR) and
                    // history entry (Restore & Re-Align).
                    if (d.job_id && typeof window._dhTrackAlignJob === "function") {
                        window._dhTrackAlignJob(dom, d.job_id, "restore-realign");
                    }
                    window.showDhToast('"' + dom + '" restored (Actif, expiration ' + (newExp || '?') +
                        (d.job_id ? ' - marketplaces, catch-all & lander re-aligning in the Operation Center' : '') + ').');
                    window.loadDomainsArchive();
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                })
                .catch(function (e) {
                    window.showDhToast('Restore network error: ' + e, true);
                });
        }, { btn: btn, label: 'Restore Archived Domain', domain: dom });
    };

    window.purgeSingleArchivedDomainFromBtn = function (btn) {
        var id = Number(btn.getAttribute('data-archive-id'));
        var dom = btn.getAttribute('data-archive-domain') || '';
        if (!id) {
            window.showDhToast('Invalid archive entry.', true);
            return;
        }
        if (!window.confirm('Permanently purge "' + dom + '" from the archive? This cannot be undone.')) return;
        _runAct('archivePurge:' + id, function () {
            return fetch('/api/archive/domains/purge', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({ archive_ids: [id] })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                    if (!res.ok || !res.d || !res.d.success) {
                        window.showDhToast('Purge failed: ' + ((res.d && res.d.error) || window._dhPlainHttp(res.code)), true);
                        return;
                    }
                    window.showDhToast('"' + dom + '" permanently purged from the archive.');
                    window.loadDomainsArchive();
                })
                .catch(function (e) {
                    window.showDhToast('Purge network error: ' + e, true);
                });
        }, { btn: btn, label: 'Purge Archive Entry', domain: dom });
    };

    window.toggleSelectAllArchive = function (checked) {
        var boxes = document.querySelectorAll('.dh-archive-row-cb');
        for (var i = 0; i < boxes.length; i++) boxes[i].checked = !!checked;
    };

    window.purgeSelectedArchiveDomains = function (btn) {
        var ids = [];
        var boxes = document.querySelectorAll('.dh-archive-row-cb');
        for (var i = 0; i < boxes.length; i++) {
            if (boxes[i].checked) {
                var id = Number(boxes[i].getAttribute('data-archive-id'));
                if (id) ids.push(id);
            }
        }
        if (!ids.length) {
            window.showDhToast('Select at least one archived domain to purge.', true);
            return;
        }
        if (!window.confirm('Permanently purge ' + ids.length + ' archived entr' + (ids.length > 1 ? 'ies' : 'y') +
            ' from the archive? This cannot be undone.')) {
            return;
        }
        _runAct('archivePurgeSelected', function () {
            return fetch('/api/archive/domains/purge', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({ archive_ids: ids })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                    if (!res.ok || !res.d || !res.d.success) {
                        window.showDhToast('Purge failed: ' + ((res.d && res.d.error) || window._dhPlainHttp(res.code)), true);
                        return;
                    }
                    window.showDhToast(res.d.purged + ' archive entr' + (res.d.purged > 1 ? 'ies' : 'y') + ' permanently purged.');
                    window.loadDomainsArchive();
                })
                .catch(function (e) {
                    window.showDhToast('Purge network error: ' + e, true);
                });
        }, { btn: btn, label: 'Purge Selected Archives' });
    };

})();
