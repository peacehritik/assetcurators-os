(function () {
    "use strict";

    /**
     * Global state 100% driven by portfolio.db (34 user tables - zero invented values)
     */
    window.DH_STATE = {
        domains: [],
        filteredDomains: [],
        auditLogs: [],
        syncCounts: {},
        alerts: [],
        selectedDomains: new Set(),
        currentPage: 1,
        pageSize: 25,
        searchQuery: ""
    };

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }
    window.escapeHtml = escapeHtml;

    function formatUsd(val) {
        var num = Number(val);
        if (!isFinite(num) || num <= 0) return "-";
        return "$" + Math.round(num).toLocaleString("en-US");
    }
    window.formatUsd = formatUsd;

    /**
     * KPI variant of formatUsd - always renders "$0" (never "$-" or "$$").
     * Used by the Deal Desk KPIs where the value can legitimately be 0.
     */
    function formatUsdKpi(val) {
        var num = Number(val);
        if (!isFinite(num) || num < 0) num = 0;
        return "$" + Math.round(num).toLocaleString("en-US");
    }
    window.formatUsdKpi = formatUsdKpi;

    /**
     * Dynamically detects whether the domain currently uses Cloudflare nameservers
     * from the `current_nameservers` and `dns_provider` columns of portfolio.db
     */

    /**
     * Determines whether the domain's nameservers are locked in portfolio.db
     */

    /**
     * Determines whether adding/modifying A/CNAME/MX records is allowed on the active NS
     */

    /**
     * Catch-All "Active" (truth of time): the PurelyMail rule must exist,
     * and if the DNS has been verified live (pm_dns.last_synced_at), it must
     * pass MX/SPF/DKIM/DMARC (verified DNS KO = inactive, emails not delivered).
     */

    /**
     * Resolves the real DNS API target corresponding to the domain's active nameservers
     */

    window.showDhToast = function (message, isError, opts) {
        var container = document.getElementById("dh-toast-container");
        if (!container) return;
        var toast = document.createElement("div");
        var tone = (opts && opts.tone) ? String(opts.tone) : "";
        var cls = "dh-toast";
        if (isError) cls += " error";
        else if (tone === "info" || tone === "partial" || tone === "error") cls += " " + tone;
        toast.className = cls;
        toast.textContent = message;
        container.appendChild(toast);
        setTimeout(function () {
            if (toast.parentNode) toast.parentNode.removeChild(toast);
        }, (opts && opts.durationMs) || 4200);
    };


    /**
     * Navigation SPA
     */
    window.switchCrmView = function (viewId, navBtn) {
        var previousView = null;
        document.querySelectorAll(".dh-view-section").forEach(function (sec) {
            if (sec.classList.contains("active")) previousView = sec.id;
            sec.classList.remove("active");
        });
        var target = document.getElementById(viewId);
        if (target) target.classList.add("active");

        document.querySelectorAll(".dh-nav-item[data-dh-view]").forEach(function (btn) {
            btn.classList.toggle("active", btn.getAttribute("data-dh-view") === viewId);
        });
        if (navBtn && navBtn.classList) {
            navBtn.classList.add("active");
        }

        if (viewId === "view-domains") {
            var slot = document.getElementById("dh-domains-Mirror-Slot");
            var card = document.getElementById("dh-portfolio-card");
            if (slot && card && card.parentNode !== slot) {
                slot.appendChild(card);
            }
            // Phase 3B-2: keep sub-tab state coherent - if the archive is active, refresh it
            var archPanel = document.getElementById("dh-domains-archive-panel");
            if (archPanel && archPanel.style.display !== "none" && typeof window.loadDomainsArchive === "function") {
                window.loadDomainsArchive();
            }
        } else if (viewId === "view-dashboard") {
            var dash = document.getElementById("view-dashboard");
            var cardBack = document.getElementById("dh-portfolio-card");
            var bento = dash ? dash.querySelector(".dh-bento-grid") : null;
            if (dash && cardBack && bento && cardBack.parentNode !== dash) {
                dash.insertBefore(cardBack, bento);
            }
        } else if (viewId === "view-marketplaces") {
            // Phase 4B: mirror + interactive hubs + watchlist (listing monitor)
            if (typeof window.renderMarketplaceMirrorTable === "function") {
                window.renderMarketplaceMirrorTable();
            }
            if (typeof window.loadMpHub === "function") {
                window.loadMpHub();
            }
            if (typeof window.loadWatchlist === "function") {
                window.loadWatchlist();
            }
            // If #dh-global-search already holds a query,
            // the Mirror must show the filtered rows on view entry.
            if (typeof window.applyMarketplaceMirrorFilters === "function") {
                window.applyMarketplaceMirrorFilters();
            }
        } else if (viewId === "view-deals") {
            // Phase 5B : Deal Desk (pipeline commercial)
            if (typeof window.loadDealDeskOverview === "function") {
                window.loadDealDeskOverview();
            }
            if (typeof window.loadDealsTabContent === "function") {
                window.loadDealsTabContent(window._ddActiveTabName());
            }
        } else if (viewId === "view-finances") {
            // Phase 6B : Finances & Insights (ledger + analytics)
            if (typeof window.loadFinancesView === "function") {
                window.loadFinancesView();
            }
        } else if (viewId === "view-automations") {
            // Phase 8B: multi-channel alerts + snapshots + weekly report
            if (typeof window.loadAlertChannels === "function") {
                window.loadAlertChannels();
            }
            if (typeof window.loadPortfolioSnapshots === "function") {
                window.loadPortfolioSnapshots();
            }
        } else if (viewId === "view-inbox" && typeof window.loadPurelymailInbox === "function") {
            window.populateInboxDomainFilter();
            window.loadPurelymailInbox();
        } else if (viewId === "view-analytics") {
            window.refreshAuditLogsView();
            if (typeof window.loadTerminalLogs === "function") {
                window.loadTerminalLogs();
            }
        } else if (viewId === "view-notifications") {
            if (typeof window.loadNotificationsCenter === "function") {
                window.loadNotificationsCenter();
            } else {
                window.renderNotificationsCenter();
            }
        } else if (viewId === "view-settings" && typeof window.refreshAllSettingsData === "function") {
            window.refreshAllSettingsData();
        }

        // Leaving the Live Server Terminal view: stop any background tail polling.
        if (previousView === "view-analytics" && viewId !== "view-analytics" && window.TERMINAL_TAIL_TIMER) {
            clearInterval(window.TERMINAL_TAIL_TIMER);
            window.TERMINAL_TAIL_TIMER = null;
            var tailBtnOff = document.getElementById("term-tail-btn");
            if (tailBtnOff) tailBtnOff.textContent = "Live Tail: OFF";
        }

        document.querySelectorAll(".dh-dropdown-menu.open").forEach(function (m) {
            m.classList.remove("open");
        });

        // A view just became visible: recompute top scrollbar visibility/widths
        // (hidden views report clientWidth 0, so this must run after the swap).
        _dhScheduleDualScrollSync();
    };

    /* ==================== LIVE SERVER TERMINAL (app.py logs) ==================== */
    window.TERMINAL_TAIL_TIMER = null;


    window.scrollToPortfolioTable = function () {
        window.switchCrmView("view-dashboard");
        var el = document.getElementById("dh-portfolio-card");
        if (el) el.scrollIntoView({ behavior: "smooth", block: "start" });
    };

    window.toggleMobileSidebar = function () {
        var sb = document.getElementById("dh-sidebar");
        if (sb) sb.classList.toggle("mobile-open");
    };

    window.toggleHeaderDropdown = function (id) {
        document.querySelectorAll(".dh-dropdown-menu").forEach(function (m) {
            if (m.id !== id) m.classList.remove("open");
        });
        var target = document.getElementById(id);
        if (target) target.classList.toggle("open");
    };

    document.addEventListener("click", function (e) {
        if (!e.target.closest(".dh-dropdown-wrap")) {
            document.querySelectorAll(".dh-dropdown-menu.open").forEach(function (m) {
                m.classList.remove("open");
            });
        }
    });

    document.addEventListener("keydown", function (e) {
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
            e.preventDefault();
            var input = document.getElementById("dh-global-search");
            if (input) input.focus();
            return;
        }
        // Escape from the global field clears it and re-runs the
        // active view filter (empty query = all rows come back).
        if (e.key === "Escape") {
            var g = document.getElementById("dh-global-search");
            if (g && document.activeElement === g) {
                g.value = "";
                if (typeof window.handleGlobalDomainSearch === "function") window.handleGlobalDomainSearch("");
            }
        }
    });

    window.handleGlobalDomainSearch = function (query) {
        window.DH_STATE.searchQuery = String(query || "").trim().toLowerCase();
        window.DH_STATE.currentPage = 1;
        // Dispatch on the active view - on view-marketplaces
        // the query filters the 6-Marketplace Price Mirror without switching to
        // view-domains; any other view keeps the portfolio behavior.
        var activeView = (document.querySelector(".dh-view-section.active") || {}).id || "";
        if (activeView === "view-marketplaces" && typeof window.applyMarketplaceMirrorFilters === "function") {
            window.applyMarketplaceMirrorFilters();
            return;
        }
        window.applyPortfolioFilters();
    };

    function populateRegistrarFilterFromDb(domains) {
        var sel = document.getElementById("filter-registrar");
        if (!sel) return;
        var currentVal = sel.value;
        var regSet = new Set();
        domains.forEach(function (d) {
            var r = String(d.registrar || "").trim();
            if (r) regSet.add(r);
        });
        var html = '<option value="">All Registrars (' + regSet.size + ")</option>";
        Array.from(regSet).sort().forEach(function (r) {
            var selected = r === currentVal ? " selected" : "";
            html += '<option value="' + escapeHtml(r) + '"' + selected + ">" + escapeHtml(r) + "</option>";
        });
        sel.innerHTML = html;
    }
    window.populateRegistrarFilterFromDb = populateRegistrarFilterFromDb;

    /**
     * Fills the Folder and TLD filter selects from portfolio.db (never invented values).
     */
    function populatePortfolioExtraFilters(domains) {
        var folderSel = document.getElementById("filter-folder");
        if (folderSel) {
            var curF = folderSel.value;
            var folders = {};
            domains.forEach(function (d) {
                var f = String(d.folder || "").trim();
                if (f) folders[f] = true;
            });
            var fh = '<option value="">All Folders (' + Object.keys(folders).length + ")</option>";
            Object.keys(folders).sort().forEach(function (f) {
                fh += '<option value="' + escapeHtml(f) + '"' + (f === curF ? " selected" : "") + ">" + escapeHtml(f) + "</option>";
            });
            folderSel.innerHTML = fh;
        }
        var tldSel = document.getElementById("filter-tld");
        if (tldSel) {
            var curT = String(tldSel.value || "").trim().toLowerCase().replace(/^\.+/, "");
            var tl = {};
            domains.forEach(function (d) {
                var t = String(d.tld || "").trim().toLowerCase().replace(/^\.+/, "");
                if (!t) {
                    var parts = String(d.domain_name || "").toLowerCase().split(".");
                    if (parts.length >= 2) t = parts[parts.length - 1].replace(/^\.+/, "");
                }
                if (t) tl[t] = true;
            });
            var th = '<option value="">All TLDs (' + Object.keys(tl).length + ")</option>";
            Object.keys(tl).sort().forEach(function (t) {
                th += '<option value="' + escapeHtml(t) + '"' + (t === curT ? " selected" : "") + ">" + escapeHtml("." + t) + "</option>";
            });
            tldSel.innerHTML = th;
        }
    }
    window.populatePortfolioExtraFilters = populatePortfolioExtraFilters;

    function _registrarSymbol(r) {
        var low = String(r || "").toLowerCase();
        if (low.indexOf("namecheap") !== -1) return "#reg-namecheap";
        if (low.indexOf("spaceship") !== -1) return "#mp-spaceship";
        if (low.indexOf("unstoppable") !== -1) return "#reg-unstoppable";
        if (low.indexOf("dynadot") !== -1) return "#mp-dynadot";
        if (low.indexOf("cloudflare") !== -1) return "#reg-cloudflare";
        return "#icon-globe";
    }
    window._registrarSymbol = _registrarSymbol;

    // Column 1: the REGISTRAR (where the domain is registered), independent of the active DNS.
    function getRegistrarCellHtml(d) {
        var r = String(d.registrar || "Unknown").trim();
        return (
            '<span class="dh-provider-inline">' +
            '<svg width="16" height="16"><use href="' + _registrarSymbol(r) + '"></use></svg>' +
            "<span>" + escapeHtml(r) + "</span>" +
            "</span>"
        );
    }
    window.getRegistrarCellHtml = getRegistrarCellHtml;

    // Column 2: the real ACTIVE DNS TARGET (NS in service), which may differ from the registrar
    // (e.g.: premium Atom that imposes its NS, or a Cloudflare zone on an Unstoppable/Namecheap domain).
    function getActiveDnsTargetCellHtml(d) {
        var dnsTarget = window.resolveActiveDnsTarget(d);
        var regLow = String(d.registrar || "").toLowerCase();
        var differs = (dnsTarget.mode === "atom") ||
            (dnsTarget.mode === "cloudflare" && regLow.indexOf("cloudflare") === -1);
        var sym = dnsTarget.mode === "cloudflare" ? "#reg-cloudflare" : (dnsTarget.mode === "atom" ? "#mp-atom" : "#icon-globe");
        var cue = differs
            ? '<span style="font-size:10px; color:#b45309; font-weight:700; margin-left:6px;" title="The active DNS is managed by a party other than the registrar (premium marketplace that imposes its NS, or Cloudflare)">&#9888; third-party</span>'
            : "";
        return (
            "<div>" +
            '<span class="dh-provider-inline">' +
            '<svg width="16" height="16"><use href="' + sym + '"></use></svg>' +
            "<span>" + escapeHtml(dnsTarget.provider) + "</span>" +
            "</span>" + cue +
            (dnsTarget.nsSummary ? '<div style="font-size:11px; color:var(--dh-text-muted); margin-top:2px;">' + escapeHtml(dnsTarget.nsSummary) + "</div>" : "") +
            "</div>"
        );
    }
    window.getActiveDnsTargetCellHtml = getActiveDnsTargetCellHtml;

    /**
     * Counts the real number of active marketplaces for a domain from portfolio.db (never inventing 6).
     * 6/6 parity: Afternic, SellerHub (Spaceship), Atom, Sedo, Dynadot and
     * Unstoppable Domains - each channel is counted at most once, so the
     * score is always an integer between 0 and 6 (labels render "X / 6").
     */
    function countDomainSyncedMarketplaces(d) {
        if (!d) return 0;
        var count = 0;
        var tokens = {};
        String(d.marketplaces || "").split(",").forEach(function (s) {
            var t = s.trim().toLowerCase();
            if (t) tokens[t] = true;
        });
        // 1. Afternic
        if ((d.afternic_price != null && Number(d.afternic_price) > 0) || tokens["afternic"]) count++;
        // 2. Spaceship SellerHub
        if ((d.sellerhub_price != null && Number(d.sellerhub_price) > 0) || tokens["spaceship"] || tokens["sellerhub"]) count++;
        // 3. Atom
        if ((d.atom_price != null && Number(d.atom_price) > 0) || tokens["atom"]) count++;
        // 4. Sedo
        if ((d.sedo_price != null && Number(d.sedo_price) > 0) || tokens["sedo"]) count++;
        // 5. Dynadot
        if ((d.dynadot_price != null && Number(d.dynadot_price) > 0) || tokens["dynadot"]) count++;
        // 6. Unstoppable Domains (ud_sync mirror / marketplace_listings fallback
        //    / explicit unstoppable_listed flag / "unstoppable" or "ud" token).
        if (d.unstoppable_listed
            || (d.unstoppable_price != null && Number(d.unstoppable_price) > 0)
            || tokens["unstoppable"] || tokens["ud"]) count++;
        return count;
    }
    window.countDomainSyncedMarketplaces = countDomainSyncedMarketplaces;

    function _detectNsLanderProviderClient(d) {
        var nsRaw = String((d && d.current_nameservers) || "").toLowerCase();
        if (!nsRaw) return "";
        var regLow = String((d && d.registrar) || "").trim().toLowerCase();
        var hosts = nsRaw.split(",").map(function (s) { return s.trim().replace(/\.+$/, ""); }).filter(Boolean);
        for (var i = 0; i < hosts.length; i++) {
            var h = hosts[i];
            if (h === "afternic.com" || h.slice(-13) === ".afternic.com" || h === "dan.com" || h.slice(-8) === ".dan.com") return "afternic";
            if (h === "atom.com" || h.slice(-9) === ".atom.com" || h === "squadhelp.com" || h.slice(-14) === ".squadhelp.com") return "atom";
            if (h === "sedoparking.com" || h.slice(-16) === ".sedoparking.com" || h === "sedo.com" || h.slice(-9) === ".sedo.com") return "sedo";
            if (h === "dyna-ns.net" || h.slice(-12) === ".dyna-ns.net") return "dynadot";
            if ((h === "launch1.spaceship.net" || h === "launch2.spaceship.net" || h.slice(-14) === ".spaceship.net") && regLow.indexOf("spaceship") === -1) return "spaceship";
        }
        return "";
    }

    function resolveSalesLanderDisplay(d) {
        if (!d) {
            return { mode: "none", nsProvider: "", label: "None / Live Site", catchallImpacted: false };
        }
        if (window.hasCloudflareNameservers && window.hasCloudflareNameservers(d)) {
            var cfUnlocked = (typeof window.isDomainNsLocked === "function") && !window.isDomainNsLocked(d);
            return {
                mode: "cloudflare",
                nsProvider: "",
                label: cfUnlocked ? "Active Website (Cloudflare - NS Unlocked)" : "Active Website (Cloudflare - NS Locked)",
                catchallImpacted: false
            };
        }
        if (d.lander_active_label && d.lander_delivery_mode) {
            return {
                mode: String(d.lander_delivery_mode),
                nsProvider: String(d.lander_ns_provider || ""),
                label: String(d.lander_active_label),
                catchallImpacted: Boolean(d.catchall_impacted_by_ns)
            };
        }
        var nsMp = _detectNsLanderProviderClient(d);
        if (nsMp) {
            var nsLabels = {
                afternic: "Afternic (NS Lander - Catch-All OFF)",
                atom: "Atom (NS Lander - Catch-All OFF)",
                sedo: "Sedo (NS Lander - Catch-All OFF)",
                spaceship: "Spaceship SellerHub (NS Lander - Catch-All OFF)",
                dynadot: "Dynadot (NS Lander - Catch-All OFF)"
            };
            return {
                mode: "ns_lander",
                nsProvider: nsMp,
                label: nsLabels[nsMp] || (nsMp + " (NS Lander - Catch-All OFF)"),
                catchallImpacted: true
            };
        }
        var lk = String(d.sales_lander || "").trim().toLowerCase();
        var regLow = String(d.registrar || "").trim().toLowerCase();
        if (lk === "afternic") return { mode: "redirect", nsProvider: "", label: "Afternic (301 Redirect - Keep NS)", catchallImpacted: false };
        if (lk === "sedo") return { mode: "redirect", nsProvider: "", label: "Sedo (301 Redirect - Keep NS)", catchallImpacted: false };
        if (lk === "atom") return { mode: "redirect", nsProvider: "", label: "Atom (301 Redirect - Keep NS)", catchallImpacted: false };
        if (lk === "spaceship" || lk === "sellerhub") return { mode: "dns_safe", nsProvider: "", label: "Spaceship SellerHub (DNS A-Records - Keep NS)", catchallImpacted: false };
        if (lk === "sovereign") return { mode: "dns_safe", nsProvider: "", label: "Sovereign Lander (VPS DNS - Keep NS)", catchallImpacted: false };
        if (lk === "dynadot") {
            var dyNative = regLow.indexOf("dynadot") !== -1;
            return {
                mode: dyNative ? "dns_safe" : "redirect",
                nsProvider: "",
                label: dyNative ? "Dynadot (Native Lander - Keep NS)" : "Dynadot (301 Redirect - Keep NS)",
                catchallImpacted: false
            };
        }
        if (lk === "unstoppable") {
            var udNative = regLow.indexOf("unstoppable") !== -1;
            return {
                mode: udNative ? "dns_safe" : "redirect",
                nsProvider: "",
                label: udNative ? "Unstoppable (Listing Page - Keep NS)" : "Unstoppable (301 Redirect - Keep NS)",
                catchallImpacted: false
            };
        }
        return { mode: "none", nsProvider: "", label: "None / Live Site", catchallImpacted: false };
    }
    window.resolveSalesLanderDisplay = resolveSalesLanderDisplay;

    function getMarketplaceCellHtml(d) {
        var lander = String(d.sales_lander || "").toLowerCase();
        var countMps = countDomainSyncedMarketplaces(d);
        var symbol = "#icon-globe";
        var disp = resolveSalesLanderDisplay(d);
        var isCf = (disp.mode === "cloudflare") || window.hasCloudflareNameservers(d);
        var effectiveKey = disp.nsProvider || lander;
        var label = isCf ? "Active Site (Cloudflare)" : (disp.mode === "none" ? (countMps > 0 ? "Syndicated" : "Not Listed") : disp.label);

        if (isCf) {
            symbol = "#reg-cloudflare";
            label = "Active Site (Cloudflare)";
        } else if (effectiveKey === "sovereign") {
            symbol = "#icon-shield";
        } else if (effectiveKey === "unstoppable") {
            symbol = "#reg-unstoppable";
        } else if (effectiveKey === "afternic") {
            symbol = "#mp-afternic";
        } else if (effectiveKey === "atom") {
            symbol = "#mp-atom";
        } else if (effectiveKey === "spaceship" || effectiveKey === "sellerhub") {
            symbol = "#mp-spaceship";
        } else if (effectiveKey === "sedo") {
            symbol = "#mp-sedo";
        } else if (effectiveKey === "dynadot") {
            symbol = "#mp-dynadot";
        }

        var titleHtml;
        if (isCf) {
            titleHtml = '<div style="font-weight:600; font-size:13px; color:var(--dh-text-main);">' + escapeHtml(label) + "</div>";
        } else if (disp.mode === "ns_lander") {
            titleHtml = '<div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><span style="font-weight:600; font-size:12.5px; color:var(--dh-text-main);">' + escapeHtml(label) + '</span><span class="dh-badge dh-badge-amber" data-lander-mode="ns_lander">NS Lander</span></div>';
        } else if (lander === "sovereign") {
            titleHtml = '<div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><span style="font-weight:600; font-size:12.5px; color:var(--dh-text-main);">' + escapeHtml(label) + '</span><span class="dh-badge dh-badge-listed" data-lander-badge="sovereign">Sovereign</span></div>';
        } else if (lander === "unstoppable") {
            titleHtml = '<div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><span style="font-weight:600; font-size:12.5px; color:var(--dh-text-main);">' + escapeHtml(label) + '</span><span class="dh-badge dh-badge-listed" data-lander-badge="unstoppable">Unstoppable</span></div>';
        } else if (disp.mode === "redirect" || disp.mode === "dns_safe") {
            titleHtml = '<div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;"><span style="font-weight:600; font-size:12.5px; color:var(--dh-text-main);">' + escapeHtml(label) + '</span><span class="dh-badge dh-badge-listed" data-lander-mode="keep_ns">Keep NS</span></div>';
        } else {
            titleHtml = '<div style="font-weight:600; font-size:13px; color:var(--dh-text-main);">' + escapeHtml(label) + "</div>";
        }

        return (
            '<div style="display:flex; align-items:center; gap:8px;">' +
            '<svg width="18" height="18"><use href="' + symbol + '"></use></svg>' +
            "<div>" +
            titleHtml +
            '<div style="font-size:11px; color:var(--dh-text-muted);">' + countMps + " / 6 marketplace(s)</div>" +
            "</div>" +
            "</div>"
        );
    }
    window.getMarketplaceCellHtml = getMarketplaceCellHtml;

    /**
     * Unstoppable Domains cell badge for the Portfolio rows - same 4-state
     * semantics as getMarketplaceCellBadgeHtml (domainhub-marketplaces.js),
     * upgraded with the explicit `unstoppable_listed` flag: the badge turns
     * green (Listed) as soon as d.unstoppable_listed is true or
     * d.unstoppable_price > 0, never the empty dash for a listed domain.
     */
    function getUnstoppableCellBadgeHtml(d) {
        var price = Number(d.unstoppable_price || 0);
        var presence = !!(d.mp_sync_presence && d.mp_sync_presence["unstoppable"]);
        var listed = Boolean(d.unstoppable_listed) || presence || price > 0;
        if (!listed) {
            return '<span style="color:var(--dh-text-muted);">-</span>';
        }
        if (price <= 0) {
            return '<span class="dh-badge dh-badge-amber" title="Listed on Unstoppable Domains but no active price in portfolio.db yet">Listed - No Price</span>';
        }
        var bin = Number(d.buy_now_price || 0);
        if (bin > 0 && Math.abs(price - bin) >= 0.5) {
            return '<span class="dh-badge dh-badge-amber" title="Listed on Unstoppable Domains at ' + escapeHtml(formatUsd(price)) + ' while the BIN target is ' + escapeHtml(formatUsd(bin)) + ' (price drift)">' + escapeHtml(formatUsd(price)) + " (Drift)</span>";
        }
        return '<span class="dh-badge dh-badge-listed" title="Listed on Unstoppable Domains at ' + escapeHtml(formatUsd(price)) + '">' + escapeHtml(formatUsd(price)) + "</span>";
    }
    window.getUnstoppableCellBadgeHtml = getUnstoppableCellBadgeHtml;

    function getNsLockControlHtml(d) {
        var dom = d.domain_name || "";
        var locked = window.isDomainNsLocked(d);
        var dnsTarget = window.resolveActiveDnsTarget(d);

        if (locked) {
            return (
                '<div style="display:flex; flex-direction:column; gap:3px; align-items:flex-start;">' +
                '<button type="button" class="dh-badge dh-badge-cf" style="cursor:pointer; border:1px solid #fda4af;" data-domain="' + escapeHtml(dom) + '" onclick="toggleDomainNsLock(this.getAttribute(\'data-domain\'))" title="Click to unlock the NS or allow all records on ' + escapeHtml(dnsTarget.provider) + '">' +
                '<svg width="12" height="12"><use href="#icon-lock"></use></svg>' +
                "<span>NS Locked | Unlock</span>" +
                "</button>" +
                '<span style="font-size:10.5px; color:var(--dh-text-muted);">Keep NS, Push via ' + escapeHtml(dnsTarget.provider) + "</span>" +
                "</div>"
            );
        }

        return (
            '<div style="display:flex; flex-direction:column; gap:3px; align-items:flex-start;">' +
            '<button type="button" class="dh-badge dh-badge-listed" style="cursor:pointer;" data-domain="' + escapeHtml(dom) + '" onclick="toggleDomainNsLock(this.getAttribute(\'data-domain\'))" title="Click to lock the current nameservers while adding the records via ' + escapeHtml(dnsTarget.provider) + '">' +
            "<span>Unlocked | Lock NS</span>" +
            "</button>" +
            '<span style="font-size:10.5px; color:var(--dh-text-muted);">Records via ' + escapeHtml(dnsTarget.provider) + "</span>" +
            "</div>"
        );
    }
    window.getNsLockControlHtml = getNsLockControlHtml;

    // ============================================================
    // PORTFOLIO COLUMN REGISTRY (Sudos-grade configurable columns)
    // Mirrors the Sudos "Columns" chooser: locked core columns +
    // toggleable columns, persisted via /api/settings/ui-preferences
    // with an instant localStorage fallback.
    // ============================================================

    // Runtime visibility state (colKey -> bool), seeded from defaults.
    window.DH_PORTFOLIO_COLUMN_STATE = {};

    function _colIsVisible(colKey) {
        var col = null;
        for (var i = 0; i < DH_PORTFOLIO_COLUMNS.length; i++) {
            if (DH_PORTFOLIO_COLUMNS[i].key === colKey) { col = DH_PORTFOLIO_COLUMNS[i]; break; }
        }
        if (!col) return true; // unknown column: keep visible
        return col.locked || window.DH_PORTFOLIO_COLUMN_STATE[colKey];
    }
    window._colIsVisible = _colIsVisible;

    function getVisibleColumnCount() {
        var n = 0;
        DH_PORTFOLIO_COLUMNS.forEach(function (c) {
            if (_colIsVisible(c.key)) n++;
        });
        return n;
    }
    window.getVisibleColumnCount = getVisibleColumnCount;

    function renderColumnChecklist() {
        var box = document.getElementById("dh-columns-checklist");
        if (!box) return;
        box.innerHTML = DH_PORTFOLIO_COLUMNS.map(function (c) {
            var visible = c.locked || window.DH_PORTFOLIO_COLUMN_STATE[c.key];
            var checked = visible ? "checked" : "";
            var disabled = c.locked ? "disabled" : "";
            var lockHint = c.locked ? ' <span style="font-size:10px; color:var(--dh-text-muted);" title="Always visible">&#9679;</span>' : "";
            return (
                '<label style="display:flex; align-items:center; gap:8px; font-size:12.5px; color:var(--dh-text-main); cursor:' + (c.locked ? "default;" : "pointer;") + '">' +
                '<input type="checkbox" ' + checked + " " + disabled + ' data-col-key="' + escapeHtml(c.key) + '" onchange="togglePortfolioColumn(this.getAttribute(\'data-col-key\'), this.checked)">' +
                "<span>" + escapeHtml(c.label) + lockHint + "</span>" +
                "</label>"
            );
        }).join("");
    }
    window.renderColumnChecklist = renderColumnChecklist;


    function _applyColumnList(list) {
        if (!Array.isArray(list) || !list.length) return;
        DH_PORTFOLIO_COLUMNS.forEach(function (c) {
            if (c.locked) { window.DH_PORTFOLIO_COLUMN_STATE[c.key] = true; return; }
            window.DH_PORTFOLIO_COLUMN_STATE[c.key] = list.indexOf(c.key) !== -1;
        });
    }
    window._applyColumnList = _applyColumnList;

    // The backend /api/settings/ui-preferences only accepts its own Sudos-style
    // column names, so translate our internal data-col keys to/from them.
    // Columns without a backend slot (decision, offers, dns_target, ns_lock,
    // select, actions) stay local-only and keep their current state on load.

    // Stock default returned by the backend when no user layout was ever saved.
    var DH_BACKEND_STOCK_DEFAULT = [
        "domain", "price", "min_offer", "afternic", "sedo", "atom",
        "spaceship", "fruits", "dynadot", "status", "cost", "rtld",
        "dtld", "views", "renew", "layout", "lander", "sale_method",
        "currency", "category", "purchase", "registrar", "exp_date", "reg_date"
    ];

    function _backendListIsStock(cols) {
        if (!Array.isArray(cols) || cols.length !== DH_BACKEND_STOCK_DEFAULT.length) return false;
        return cols.join("|") === DH_BACKEND_STOCK_DEFAULT.join("|");
    }
    window._backendListIsStock = _backendListIsStock;

    function _applyBackendColumnList(backendCols) {
        if (!Array.isArray(backendCols) || !backendCols.length || _backendListIsStock(backendCols)) return;
        var rev = {};
        Object.keys(DH_COL_TO_BACKEND).forEach(function (k) { rev[DH_COL_TO_BACKEND[k]] = k; });
        var internal = [];
        backendCols.forEach(function (bc) {
            var k = rev[bc];
            if (k && internal.indexOf(k) === -1) internal.push(k);
        });
        // Keep the current local state for the columns without a backend slot.
        ["decision", "offers", "dns_target", "ns_lock", "mp_unstoppable"].forEach(function (k) {
            if (window.DH_PORTFOLIO_COLUMN_STATE[k] && internal.indexOf(k) === -1) internal.push(k);
        });
        if (internal.length) _applyColumnList(internal);
    }
    window._applyBackendColumnList = _applyBackendColumnList;


    // ============================================================
    // MARKETPLACE PER-CELL BADGES (Sudos-grade: one column per MP)
    // ============================================================

    function _mpMarketStatus(d) {
        var presence = d.mp_sync_presence || {};
        var keys = ["afternic", "sedo", "atom", "sellerhub", "dynadot", "unstoppable"];
        var priceMap = {
            afternic: d.afternic_price, sedo: d.sedo_price, atom: d.atom_price,
            sellerhub: d.sellerhub_price, dynadot: d.dynadot_price,
            unstoppable: d.unstoppable_price
        };
        var bin = Number(d.buy_now_price || 0);
        var listed = 0, drift = 0, missing = 0;
        keys.forEach(function (k) {
            var p = Number(priceMap[k] || 0);
            // 6/6 parity: the explicit unstoppable_listed flag (ud_sync active
            // row / external marketplace_listings row) also counts as listed.
            var isListed = !!(presence[k] || p > 0 || (k === "unstoppable" && d.unstoppable_listed));
            if (isListed) {
                listed++;
                if (bin > 0 && p > 0 && Math.abs(p - bin) >= 0.5) drift++;
            } else {
                missing++;
            }
        });
        return { listed: listed, drift: drift, missing: missing };
    }
    window._mpMarketStatus = _mpMarketStatus;


    function getFolderCellHtml(d) {
        var f = String(d.folder || "").trim();
        if (!f) return '<span style="color:var(--dh-text-muted);">-</span>';
        return '<span class="dh-badge" style="background:var(--dh-bg-subtle); color:var(--dh-text-main);">' + escapeHtml(f) + "</span>";
    }
    window.getFolderCellHtml = getFolderCellHtml;

    function getCategoryCellHtml(d) {
        var c = String(d.category || "").trim();
        if (!c) return '<span style="color:var(--dh-text-muted);">-</span>';
        return "<span>" + escapeHtml(c) + "</span>";
    }
    window.getCategoryCellHtml = getCategoryCellHtml;

    function getDecisionCellHtml(d) {
        var dec = String(d.jev_decision || "").toUpperCase();
        if (dec === "RENEW") return '<span class="dh-badge dh-badge-listed">RENEW</span>';
        if (dec === "REVIEW") return '<span class="dh-badge dh-badge-amber">REVIEW</span>';
        if (dec === "DROP") return '<span class="dh-badge dh-badge-cf">DROP</span>';
        return '<span style="color:var(--dh-text-muted);">-</span>';
    }
    window.getDecisionCellHtml = getDecisionCellHtml;

    function getCostCellHtml(val) {
        var n = Number(val || 0);
        if (!isFinite(n) || n <= 0) return '<span style="color:var(--dh-text-muted);">-</span>';
        return "<span>" + formatUsd(n) + "</span>";
    }
    window.getCostCellHtml = getCostCellHtml;

    function getRenewalCostCellHtml(d) {
        var n = Number(d.renewal_cost || 0);
        if (!isFinite(n) || n <= 0) return '<span style="color:var(--dh-text-muted);">-</span>';
        return '<span>' + formatUsd(n) + ' <span style="font-size:10.5px; color:var(--dh-text-muted);">/yr</span></span>';
    }
    window.getRenewalCostCellHtml = getRenewalCostCellHtml;

    function getViewsCellHtml(d) {
        var n = Number(d.views_30d || 0);
        if (!isFinite(n) || n <= 0) return '<span style="color:var(--dh-text-muted);">-</span>';
        return '<span style="font-weight:600; color:#d97706;">' + n + "</span>";
    }
    window.getViewsCellHtml = getViewsCellHtml;

    function getOffersCellHtml(d) {
        var n = Number(d.offers_count || 0);
        if (!isFinite(n) || n <= 0) return '<span style="color:var(--dh-text-muted);">-</span>';
        var max = Number(d.max_offer || 0);
        return '<span style="color:#059669; font-weight:700;">' + n + "</span>" +
            (max > 0 ? ' <span style="font-size:10.5px; color:var(--dh-text-muted);">max ' + formatUsd(max) + "</span>" : "");
    }
    window.getOffersCellHtml = getOffersCellHtml;

    window.copyDomainToClipboard = function (dom) {
        var text = String(dom || "");
        if (!text) return;
        var done = function (ok) {
            window.showDhToast(ok ? text + " copied to the clipboard." : "Copy failed - select the text manually.", !ok);
        };
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(function () { done(true); }, function () {
                try {
                    var ta = document.createElement("textarea");
                    ta.value = text;
                    ta.style.position = "fixed";
                    ta.style.opacity = "0";
                    document.body.appendChild(ta);
                    ta.select();
                    done(document.execCommand("copy"));
                    document.body.removeChild(ta);
                } catch (e) { done(false); }
            });
        } else {
            try {
                var ta2 = document.createElement("textarea");
                ta2.value = text;
                ta2.style.position = "fixed";
                ta2.style.opacity = "0";
                document.body.appendChild(ta2);
                ta2.select();
                done(document.execCommand("copy"));
                document.body.removeChild(ta2);
            } catch (e) { done(false); }
        }
    };

    window.applyPortfolioFilters = function () {
        var regEl = document.getElementById("filter-registrar");
        var stEl = document.getElementById("filter-status");
        var ldEl = document.getElementById("filter-lander");
        var fdEl = document.getElementById("filter-folder");
        var tlEl = document.getElementById("filter-tld");
        var msEl = document.getElementById("filter-market-status");
        var sortEl = document.getElementById("sort-portfolio");

        var regFilter = regEl ? regEl.value.toLowerCase() : "";
        var stFilter = stEl ? stEl.value : "";
        var ldFilter = ldEl ? ldEl.value.toLowerCase() : "";
        var fdFilter = fdEl ? fdEl.value : "";
        var tlFilter = tlEl ? tlEl.value.toLowerCase().replace(/^\.+/, "") : "";
        var msFilter = msEl ? msEl.value : "";
        var sortMode = sortEl ? sortEl.value : "domain_asc";
        var q = window.DH_STATE.searchQuery;

        var filtered = window.DH_STATE.domains.filter(function (d) {
            var name = String(d.domain_name || "").toLowerCase();
            var reg = String(d.registrar || "").toLowerCase();
            var ns = String(d.current_nameservers || "").toLowerCase();
            var status = String(d.status || "Actif");
            var isCf = window.hasCloudflareNameservers(d);
            var lander = String(d.sales_lander || "none").toLowerCase();
            // Strict Cloudflare rule: an active Cloudflare website is ALWAYS
            // filtered as "no lander" (sovereign included - the old sovereign
            // exception is removed).
            var effectiveLander = isCf ? "none" : lander;
            var isLocked = window.isDomainNsLocked(d);

            if (q && name.indexOf(q) === -1 && reg.indexOf(q) === -1 && ns.indexOf(q) === -1) {
                return false;
            }
            if (regFilter && reg.indexOf(regFilter) === -1) {
                return false;
            }
            if (fdFilter && String(d.folder || "").trim() !== fdFilter) {
                return false;
            }
            if (tlFilter) {
                var tld = String(d.tld || "").trim().toLowerCase().replace(/^\.+/, "");
                if (!tld) {
                    var parts = name.split(".");
                    tld = parts.length >= 2 ? parts[parts.length - 1].replace(/^\.+/, "") : "";
                }
                if (tld !== tlFilter) return false;
            }
            if (msFilter) {
                var ms = _mpMarketStatus(d);
                // "Listed on All 6 MPs": the 6-channel counter (CSV tokens,
                // live prices, unstoppable_listed flag) must reach exactly 6.
                if (msFilter === "all6" && countDomainSyncedMarketplaces(d) !== 6) return false;
                if (msFilter === "drift" && ms.drift < 1) return false;
                if (msFilter === "missing_any" && ms.missing < 1) return false;
                if (msFilter === "none" && ms.listed > 0) return false;
            }
            if (stFilter === "Actif" && status !== "Actif") return false;
            if (stFilter === "Vendu" && status !== "Vendu") return false;
            if (stFilter === "Cloudflare" && !isCf) return false;
            if (stFilter === "NSLocked" && !isLocked) return false;
            if (stFilter === "Pending" && String(d.catchall_status || "").indexOf("Pending") === -1) return false;
            if (stFilter === "Expiring" || stFilter === "Expiring60" || stFilter === "Expiring7") {
                if (!d.expiration_date) return false;
                var days = (new Date(d.expiration_date) - new Date()) / 86400000;
                var expLimit = stFilter === "Expiring7" ? 7 : (stFilter === "Expiring60" ? 60 : 90);
                if (days > expLimit) return false;
            }
            // Sold domains are out of the lifecycle: excluded from the decision filters.
            if (stFilter === "DecisionDrop" && (d.jev_decision !== "DROP" || status === "Vendu")) return false;
            if (stFilter === "DecisionRenew" && (d.jev_decision !== "RENEW" || status === "Vendu")) return false;
            if (stFilter === "DecisionReview" && (d.jev_decision !== "REVIEW" || status === "Vendu")) return false;
            if (stFilter === "CatchallActive" && !window.isCatchallActive(d)) return false;
            if (stFilter === "CatchallInactive" && window.isCatchallActive(d)) return false;
            if (ldFilter && effectiveLander !== ldFilter) {
                return false;
            }
            return true;
        });

        filtered.sort(function (a, b) {
            if (sortMode === "price_desc") {
                return (Number(b.buy_now_price) || 0) - (Number(a.buy_now_price) || 0);
            }
            if (sortMode === "price_asc") {
                return (Number(a.buy_now_price) || 0) - (Number(b.buy_now_price) || 0);
            }
            if (sortMode === "expiry_asc") {
                return String(a.expiration_date || "9999").localeCompare(String(b.expiration_date || "9999"));
            }
            return String(a.domain_name || "").localeCompare(String(b.domain_name || ""));
        });

        window.DH_STATE.filteredDomains = filtered;
        var badge = document.getElementById("dh-Filtered-Count-Badge");
        if (badge) badge.textContent = filtered.length + " domains";
        renderPortfolioTableRows();
    };

    function renderPortfolioTableRows() {
        var tbody = document.getElementById("dh-portfolio-tbody");
        if (!tbody) return;

        var list = window.DH_STATE.filteredDomains;
        var total = list.length;
        var pageSize = window.DH_STATE.pageSize;
        var maxPage = Math.max(1, Math.ceil(total / pageSize));
        if (window.DH_STATE.currentPage > maxPage) window.DH_STATE.currentPage = maxPage;

        var startIdx = (window.DH_STATE.currentPage - 1) * pageSize;
        var pageItems = list.slice(startIdx, startIdx + pageSize);

        var infoEl = document.getElementById("dh-table-pagination-info");
        if (infoEl) {
            infoEl.textContent = total
                ? "Showing " + (startIdx + 1) + " to " + Math.min(startIdx + pageSize, total) + " of " + total + " domains (portfolio.db)"
                : "No domain found in portfolio.db for this filter.";
        }
        var lblEl = document.getElementById("dh-current-page-label");
        if (lblEl) {
            lblEl.textContent = "Page " + window.DH_STATE.currentPage + " / " + maxPage;
        }

        if (!pageItems.length) {
            // UX-F07 (BATCH-2): explicit empty state when the active filters
            // hide 100% of the rows (0 result) - never a blank table.
            var emptyMsg = total === 0
                ? "No domains match the active filters."
                : "No records found in portfolio.db.";
            tbody.innerHTML = '<tr><td colspan="' + getVisibleColumnCount() + '" style="text-align:center; padding:28px; color:var(--dh-text-muted);">' + emptyMsg + '</td></tr>';
            return;
        }

        var renderMpBadge = typeof window.getMarketplaceCellBadgeHtml === "function"
            ? window.getMarketplaceCellBadgeHtml
            : function () { return '<span style="color:var(--dh-text-muted);">-</span>'; };

        tbody.innerHTML = pageItems.map(function (d) {
            var dom = d.domain_name || "";
            var isCf = window.hasCloudflareNameservers(d);
            var checked = window.DH_STATE.selectedDomains.has(dom) ? "checked" : "";
            var status = d.status || "Actif";
            var rawCatchall = String(d.catchall_status || "").trim();
            // Truth of time: if the DNS has been verified live (purelymail_sync.last_synced_at),
            // the badge shows the reality (emails delivered or not), not just the stored state.
            var pmDns = d.pm_dns || null;
            var pmVerified = !!(pmDns && pmDns.last_synced_at);
            var pmKo = false;
            var pmTitle = "";
            var pmSuffix = "";
            var dispRow = resolveSalesLanderDisplay(d);
            var catchallLabel = rawCatchall || (isCf ? "Cloudflare" : (d.pm_synced ? "Active" : "Not Configured"));
            if (dispRow.catchallImpacted && (rawCatchall === "Disabled" || rawCatchall === "")) {
                catchallLabel = "Disabled (NS Lander)";
                pmTitle = "PurelyMail Catch-All and registrar TXT records are disabled while " + (dispRow.nsProvider || "marketplace") + " nameservers are active. Restore original NS in Actions -> Tab 3 to re-enable.";
            } else if (pmVerified) {
                var pmTs = String(pmDns.last_synced_at || "").replace("T", " ");
                if (pmDns.fully_healthy) {
                    pmTitle = "Catch-All verified on " + pmTs + ": MX/SPF/DKIM/DMARC OK - emails are being delivered.";
                    pmSuffix = " - DNS OK";
                } else if (pmDns.in_purelymail) {
                    pmKo = true;
                    pmTitle = "ATTENTION: the PurelyMail rule exists but the DNS is NOT verified on the current zone (verified on " + pmTs + ") - emails are NOT being delivered. Open the Inspection popup (Live Verification) for details.";
                    catchallLabel = (rawCatchall || "Active") + " - DNS KO";
                    pmSuffix = " - " + pmTs.slice(5, 16);
                } else {
                    catchallLabel = "Missing (verified)";
                    pmTitle = "The domain is no longer present in the PurelyMail account (verified on " + pmTs + ").";
                    pmSuffix = " - " + pmTs.slice(5, 16);
                }
            } else if (rawCatchall === "Active") {
                pmTitle = "PurelyMail rule stored in portfolio.db - DNS not yet verified live (next daily sync or 'Verify Live' in the Inspection popup).";
                pmSuffix = " - not verified";
            }

            var statusBadge = '<span class="dh-badge dh-badge-listed"><span class="dh-badge-dot"></span>Listed</span>';
            if (status === "Vendu") {
                statusBadge = '<span class="dh-badge dh-badge-amber">Sold</span>';
            } else if (catchallLabel.indexOf("Pending") !== -1) {
                statusBadge = '<span class="dh-badge dh-badge-pending"><span class="dh-badge-dot"></span>Pending</span>';
            }

            var cfTag = isCf
                ? '<span class="dh-badge dh-badge-amber" style="padding:2px 6px; font-size:10px;" title="Cloudflare nameservers detected in portfolio.db">CF NS</span>'
                : "";

            var offerLine = Number(d.offers_count) > 0
                ? '<div style="font-size:10.5px; color:#059669; font-weight:700;">' + d.offers_count + " offer(s) | Max: " + formatUsd(d.max_offer) + "</div>"
                : "";
            var viewsLine = Number(d.views_30d) > 0
                ? '<span style="font-size:10.5px; color:#d97706; font-weight:600;"> | ' + d.views_30d + " 30d views</span>"
                : "";
            var priceHtml =
                '<div style="font-weight:700; color:var(--dh-text-main);">' + formatUsd(d.buy_now_price || d.target_price) + viewsLine + "</div>" +
                '<div style="font-size:11px; color:var(--dh-text-muted);">Floor: ' + formatUsd(d.floor_price) + " | Min: " + formatUsd(d.min_offer) + "</div>" +
                offerLine;

            var expDate = d.expiration_date ? escapeHtml(d.expiration_date) : "-";
            var arStatus = (d.auto_renew === 0 || d.auto_renew === false) ? "Auto-Renew OFF" : "Auto-Renew ON";
            var pmColor = pmKo || catchallLabel === "Disabled (NS Lander)" ? "#b45309" : ((catchallLabel.indexOf("Active") === 0 || d.pm_synced) ? "#059669" : "#64748b");
            var pmBadge =
                '<span title="' + escapeHtml(pmTitle) + '" style="font-size:11px; color:' + pmColor + '; font-weight:600; cursor:default;">PM: ' +
                escapeHtml(catchallLabel) +
                (pmSuffix ? '<span style="font-weight:500; color:var(--dh-text-muted);">' + escapeHtml(pmSuffix) + "</span>" : "") +
                "</span>" +
                '<div style="font-size:10px; color:var(--dh-text-muted);">' + escapeHtml(arStatus) + "</div>";

            var displayName = d.display_name ? String(d.display_name).trim() : "";
            var casingDiffers = !!(displayName && displayName.toLowerCase() !== dom);
            var copyBtn =
                ' <button type="button" class="dh-row-btn" style="padding:2px 6px; font-size:11px; line-height:1;" title="Copy the domain name to the clipboard" data-copy-domain="' + escapeHtml(dom) + '" onclick="copyDomainToClipboard(this.getAttribute(\'data-copy-domain\'))">&#10697;</button>';

            return (
                '<tr data-domain="' + escapeHtml(dom) + '">' +
                '<td data-col="select"><input type="checkbox" ' + checked + ' aria-label="Select ' + escapeHtml(dom) + '" data-domain="' + escapeHtml(dom) + '" onchange="toggleSelectDomain(this.getAttribute(\'data-domain\'), this.checked)"></td>' +
                '<td data-col="domain">' +
                '<div class="dh-domain-cell">' +
                '<a href="#inspect" class="dh-domain-name" data-domain="' + escapeHtml(dom) + '" onclick="event.preventDefault(); openDomainInspectModal(this.getAttribute(\'data-domain\'))">' + escapeHtml(displayName || dom) + "</a>" +
                (casingDiffers ? '<div style="font-size:10.5px; color:var(--dh-text-muted); font-family:monospace;">' + escapeHtml(dom) + "</div>" : "") +
                cfTag +
                copyBtn +
                "</div>" +
                "</td>" +
                '<td data-col="status">' + statusBadge + "</td>" +
                '<td data-col="folder">' + getFolderCellHtml(d) + "</td>" +
                '<td data-col="category">' + getCategoryCellHtml(d) + "</td>" +
                '<td data-col="decision">' + getDecisionCellHtml(d) + "</td>" +
                '<td data-col="lander">' + getMarketplaceCellHtml(d) + "</td>" +
                '<td data-col="prices">' + priceHtml + "</td>" +
                '<td data-col="mp_afternic">' + renderMpBadge(d, "mp_afternic") + "</td>" +
                '<td data-col="mp_sedo">' + renderMpBadge(d, "mp_sedo") + "</td>" +
                '<td data-col="mp_atom">' + renderMpBadge(d, "mp_atom") + "</td>" +
                '<td data-col="mp_spaceship">' + renderMpBadge(d, "mp_spaceship") + "</td>" +
                '<td data-col="mp_dynadot">' + renderMpBadge(d, "mp_dynadot") + "</td>" +
                '<td data-col="mp_unstoppable">' + getUnstoppableCellBadgeHtml(d) + "</td>" +
                '<td data-col="purchase_cost">' + getCostCellHtml(d.purchase_cost) + "</td>" +
                '<td data-col="renewal_cost">' + getRenewalCostCellHtml(d) + "</td>" +
                '<td data-col="views_30d">' + getViewsCellHtml(d) + "</td>" +
                '<td data-col="offers">' + getOffersCellHtml(d) + "</td>" +
                '<td data-col="registrar">' + getRegistrarCellHtml(d) + "</td>" +
                '<td data-col="dns_target">' + getActiveDnsTargetCellHtml(d) + "</td>" +
                '<td data-col="ns_lock">' + getNsLockControlHtml(d) + "</td>" +
                '<td data-col="expiry_pm">' +
                '<div style="font-weight:500; font-size:12.5px;">' + expDate + "</div>" +
                pmBadge +
                "</td>" +
                '<td data-col="actions" style="text-align:right;">' +
                '<div class="dh-action-btn-group">' +
                '<button type="button" class="dh-row-btn" title="Inspect, Prices &amp; DNS on Active NS" data-domain="' + escapeHtml(dom) + '" onclick="openDomainInspectModal(this.getAttribute(\'data-domain\'))">' +
                '<svg width="15" height="15"><use href="#icon-eye"></use></svg>' +
                "</button>" +
                '<button type="button" class="dh-row-btn" title="Actions (Add Record on Current NS, Omni-List, Lander, Checkout)" data-domain="' + escapeHtml(dom) + '" onclick="openDomainActionsModal(this.getAttribute(\'data-domain\'))">' +
                '<svg width="15" height="15"><use href="#icon-dots"></use></svg>' +
                "</button>" +
                "</div>" +
                "</td>" +
                "</tr>"
            );
        }).join("");
        // Re-apply the configured column visibility to the freshly rendered cells.
        if (typeof window.applyColumnVisibility === "function") {
            window.applyColumnVisibility();
        }
    }
    window.renderPortfolioTableRows = renderPortfolioTableRows;


    function updateBulkBar() {
        var bar = document.getElementById("dh-bulk-bar");
        var cnt = document.getElementById("dh-bulk-selected-count");
        var n = window.DH_STATE.selectedDomains.size;
        if (cnt) cnt.textContent = n;
        if (bar) bar.style.display = n > 0 ? "flex" : "none";
    }
    window.updateBulkBar = updateBulkBar;

    // ============================================================
    // BULK ACTIONS MODAL (8 backend actions via POST /api/bulk_action)
    // ============================================================


    function _showBulkParamPanel(name) {
        var panels = ["folder", "category", "decision", "cap", "prices", "delete", "info"];
        panels.forEach(function (p) {
            var el = document.getElementById("bulk-param-" + p);
            if (el) el.style.display = p === name ? "block" : "none";
        });
    }
    window._showBulkParamPanel = _showBulkParamPanel;


    window.loadPortfolioFromDb = function (opts) {
        // Light boot: the server already injected the portfolio into the
        // page (window.INITIAL_DOMAINS, DB query executed when rendering /):
        // do NOT re-run fetch("/api/domains") at boot. Post-mutation calls
        // (without opts) always re-fetch to reload the state.
        if (opts && opts.fromBoot && Array.isArray(window.INITIAL_DOMAINS) && window.INITIAL_DOMAINS.length > 0) {
            hydratePortfolioState(
                window.INITIAL_DOMAINS,
                window.INITIAL_SYNC_COUNTS || {},
                window.INITIAL_ALERTS || []
            );
            loadRecentAuditActivity({ fromBoot: true });
            // Badge hydration: Deleted & Dropped archive counter (cheap
            // counts-only fetch) so the sub-tab badge is not stuck at "0".
            if (typeof window.loadArchiveBadgeCounts === "function") window.loadArchiveBadgeCounts();
            // ALN-1: recover any background alignment still running on the
            // server (the common case: the user refreshed the page while it
            // was working). Must run on boot, not only on post-mutation loads.
            if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs();
            return;
        }

        if (Array.isArray(window.INITIAL_DOMAINS) && window.INITIAL_DOMAINS.length > 0) {
            hydratePortfolioState(
                window.INITIAL_DOMAINS,
                window.INITIAL_SYNC_COUNTS || {},
                window.INITIAL_ALERTS || []
            );
        }

        fetch("/api/domains", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return;
                var list = Array.isArray(data) ? data : (data.domains || data.items || []);
                hydratePortfolioState(
                    list,
                    data.sync_counts || window.INITIAL_SYNC_COUNTS || {},
                    data.alerts || window.INITIAL_ALERTS || []
                );
            })
            .catch(function () {});

        loadRecentAuditActivity();
        // Badge hydration: Deleted & Dropped archive counter, re-synced
        // after every post-mutation portfolio reload.
        if (typeof window.loadArchiveBadgeCounts === "function") window.loadArchiveBadgeCounts();
        // ALN-1: a page reload must never lose the tracking of an accepted
        // background operation - recover any running alignment job from the
        // server (cheap read-only call, no-op when nothing is running).
        if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs();
    };

    function hydratePortfolioState(domains, syncCounts, alerts) {
        window.DH_STATE.domains = domains || [];
        window.DH_STATE.syncCounts = syncCounts || {};
        window.DH_STATE.alerts = Array.isArray(alerts) ? alerts : [];
        populateRegistrarFilterFromDb(window.DH_STATE.domains);
        populatePortfolioExtraFilters(window.DH_STATE.domains);
        // "Expiring <= 7 Days" sub-view badge, kept up to date on hydration.
        if (typeof window.updateExpiringSoonBadge === "function") window.updateExpiringSoonBadge();

        var active = window.DH_STATE.domains.filter(function (d) { return (d.status || "Actif") === "Actif"; });
        var totalBin = 0;
        var totalFloor = 0;
        var pmActive = 0;
        var nsLockedCount = 0;
        var totalViews30d = 0;
        var totalLeads30d = 0;

        active.forEach(function (d) {
            totalBin += Number(d.buy_now_price || d.target_price || 0);
            totalFloor += Number(d.floor_price || 0);
            totalViews30d += Number(d.views_30d || 0);
            totalLeads30d += Number(d.leads_30d || 0);
            var caLow = String(d.catchall_status || "").toLowerCase();
            if (caLow !== "disabled" && !d.catchall_impacted_by_ns && (caLow === "active" || d.pm_synced)) {
                pmActive++;
            }
            if (window.isDomainNsLocked(d)) {
                nsLockedCount++;
            }
        });

        if (syncCounts && syncCounts.purelymail && syncCounts.purelymail > pmActive) {
            pmActive = Number(syncCounts.purelymail);
        }

        var avgPrice = active.length ? Math.round(totalBin / active.length) : 0;

        var setTxt = function (id, val) {
            var el = document.getElementById(id);
            if (el) el.textContent = val;
        };

        setTxt("kpi-total-domains", window.DH_STATE.domains.length);
        setTxt("sb-count-domains", window.DH_STATE.domains.length);
        setTxt("kpi-active-ratio", active.length + " Active");
        setTxt("kpi-total-value", formatUsd(totalBin));
        setTxt("kpi-floor-total", "Floor: " + formatUsd(totalFloor));
        setTxt("kpi-avg-price", "Avg BIN: " + formatUsd(avgPrice));
        setTxt("kpi-for-sale", active.length);
        setTxt("kpi-nslock-sub", nsLockedCount + " domain(s) with locked NS");
        setTxt("kpi-views-30d", totalViews30d.toLocaleString("en-US"));
        setTxt("kpi-catchall-ratio", pmActive + " PM Active");
        setTxt("kpi-leads-sub", totalLeads30d + " Afternic leads (30d) | PurelyMail");

        renderNotificationsDropdownAndCenter(window.DH_STATE.alerts);

        if (typeof window.renderKpiSparklines === "function") {
            window.renderKpiSparklines({
                totalDomains: window.DH_STATE.domains.length,
                forSaleCount: active.length
            });
        }
        if (typeof window.renderMarketplacePerformanceChart === "function") {
            window.renderMarketplacePerformanceChart(window.DH_STATE.syncCounts);
        }
        if (typeof window.renderMarketplaceMirrorTable === "function") {
            window.renderMarketplaceMirrorTable();
        }

        window.applyPortfolioFilters();
    }
    window.hydratePortfolioState = hydratePortfolioState;

    /**
     * Dynamically feeds the header notification bell and the Notifications view from portfolio.db
     * (tables expiry_alerts, offers, assistant_actions)
     */

    function dhAlertRelTime(refTs) {
        if (!refTs) return "";
        var t = new Date(String(refTs).replace(" ", "T"));
        if (isNaN(t.getTime())) return String(refTs).slice(0, 16).replace("T", " ");
        var diff = (Date.now() - t.getTime()) / 1000;
        if (diff < 60) return "just now";
        if (diff < 3600) return Math.floor(diff / 60) + " min ago";
        if (diff < 86400) return Math.floor(diff / 3600) + " h ago";
        if (diff < 86400 * 7) return Math.floor(diff / 86400) + " d ago";
        return String(refTs).slice(0, 10);
    }
    window.dhAlertRelTime = dhAlertRelTime;

    /**
     * Dynamic Alerts Center: fetches alerts newer than the last visit
     * to the center (watermark on the portfolio.db side), renders, then mark-seen ->
     * the page will show 0 notifications on the next visit until new alerts arrive.
     */


    function loadRecentAuditActivity(opts) {
        // Light boot: the page already rendered the 12 latest logs
        // injected by the server (window.INITIAL_AUDIT_LOGS): no fetch
        // /api/audit-logs at boot. Re-calls (post-mutation) do fetch.
        if (opts && opts.fromBoot) {
            renderRecentActivityFeed(Array.isArray(window.INITIAL_AUDIT_LOGS) ? window.INITIAL_AUDIT_LOGS : []);
            return;
        }
        fetch("/api/audit-logs?limit=6", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                var logs = (data && (data.logs || data.items || data)) || window.INITIAL_AUDIT_LOGS || [];
                renderRecentActivityFeed(Array.isArray(logs) ? logs : []);
            })
            .catch(function () {
                renderRecentActivityFeed(window.INITIAL_AUDIT_LOGS || []);
            });
    }
    window.loadRecentAuditActivity = loadRecentAuditActivity;

    function renderRecentActivityFeed(logs) {
        var box = document.getElementById("dh-recent-activity-list");
        if (!box) return;

        if (!logs || !logs.length) {
            box.innerHTML = '<div style="font-size:12.5px; color:var(--dh-text-muted);">No entry in dns_audit_logs (portfolio.db).</div>';
            return;
        }

        box.innerHTML = logs.slice(0, 5).map(function (l) {
            var st = String(l.status || "SUCCESS").toUpperCase();
            var cls = st === "ERROR" ? "error" : (st === "INFO" ? "info" : "");
            var badgeCls = st === "ERROR" ? "dh-badge-cf" : "dh-badge-listed";
            return (
                '<div class="dh-activity-item ' + cls + '">' +
                "<div>" +
                '<div class="dh-activity-title">' + escapeHtml(l.domain_name || l.domain || "Portfolio") + " : " + escapeHtml(l.action_type || l.action || "Sync") + "</div>" +
                '<div class="dh-activity-time">' + escapeHtml(l.provider || "System") + " | " + escapeHtml(String(l.timestamp || "").slice(0, 16)) + "</div>" +
                "</div>" +
                '<span class="dh-badge ' + badgeCls + '" style="font-size:10.5px; padding:2px 8px;">' + escapeHtml(st) + "</span>" +
                "</div>"
            );
        }).join("");
    }
    window.renderRecentActivityFeed = renderRecentActivityFeed;


    /**
     * Polls an async job (GET /api/jobs/<id>) until completion.
     * onDone(result) / onError(message). timeoutMs = maximum wait.
     */
    /**
     * AUDIT-UX (2026-11-28): global session-expiry handler. The base.html
     * fetch wrapper calls this exactly once when any API answer is 401:
     * a plain-English notice, then a redirect to the login page (keeping
     * the current path so the user comes back where they were).
     */
    window._dhSessionExpired = function () {
        if (window._dhSessionExpiredActive) return;
        window._dhSessionExpiredActive = true;
        window.showDhToast("Your session has expired. Please log in again to continue.", true);
        var next = encodeURIComponent(window.location.pathname + window.location.search);
        window.setTimeout(function () {
            window.location.href = "/login?next=" + next;
        }, 2500);
    };

    /**
     * AUDIT-UX: plain-English rendering of an HTTP status code. The user
     * never sees raw codes (P3: no uncertainty); the server's own message
     * is always preferred when present (callers pass it first).
     */
    window._dhPlainHttp = function (code) {
        var m = {
            400: "The request was incomplete or invalid. Check the fields and try again.",
            401: "Your session has expired. Please log in again.",
            403: "This action is not allowed.",
            404: "The item could not be found - it may have been deleted.",
            409: "This operation is already in progress.",
            422: "The server rejected the data. Check the values and try again.",
            429: "Too many operations are running at the same time. Wait a moment and try again.",
            500: "The server hit an unexpected problem. Your data is safe - try again.",
            502: "The upstream service could not be reached. Try again in a moment.",
            503: "The service is temporarily unavailable. Try again in a moment."
        };
        return m[code] || "The request could not be completed. Try again, and if it keeps happening, contact support.";
    };

    /**
     * AUDIT-UX: one-flight guard for external-write buttons that are
     * called from inline onclick without the button element. A second
     * click while the first request is in flight is refused with a
     * plain-English notice - never a duplicate external call.
     */
    window._dhSingleFlightState = window._dhSingleFlightState || {};
    window._dhSingleFlight = function (key, msg) {
        if (window._dhSingleFlightState[key]) {
            window.showDhToast(msg || "An operation is already in progress. Wait for it to finish.", true);
            return false;
        }
        window._dhSingleFlightState[key] = true;
        return true;
    };
    window._dhSingleFlightDone = function (key) {
        delete window._dhSingleFlightState[key];
    };

    window._dhInFlight = window._dhInFlight || {};
    window._dhLocalOps = window._dhLocalOps || {};

    /**
     * Central single-flight wrapper for async CRM actions and long jobs.
     * Prevents duplicate sends, locks trigger buttons with .dh-btn-loading
     * + aria-busy="true", reveals #dh-op-pill after ~450ms for slow calls,
     * and always cleans up in finally-equivalent continuation.
     */
    window._dhRunAction = function (key, fn, opts) {
        var o = opts || {};
        var label = o.label || String(key || "Operation");
        var domain = o.domain || null;
        var slowMs = (typeof o.slowMs === "number") ? o.slowMs : 450;
        var btn = o.btn || null;
        if (!btn) {
            try {
                var ev = window.event;
                var ct = ev && (ev.currentTarget || ev.target);
                if (ct && ct.nodeType === 1 && (ct.tagName === "BUTTON" || ct.tagName === "INPUT" || ct.tagName === "A")) {
                    btn = ct;
                }
            } catch (_) {}
        }

        if (window._dhInFlight[key]) {
            if (typeof window.showDhToast === "function") {
                window.showDhToast("Already running in background: " + label, false, { tone: "info" });
            }
            if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
            if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs(domain || undefined);
            return Promise.resolve({ skipped: true, duplicate: true });
        }

        window._dhInFlight[key] = { label: label, domain: domain, startedAt: Date.now() };
        var prevDisabled = false;
        var prevHtml = null;
        var prevAriaBusy = null;
        if (btn) {
            prevDisabled = !!btn.disabled;
            prevHtml = btn.innerHTML;
            prevAriaBusy = btn.getAttribute ? btn.getAttribute("aria-busy") : null;
            btn.disabled = true;
            if (btn.setAttribute) btn.setAttribute("aria-busy", "true");
            if (btn.classList) btn.classList.add("dh-btn-loading");
            if (o.busyLabel) btn.textContent = o.busyLabel;
        }

        var slowTimer = null;
        if (o.showPill !== false && typeof setTimeout === "function") {
            slowTimer = setTimeout(function () {
                if (!window._dhInFlight[key]) return;
                window._dhLocalOps[key] = { label: label, domain: domain, startedAt: Date.now() };
                if (typeof window._dhRenderOpPill === "function") {
                    window._dhRenderOpPill();
                } else if (typeof document !== "undefined" && document.getElementById) {
                    var wrap = document.getElementById("dh-op-pill");
                    if (wrap) {
                        wrap.className = "dh-op-pill";
                        wrap.innerHTML = '<span class="dh-op-pill-dot"></span><span>' + escapeHtml(label) + (domain ? " \u2014 " + escapeHtml(domain) : "") + " \u00b7 in progress</span>";
                        wrap.style.display = "flex";
                    }
                }
            }, slowMs);
        }

        var cleaned = false;
        function cleanup() {
            if (cleaned) return;
            cleaned = true;
            if (slowTimer !== null && typeof clearTimeout === "function") clearTimeout(slowTimer);
            delete window._dhInFlight[key];
            delete window._dhLocalOps[key];
            if (btn) {
                btn.disabled = prevDisabled;
                if (btn.setAttribute && btn.removeAttribute) {
                    if (prevAriaBusy === null) btn.removeAttribute("aria-busy");
                    else btn.setAttribute("aria-busy", prevAriaBusy);
                }
                if (btn.classList) btn.classList.remove("dh-btn-loading");
                if (o.busyLabel && prevHtml !== null) btn.innerHTML = prevHtml;
            }
            if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
        }

        var res;
        try {
            res = fn();
        } catch (syncErr) {
            cleanup();
            return Promise.reject(syncErr);
        }

        return Promise.resolve(res).then(function (val) {
            cleanup();
            if (val && (val.status === 409 || val.code === 409 || val.error === "duplicate_job") && !val._dh409Handled) {
                if (typeof window.showDhToast === "function") {
                    window.showDhToast("Already running in background: " + label, false, { tone: "info" });
                }
                if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
                if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs(domain || undefined);
            }
            return val;
        }, function (err) {
            cleanup();
            return Promise.reject(err);
        });
    };

    /**
     * AUDIT-UX (P7): the Operation Center registry for every server-side
     * job that is NOT an alignment (sync_all, fix_price_drift,
     * omni_bulk_list, watchlist_check, lander_set_bulk). pollJob is the
     * single choke point: it registers the job on start, removes it on
     * every terminal path, and the pill renders whatever is running -
     * real states only, never simulated progress.
     */
    window._dhOpJobs = window._dhOpJobs || {};
    window._dhJobTypeLabel = function (jobType) {
        var labels = {
            sync_all: "Master Sync",
            fix_price_drift: "Price Drift Fix",
            omni_bulk_list: "Bulk Marketplace Listing",
            watchlist_check: "Watchlist Check",
            lander_set_bulk: "Bulk Lander Update",
            lander_set: "Switch Sales Lander",
            omni_alignment: "Marketplace Alignment",
            restore_realign: "Restore & Re-Align"
        };
        return labels[jobType] || jobType || "Operation";
    };

    window.pollJob = function (jobId, onDone, onError, opts) {
        var o = opts || {};
        var interval = o.intervalMs || 1500;
        var timeout = o.timeoutMs || 1200000;
        var t0 = Date.now();
        // P7: track every job in the Operation Center (honest state, real
        // progress only when the server provides it).
        window._dhOpJobs[jobId] = {
            label: o.label || "Operation",
            domain: o.domain || null,
            startedAt: Date.now()
        };
        if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
        // BATCH-4: every terminal path records the finished operation in the
        // persistent Operation Center history (the final pill state stays
        // visible until dismissed). _dhRecordOpHistory lives in modals.js -
        // defensive call so core.js loads first.
        var record = function (outcome, summary) {
            if (typeof window._dhRecordOpHistory === "function") {
                window._dhRecordOpHistory(jobId, outcome, summary, {
                    label: o.label || "Operation",
                    domain: o.domain || null
                });
            }
        };
        var stop = function () {
            window.clearInterval(timer);
            delete window._dhOpJobs[jobId];
            if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
        };
        var timer = window.setInterval(function () {
            if (Date.now() - t0 > timeout) {
                record("error", "The operation took longer than expected and stopped. Check the results in the table - your data is safe.");
                stop();
                if (onError) onError("The operation took longer than expected and stopped. Check the results in the table - your data is safe.");
                return;
            }
            fetch("/api/jobs/" + jobId, { headers: { Accept: "application/json" } })
                .then(function (r) {
                    if (r.status === 401) {
                        // Session expired: base.html already notified + is
                        // redirecting. Stop silently, never "Unknown job."
                        stop();
                        return null;
                    }
                    if (r.status === 404) {
                        // The server no longer has this job (e.g. a restart
                        // cleared the in-memory store). Honest state.
                        record("error", "The server no longer reports this operation (it may have restarted). Check the results in the table - re-running is safe if needed.");
                        stop();
                        if (onError) onError("The server no longer reports this operation (it may have restarted). Check the results in the table - re-running is safe if needed.");
                        return null;
                    }
                    return r.json();
                })
                .then(function (j) {
                    if (j === null) return;
                    if (!j || !j.success) {
                        record("error", "Unknown job.");
                        stop();
                        if (onError) onError("Unknown job.");
                        return;
                    }
                    if (j.status === "running") return;
                    // BATCH-4: authoritative outcome from the server
                    // (running / success / partial / error), never invented.
                    if (j.status === "done") {
                        record(j.outcome || "success", j.outcome_summary || "Operation completed successfully.");
                        stop();
                        if (onDone) onDone(j.result || {});
                    } else {
                        record(j.outcome || "error", j.outcome_summary || j.error || "The operation failed. Your data is safe - you can retry it.");
                        stop();
                        if (onError) onError(j.error || "The operation failed. Your data is safe - you can retry it.");
                    }
                })
                .catch(function (e) {
                    record("error", "Network error while tracking the operation: " + e);
                    stop();
                    if (onError) onError("Network error: " + e);
                });
        }, interval);
    };


    /**
     * P2 (2026-11-27): shared UX for a REJECTED job submission (HTTP 409/429).
     * The server never starts a second identical job: 409 duplicate_job means an
     * identical operation is already running/queued, 429 queue_full means the
     * active-job cap is reached. This renders a clear, non-alarming notification
     * (never the raw error code) and - for a duplicate - hands the existing job
     * id to onExistingJob so the caller TRACKS it instead of resubmitting.
     * Returns true when the response was such a rejection (caller must stop),
     * false otherwise (caller proceeds with normal success/error handling).
     */
    window.handleJobRejected = function (res, onExistingJob) {
        if (!res || res.success) return false;
        if (res.error === "duplicate_job" || res.status === 409 || res._httpStatus === 409) {
            res._dh409Handled = true;
            var label = typeof window._dhJobTypeLabel === "function"
                ? window._dhJobTypeLabel(res.existing_job_type || res.label || "operation")
                : (res.existing_job_type || res.label || "operation");
            window.showDhToast(
                "Already running in background: " + label,
                false,
                { tone: "info" }
            );
            if (typeof window._dhRenderOpPill === "function") window._dhRenderOpPill();
            if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs(res.domain || undefined);
            if (res.existing_job_id && typeof onExistingJob === "function") {
                onExistingJob(res.existing_job_id);
            }
            return true;
        }
        if (res.error === "queue_full") {
            window.showDhToast(
                res.message ||
                "Too many operations are already in progress. Wait for one to finish and try again.",
                true
            );
            return true;
        }
        return false;
    };


    /**
     * Test and quick sync helpers from the Marketplaces tab
     */


    /**
     * =========================================================================
     * PURELYMAIL CATCH-ALL WEBMAIL ENGINE & DEAL DESK (IMAP / SMTP SSL + PORTFOLIO.DB)
     * =========================================================================
     */
    window.INBOX_CURRENT_DETAIL = null;


    // ============ DOMAINS SUB-VIEWS : PORTFOLIO / DELETED & DROPPED ARCHIVE (Phase 3B-2) ============


    // ============ MARKETPLACE HUBS + FIX PRICE DRIFT + WATCHLIST (Phase 4B) ============


    // ---- Fix Price Drift (Align All to CRM): one click on the filtered list ----


    // ---- Watchlist / Listing Monitor (Sudos-style: Domain + Budget + Reason) ----


    // ============ DEAL DESK (Phase 5B: leads, offers, sales & transfer, LTO, comps) ============

    /**
     * Phase 8B: sub-tabs of the Alerts/Snapshots panel (view-automations)
     */

    /**
     * Phase 8B: loads the alert channel configuration (masked URLs)
     */

    /**
     * Phase 8B: saves the channels (only filled fields are sent)
     */

    /**
     * Phase 8B: removes a webhook (sends an empty string -> channel disabled)
     */

    /**
     * Phase 8B: sends a test alert on a specific channel
     */

    /**
     * Phase 8B: renders the snapshot list (+ delta vs previous)
     */

    /**
     * Phase 8B: manual snapshot
     */

    /**
     * Phase 8B: weekly report preview (without broadcast)
     */

    /**
     * Phase 8B: sends the weekly report on the active channels
     */

    /* ==================== DUAL SYNCHRONIZED TOP HORIZONTAL SCROLLBARS ====================
       For every wide table, a slim scrollbar is rendered just above its scroll
       container so the right edge stays reachable while reading the first rows.
       The top bar is a pure scroll proxy: it carries no content (1px inner),
       it is shown only when the container actually overflows, and its
       scrollLeft is mirrored to/from the real container (>= 1px tolerance to
       absorb DPI zoom rounding without ping-pong loops). Inserting the bar
       BEFORE the container (outside it) keeps `position: sticky` theads and
       the 520px/540px max-height viewports intact. */

    var _dhDualScrollWraps = [];
    var _dhDualScrollScheduled = false;
    var _dhDualScrollGlobalsBound = false;

    function _dhScheduleDualScrollSync() {
        // Debounced so burst mutations (row render, tab switch, resize) cost
        // a single pass; the callback runs after the browser reflow.
        if (_dhDualScrollScheduled) return;
        _dhDualScrollScheduled = true;
        setTimeout(function () {
            _dhDualScrollScheduled = false;
            window.syncDualTableScrollbars(document);
        }, 60);
    }

    function _dhCollectDualScrollTargets(root) {
        var scope = root && root.querySelectorAll ? root : document;
        var wraps = [];
        var tables = scope.querySelectorAll("table");
        for (var i = 0; i < tables.length; i++) {
            var tbl = tables[i];
            var wrap = tbl.closest(
                ".dh-table-wrap, .dh-comb-table-viewport, [style*='overflow-x:auto'], " +
                "[style*='overflow-x: auto'], [style*='overflow:auto'], [style*='overflow: auto']"
            );
            if (!wrap || !wrap.parentNode) continue;
            if (wrap.classList.contains("dh-txt-wrap")) continue;       // overflow-x: hidden by design
            if (wrap.classList.contains("dh-table-scroll-top")) continue; // never wrap a proxy bar
            if (wrap.hasAttribute("data-no-top-scroll")) continue;      // explicit opt-out
            if (wraps.indexOf(wrap) === -1) wraps.push(wrap);           // dedupe
        }
        return wraps;
    }

    function _dhSyncOneDualScroll(wrap) {
        var topBar = wrap.__dhTopScrollBar;
        var inner = wrap.__dhTopScrollInner;
        if (!topBar || !inner) return;
        var cw = wrap.clientWidth || 0;
        var sw = wrap.scrollWidth || 0;
        if (cw > 0 && sw > cw + 2) {
            var w = sw + "px";
            if (inner.style.width !== w) inner.style.width = w;         // only write on change
            if (topBar.style.display !== "block") topBar.style.display = "block";
            if (Math.abs(topBar.scrollLeft - wrap.scrollLeft) >= 1) {
                topBar.scrollLeft = wrap.scrollLeft;
            }
        } else if (topBar.style.display !== "none") {
            topBar.style.display = "none";                              // hidden / no overflow
        }
    }

    function _dhBindDualScrollContainer(wrap) {
        if (wrap.__dhDualScrollBound) return;                           // idempotent
        var topBar = document.createElement("div");
        topBar.className = "dh-table-scroll-top";
        topBar.setAttribute("aria-hidden", "true");
        topBar.setAttribute("data-dh-top-scroll", "1");
        var inner = document.createElement("div");
        inner.className = "dh-table-scroll-top-inner";
        topBar.appendChild(inner);
        wrap.parentNode.insertBefore(topBar, wrap);                     // outside, just before

        // Bidirectional mirror with a >= 1px tolerance: assigning scrollLeft
        // fires the other side's event, but the gap is then 0, so no loop.
        topBar.addEventListener("scroll", function () {
            if (Math.abs(wrap.scrollLeft - topBar.scrollLeft) >= 1) {
                wrap.scrollLeft = topBar.scrollLeft;
            }
        });
        wrap.addEventListener("scroll", function () {
            if (Math.abs(topBar.scrollLeft - wrap.scrollLeft) >= 1) {
                topBar.scrollLeft = wrap.scrollLeft;
            }
        });

        wrap.__dhDualScrollBound = true;
        wrap.__dhTopScrollBar = topBar;
        wrap.__dhTopScrollInner = inner;

        if (typeof ResizeObserver === "function") {
            var ro = new ResizeObserver(function () {
                _dhScheduleDualScrollSync();
            });
            ro.observe(wrap);
            var table = wrap.querySelector("table");
            if (table) ro.observe(table);
            wrap.__dhDualScrollRO = ro;
        }
        _dhDualScrollWraps.push(wrap);
    }

    window.syncDualTableScrollbars = function (root) {
        // Bind any container not tracked yet (dynamically injected panels,
        // freshly rendered tables), drop detached ones, then refresh widths.
        var fresh = _dhCollectDualScrollTargets(root);
        for (var i = 0; i < fresh.length; i++) {
            _dhBindDualScrollContainer(fresh[i]);
        }
        _dhDualScrollWraps = _dhDualScrollWraps.filter(function (w) {
            return !!(w && w.isConnected);
        });
        for (var j = 0; j < _dhDualScrollWraps.length; j++) {
            _dhSyncOneDualScroll(_dhDualScrollWraps[j]);
        }
    };

    window.initDualTableScrollbars = function (root) {
        window.syncDualTableScrollbars(root);
        if (_dhDualScrollGlobalsBound) return;
        _dhDualScrollGlobalsBound = true;
        window.addEventListener("resize", _dhScheduleDualScrollSync);
        // Row additions, filters and panel swaps mutate style/class or the DOM:
        // the observer feeds the same debounced scheduler (near-zero CPU).
        if (typeof MutationObserver === "function") {
            var mo = new MutationObserver(function () {
                _dhScheduleDualScrollSync();
            });
            mo.observe(document.body, {
                childList: true,
                subtree: true,
                attributes: true,
                attributeFilter: ["style", "class"]
            });
        }
        // Tab / sub-tab / nav buttons: re-sync after their render tick.
        document.addEventListener("click", function (e) {
            var t = e.target;
            if (t && t.closest && t.closest(".dh-tab, .dh-subtab, .dh-nav-item, [data-dh-view]")) {
                _dhScheduleDualScrollSync();
            }
        });
    };

    document.addEventListener("DOMContentLoaded", function () {
        window.loadPortfolioColumnPrefs();
        window.initDualTableScrollbars(document);
        // column seeding: after loading the chunks (window.*)
        DH_PORTFOLIO_COLUMNS.forEach(function (c) {
            window.DH_PORTFOLIO_COLUMN_STATE[c.key] = c.defaultVisible;
        });
        window.loadPortfolioFromDb({ fromBoot: true });
    });
})();