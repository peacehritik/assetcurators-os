(function () {
    "use strict";

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    /**
     * Public configuration loaded dynamically from the server (/api/public-config)
     * which reads app_settings (portfolio.db) and .env. Zero hardcoded private constant.
     */
    window.CRM_RUNTIME_CONFIG = {
        sedoPartnerId: "",
        sellerhubMinOfferUsd: 100,
        defaultMinOfferUsd: "",
        defaultFloorPriceUsd: "",
        defaultBuyNowUsd: "",
        defaultTargetPriceUsd: ""
    };

    function loadRuntimeConfigFromServer() {
        fetch("/api/public-config", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (cfg) {
                if (!cfg) return;
                window.CRM_RUNTIME_CONFIG = Object.assign(window.CRM_RUNTIME_CONFIG, cfg);
            })
            .catch(function () {});
    }

    // Exposed on window so domainhub-settings.js can refresh the
    // financial/runtime parameters without reloading the page.
    window.loadRuntimeConfigFromServer = loadRuntimeConfigFromServer;

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;");
    }

    function formatUsd(val) {
        var n = Number(val);
        if (!isFinite(n) || n <= 0) return "-";
        return "$" + Math.round(n).toLocaleString("en-US");
    }

    function findDomainInState(domainName) {
        var clean = String(domainName || "").trim().toLowerCase();
        return (window.DH_STATE.domains || []).find(function (d) {
            return String(d.domain_name || "").toLowerCase() === clean;
        });
    }

    window.closeDhModal = function (modalId) {
        var el = document.getElementById(modalId);
        if (el) el.classList.remove("open");
        if (window._landerWatchStopAll) window._landerWatchStopAll();
    };

    /**
     * Readable labels for the Sales Pages (single source, shared by both popups).
     */
    var DH_LANDER_LABELS = {
        "none": "None / Live Site",
        "atom": "Atom HTTPS",
        "afternic": "Afternic",
        "spaceship": "Spaceship Live SSL",
        "sedo": "Sedo MLS",
        "dynadot": "Dynadot",
        "unstoppable": "Unstoppable Marketplace (301 SSL)",
        "sovereign": "Sovereign Lander (VPS)"
    };

    /**
     * Client-side mirror of the backend structured contract (used ONLY for
     * the live impact preview of Tab 3 - the server response rendered in the
     * same #act-lander-v2-feedback container is the single source of truth).
     */
    var DH_LANDER_HTTPS_PREVIEWS = {
        "none": { mode: "none", note: "Removes the A/CNAME sales records - the domain serves its own site again." },
        "spaceship": { mode: "native_ssl", note: "Live SSL SellerHub page served directly on the domain (A @ + CNAME www)." },
        "atom": { mode: "redirect_301_ssl", note: "301 redirect over HTTPS to the Atom HTTPS lander (A_RECORD_ATOM / CNAME_atom)." },
        "afternic": { mode: "redirect_301_ssl", note: "301 redirect over HTTPS to the Afternic for-sale page." },
        "sedo": { mode: "redirect_301_ssl", note: "301 redirect over HTTPS to the Sedo offer page (SEDO_PARTNER_ID)." },
        "dynadot": { mode: "redirect_301_http", note: "301 redirect to the Dynadot marketplace listing (HTTP on some registrar apexes)." },
        "unstoppable": { mode: "redirect_301_ssl", note: "Unstoppable Marketplace listing page - 301 redirect over HTTPS to https://unstoppabledomains.com/d/<domain>." },
        "sovereign": { mode: "vps_ssl", note: "Sovereign VPS white-label lander (REDIRECT_ENGINE_PUBLIC_IP pushes A @ + A www to the Redirect Engine)." }
    };
    var DH_LANDER_COMMISSION_NOTES = {
        "none": "No active sales lander.",
        "sovereign": "0% marketplace commission (self-hosted Sovereign VPS lander).",
        "unstoppable": "3% commission (Unstoppable Domains Marketplace).",
        "spaceship": "10% standard SellerHub commission (SafePay 3%).",
        "atom": "7.5% Std / 15% Plus / 15-30% Premium (AtomPay 2-4.5%, $100 min; 30-day manual removal notice).",
        "dynadot": "10% commission (Dynadot Marketplace).",
        "sedo": "10% NS / 15% Buy Now / 20% SedoMLS (Sedo).",
        "afternic": "15% Basic / 20% Boost with GoDaddy Aftermarket NS vs 25% Basic / 30% Boost without NS ($15 min; 5% Custom Checkout; LTO -5/-10/-15 pts)."
    };
    var DH_NS_TAKEOVER_PRESETS = {
        "afternic": ["ns1.afternic.com", "ns2.afternic.com"],
        "atom": ["ns1.atom.com", "ns2.atom.com"],
        "sedo": ["ns1.sedoparking.com", "ns2.sedoparking.com"],
        "spaceship": ["launch1.spaceship.net", "launch2.spaceship.net"],
        "dynadot": ["ns1.dyna-ns.net", "ns2.dyna-ns.net"],
        "unstoppable": ["ns1.unstoppabledomains.com", "ns2.unstoppabledomains.com"]
    };

    function _resolveLanderDisplayForModal(d) {
        if (typeof window.resolveSalesLanderDisplay === "function") {
            return window.resolveSalesLanderDisplay(d);
        }
        if (!d) return { mode: "none", nsProvider: "", label: "None / Live Site", catchallImpacted: false };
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
        var lk = String(d.sales_lander || "none").toLowerCase();
        return { mode: lk === "none" ? "none" : "redirect", nsProvider: "", label: DH_LANDER_LABELS[lk] || lk, catchallImpacted: false };
    }

    /**
     * Modal 1: Inspection, 4 Prices, NS Lock Policy & Price History
     */
    window.openDomainInspectModal = function (domainName) {
        var d = findDomainInState(domainName);
        if (!d) return;

        document.getElementById("inspect-domain-hidden").value = d.domain_name;
        document.getElementById("inspect-modal-domain-title").textContent = d.domain_name;
        document.getElementById("inspect-modal-status-badge").textContent = (d.status === "Vendu" ? "Sold" : (d.status === "Expiré" ? "Expired" : (d.status === "Actif" ? "Active" : (d.status || "Active"))));

        var dnsTarget = window.resolveActiveDnsTarget(d);
        var openIsCf = window.hasCloudflareNameservers(d);
        document.getElementById("inspect-active-ns-summary").textContent =
            "Registrar: " + (d.registrar || "-") + " | Current NS: " +
            (d.current_nameservers || (openIsCf ? "Cloudflare NS" : "Default"));
        document.getElementById("inspect-active-dns-api-badge").textContent = "Route DNS: " + dnsTarget.provider;

        // Truth of time: instant CACHED summary on open (zero 6s synchronous
        // freeze). The live verification (real NS + Catch-All DNS + Sales Page)
        // is only triggered on demand by the "Verify the Truth Live" button.
        var modalLanderDisp = _resolveLanderDisplayForModal(d);
        var truthEl = document.getElementById("inspect-truth-report");
        if (truthEl) {
            var pmDns = d.pm_dns || null;
            var cachedLanderDisplay = modalLanderDisp.label;
            var cachedLines =
                '<div style="font-size:11.5px; line-height:1.6; color:var(--dh-text-secondary);">' +
                '<div><b>Cached state (portfolio.db):</b> NS = <code>' + escapeHtml(d.current_nameservers || "Default") + "</code> | Sales Page = <code>" + escapeHtml(cachedLanderDisplay) + "</code>" +
                (pmDns && pmDns.last_synced_at ? ' | Catch-All last verified on ' + escapeHtml(String(pmDns.last_synced_at).slice(0, 16).replace("T", " ")) : "") +
                "</div>" +
                '<div style="color:var(--dh-text-muted); margin-top:2px;">Click "Verify the Truth Live" to run a live verification against the registrar &amp; PurelyMail APIs (takes ~6s).</div>' +
                "</div>";
            truthEl.innerHTML = cachedLines;
        }

        // Initialize checkboxes from faithful DB/policy state before rendering notes.
        var nsCbInit = document.getElementById("inspect-ns-locked-cb");
        nsCbInit.checked = window.isDomainNsLocked(d);
        nsCbInit.setAttribute("data-cf-prev-locked", nsCbInit.checked ? "1" : "0");
        document.getElementById("inspect-records-unlocked-cb").checked = window.canPushRecordsOnActiveNs(d);
        window._dhUpdateInspectDnsPolicyUi();

        document.getElementById("inspect-min-offer").value = d.min_offer != null ? d.min_offer : (window.CRM_RUNTIME_CONFIG.defaultMinOfferUsd || "");
        document.getElementById("inspect-floor-price").value = d.floor_price != null ? d.floor_price : "";
        document.getElementById("inspect-buy-now").value = d.buy_now_price != null ? d.buy_now_price : "";
        document.getElementById("inspect-target-price").value = d.target_price != null ? d.target_price : "";
        if (window._dhRenderMpPricePreview) window._dhRenderMpPricePreview();


        // DNRater BIN Estimator: memory-only hydration on open (0 HTTP calls,
        // 0 coins). The live valuation is triggered exclusively by the button.
        var DNR_TLDS = ["com", "ai", "net", "org", "xyz", "io"];
        var dnrTld = String(d.domain_name || "").split(".").pop().toLowerCase();
        var dnrTldOk = DNR_TLDS.indexOf(dnrTld) !== -1;
        var hasDnrEst = isFinite(Number(d.dnrater_bin_usd)) && Number(d.dnrater_bin_usd) > 0;
        var dnrValEl = document.getElementById("inspect-dnrater-bin-value");
        var dnrMetaEl = document.getElementById("inspect-dnrater-bin-meta");
        var dnrErrEl = document.getElementById("inspect-dnrater-bin-error");
        var dnrEstBtn = document.getElementById("btn-inspect-bin-estimate");
        var dnrApplyBtn = document.getElementById("btn-inspect-apply-dnrater");
        if (dnrValEl) dnrValEl.textContent = hasDnrEst ? formatUsd(d.dnrater_bin_usd) : "No estimate yet";
        if (dnrMetaEl) dnrMetaEl.textContent = hasDnrEst
            ? " \u2014 estimated on " + (d.dnrater_estimated_at || "unknown date") + (d.dnrater_note ? " \u00b7 " + d.dnrater_note : "")
            : " \u2014 run the estimator for a live DNRater valuation";
        if (dnrErrEl) dnrErrEl.textContent = "";
        if (dnrEstBtn) {
            var dnrBusy = !!(window._dhInFlight && window._dhInFlight["dnrater:" + d.domain_name]);
            dnrEstBtn.disabled = !dnrTldOk || dnrBusy;
            if (dnrBusy) {
                if (dnrEstBtn.setAttribute) dnrEstBtn.setAttribute("aria-busy", "true");
                if (dnrEstBtn.classList) dnrEstBtn.classList.add("dh-btn-loading");
                dnrEstBtn.textContent = "Estimating BIN...";
            } else {
                if (dnrEstBtn.removeAttribute) dnrEstBtn.removeAttribute("aria-busy");
                if (dnrEstBtn.classList) dnrEstBtn.classList.remove("dh-btn-loading");
                dnrEstBtn.textContent = hasDnrEst ? "Re-estimate BIN" : "BIN Estimator";
            }
            dnrEstBtn.title = dnrTldOk
                ? "Live DNRater valuation (costs 30 DNRater coins per lookup)"
                : "TLD ." + dnrTld + " not supported by DNRater (.com/.ai/.net/.org/.xyz/.io)";
        }
        if (dnrApplyBtn) dnrApplyBtn.style.display = hasDnrEst ? "" : "none";
        // BATCH-2: manual estimate field pre-filled with the stored estimate
        var dnrManualIn = document.getElementById("inspect-dnrater-manual-input");
        if (dnrManualIn) dnrManualIn.value = hasDnrEst ? d.dnrater_bin_usd : "";
        document.getElementById("inspect-status-select").value = d.status || "Actif";
        var curIsCf = window.hasCloudflareNameservers(d);
        var landerDispEl = document.getElementById("inspect-sales-lander-display");
        if (landerDispEl) {
            landerDispEl.textContent = modalLanderDisp.label;
            if (modalLanderDisp.mode === "ns_lander") {
                landerDispEl.style.background = "#fffbeb";
                landerDispEl.style.borderColor = "#d97706";
                landerDispEl.style.color = "#92400e";
            } else {
                landerDispEl.style.background = "var(--dh-bg-subtle)";
                landerDispEl.style.borderColor = "";
                landerDispEl.style.color = "";
            }
        }
        var ltrBtn = document.getElementById("inspect-lander-test-btn");
        if (ltrBtn) {
            ltrBtn.disabled = curIsCf;
            ltrBtn.title = curIsCf ? "Cloudflare active website - no sales redirect" : "";
        }
        var ltrBox = document.getElementById("inspect-lander-test-result");
        if (ltrBox) ltrBox.innerHTML = "";
        document.getElementById("inspect-expiration-date").value = d.expiration_date || "";

        // Domain Identity, Organization & Notes (Sudos-grade identity block)
        document.getElementById("inspect-display-name").value = d.display_name || d.domain_name || "";
        document.getElementById("inspect-folder").value = d.folder || "";
        document.getElementById("inspect-category").value = d.category || "";
        document.getElementById("inspect-notes").value = d.notes || "";
        var delBtn = document.getElementById("inspect-delete-domain-btn");
        if (delBtn) delBtn.disabled = false;

        var phBox = document.getElementById("inspect-price-history-box");
        if (phBox) {
            phBox.innerHTML = 'Click "Load Price History" to see the audit trail of the 4 prices of '
                + escapeHtml(d.domain_name) + ".";
        }

        var decisionVal = d.jev_decision;
        if (decisionVal !== "RENEW" && decisionVal !== "REVIEW" && decisionVal !== "DROP") {
            decisionVal = "REVIEW";
        }
        document.getElementById("inspect-decision-select").value = decisionVal;

        var daysEl = document.getElementById("inspect-expiry-days");
        var daysVal = d.days_until_expiry;
        if (daysVal === null || daysVal === undefined) {
            daysEl.textContent = "-";
            daysEl.style.color = "";
        } else {
            var daysNum = Number(daysVal);
            if (isFinite(daysNum)) {
                if (daysNum >= 0) {
                    daysEl.textContent = "D-" + daysNum;
                    daysEl.style.color = daysNum <= 30 ? "#dc2626" : (daysNum <= 60 ? "#d97706" : "#059669");
                } else {
                    daysEl.textContent = "Expired " + Math.abs(Math.round(daysNum)) + " days ago";
                    daysEl.style.color = "#dc2626";
                }
            } else {
                daysEl.textContent = "-";
                daysEl.style.color = "";
            }
        }

        renderInspectOffersList(d);
        renderInspectRenewalYears(d);

        var salePanel = document.getElementById("inspect-sale-panel");
        if (d.status === "Vendu") {
            salePanel.style.display = "block";
            var si = d.sale_info || {};
            document.getElementById("inspect-sale-price").value = (si.sale_price === null || si.sale_price === undefined) ? "" : si.sale_price;
            document.getElementById("inspect-sale-channel").value = "Outbound";
            document.getElementById("inspect-sale-marketplace").value = "Direct";
            document.getElementById("inspect-sale-closing").value = "Autre";
            var chVal = String(si.sale_channel || "");
            if (chVal === "Outbound" || chVal === "Inbound") document.getElementById("inspect-sale-channel").value = chVal;
            var mpVal = String(si.marketplace || "");
            if (mpVal === "Sedo" || mpVal === "Afternic" || mpVal === "Atom" || mpVal === "Spaceship" || mpVal === "Dynadot" || mpVal === "Direct") document.getElementById("inspect-sale-marketplace").value = mpVal;
            var clVal = String(si.closing_method || "");
            if (clVal === "Escrow.com" || clVal === "Dan Escrow" || clVal === "Wire" || clVal === "Direct" || clVal === "Autre") {
                document.getElementById("inspect-sale-closing").value = clVal;
            }
            document.getElementById("inspect-sale-date").value = si.sale_date || "";
            document.getElementById("inspect-sale-buyer").value = si.buyer_info || "";
            document.getElementById("inspect-sale-notes").value = si.notes || "";
        } else {
            salePanel.style.display = "none";
        }

        document.getElementById("inspect-offer-amount").value = "";
        document.getElementById("inspect-offer-source").value = "";
        document.getElementById("inspect-offer-note").value = "";
        document.getElementById("inspect-renewal-year").value = "";
        document.getElementById("inspect-renewal-cost").value = "";
        document.getElementById("inspect-renewal-note").value = "";
        document.getElementById("inspect-renewal-edit-year").value = "";
        document.getElementById("inspect-renewal-submit-btn").textContent = "Add";

        // ALN-1: reset the alignment progress box, then recover a background
        // alignment that is still running for this domain (e.g. it was
        // started before a page reload) so its tracking resumes on its own.
        var alnBox = document.getElementById("inspect-align-progress");
        if (alnBox) { alnBox.innerHTML = ""; alnBox.style.display = "none"; }
        if (typeof window._dhRecoverAlignJobs === "function") window._dhRecoverAlignJobs(d.domain_name);

        document.getElementById("modal-domain-inspect").classList.add("open");
    };

    /**
     * Clipboard copy: helper with execCommand fallback (browsers without the clipboard API).
     */
    function _dhCopyFallback(text) {
        try {
            var ta = document.createElement("textarea");
            ta.value = text;
            ta.style.position = "fixed";
            ta.style.opacity = "0";
            document.body.appendChild(ta);
            ta.select();
            var okc = document.execCommand("copy");
            document.body.removeChild(ta);
            return okc;
        } catch (e) {
            return false;
        }
    }

    function _dhCopyToClipboard(text) {
        if (navigator.clipboard && navigator.clipboard.writeText) {
            return navigator.clipboard.writeText(text).then(function () {
                return true;
            }, function () {
                return _dhCopyFallback(text);
            });
        }
        return Promise.resolve(_dhCopyFallback(text));
    }

    /**
     * DNS propagation watcher: after applying a Sales Page, the CRM
     * re-tests the redirect every ~20 s and displays the progress live
     * (attempt X/N, current destination, elapsed time) until COMPLIANT or timeout.
     * The user knows what is happening, how long to wait, and receives the
     * result by itself: nothing to re-click, nothing to quit, nothing is blocked.
     */
    var _landerWatchTimers = {};

    function _landerWatchStop(dom) {
        if (_landerWatchTimers[dom]) {
            clearTimeout(_landerWatchTimers[dom]);
            delete _landerWatchTimers[dom];
        }
    }

    window._landerWatchStopAll = function () {
        Object.keys(_landerWatchTimers).forEach(function (k) { _landerWatchStop(k); });
    };

    /**
     * Hint "URL Redirect (FreeSSL)" for Spaceship-registered domains:
     * shows the exact redirect destination (per selected lander) + the
     * copyable Spaceship console link, so the user can set the free
     * "URL Redirect" product manually in the console.
     */
    window._updateSpaceshipRedirectHint = function (dom) {
        var box = document.getElementById("act-spaceship-redirect-hint");
        if (!box || !dom) return;
        var d = findDomainInState(dom) || {};
        var reg = String(d.registrar || "").trim().toLowerCase();
        var sel = document.getElementById("act-lander-select");
        var lander = sel ? sel.value : "none";
        if (reg !== "spaceship" || lander === "none") { box.style.display = "none"; return; }
        if (lander === "spaceship") {
            box.style.display = "block";
            box.style.background = "rgba(16,185,129,.08)";
            box.style.border = "1px solid rgba(16,185,129,.35)";
            box.innerHTML = "<b>Spaceship-registered domain:</b> no manual step required - the SellerHub For Sale Page (Live with SSL) is served directly on the domain.";
            return;
        }
        box.style.display = "block";
        box.style.background = "rgba(79,70,229,.08)";
        box.style.border = "1px solid rgba(79,70,229,.35)";
        box.innerHTML = "<b>Spaceship-registered domain:</b> loading the redirect destination...";
        fetch("/api/lander/redirect-url/" + encodeURIComponent(dom), {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ lander: lander })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (!res || !res.success || !res.destination_url) { box.style.display = "none"; return; }
                box.innerHTML =
                    '<b>Spaceship-registered domain:</b> only the SellerHub For Sale Page serves a valid SSL certificate on the domain itself. To display the ' +
                    escapeHtml(res.label) + ' sales page, add the free <b>"URL Redirect"</b> product (SSL-protected by FreeSSL, redirect type 301) on the domain in the Spaceship console and set the destination to:<br>' +
                    '<div style="display:flex; gap:8px; margin-top:8px;">' +
                    '<input id="sp-redirect-url-input" class="dh-input" readonly style="flex:1; font-family:monospace; font-size:11.5px;" value="' + escapeHtml(res.destination_url) + '">' +
                    '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" onclick="window.copyInputToClipboard(\'sp-redirect-url-input\')">Copy</button>' +
                    '</div>' +
                    '<div style="display:flex; gap:8px; margin-top:6px; align-items:center; flex-wrap:wrap;">' +
                    '<span>Open the domain console (add the product there):</span>' +
                    '<input id="sp-redirect-console-input" class="dh-input" readonly style="flex:1; min-width:280px; font-family:monospace; font-size:11.5px;" value="' + escapeHtml(res.console_url) + '">' +
                    '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" onclick="window.copyInputToClipboard(\'sp-redirect-console-input\')">Copy</button>' +
                    '</div>' +
                    '<div style="margin-top:6px; color:var(--dh-text-muted);">After saving the redirect in the console, the automatic verification confirms the 301 (usually 1 to 10 minutes, up to 30). The listing on the other marketplace stays active via search and TXT records.</div>';
            })
            .catch(function () { box.style.display = "none"; });
    };

    /**
     * Tab 3 (Sales Lander HTTPS): live impact preview of the selected lander
     * (commission + HTTPS mode) rendered XSS-safe in #act-lander-v2-feedback.
     * Client-side mirror of the backend contract - after execution, the
     * server result (lander_status / https_mode / commission_note / steps[]
     * / blocking_lock) replaces this preview in the same container.
     */
    window._updateLanderV2Feedback = function (dom) {
        var box = document.getElementById("act-lander-v2-feedback");
        var warnBox = document.getElementById("act-lander-ns-takeover-warning");
        var d = findDomainInState(dom);
        if (!box || !d) return;
        if (window.hasCloudflareNameservers(d) && window.isDomainNsLocked(d)) {
            box.innerHTML = "";
            if (warnBox) { warnBox.style.display = "none"; warnBox.innerHTML = ""; }
            return;
        }
        var sel = document.getElementById("act-lander-select");
        var lander = sel ? sel.value : "none";
        var p = DH_LANDER_HTTPS_PREVIEWS[lander] || DH_LANDER_HTTPS_PREVIEWS["none"];
        var cb = document.getElementById("act-lander-ns-takeover");
        var takeoverOn = Boolean(cb && cb.checked);
        var isCfUnlocked = window.hasCloudflareNameservers(d) && !window.isDomainNsLocked(d);
        var strategyLine = takeoverOn
            ? "NS Takeover (nameservers replaced: PurelyMail Catch-All and registrar TXT suspended until base NS restored)"
            : (isCfUnlocked
                ? "DNS-Safe is blocked (403) on active Cloudflare zones: check NS Takeover below to switch nameservers away from Cloudflare"
                : "DNS-Safe (nameservers untouched: Catch-All + marketplace TXT records keep working)");
        if (warnBox) {
            if (!takeoverOn) {
                warnBox.style.display = "none";
                warnBox.innerHTML = "";
            } else {
                var targetNs = DH_NS_TAKEOVER_PRESETS[lander] || [];
                var regLow = String(d.registrar || "").trim().toLowerCase();
                var caActiveNow = (typeof window.isCatchallActive === "function")
                    ? window.isCatchallActive(d)
                    : (String(d.catchall_status || "").toLowerCase() === "active");
                var mismatchMsg = "";
                if (lander === "dynadot" && regLow.indexOf("dynadot") === -1) {
                    mismatchMsg = "Blocked: Dynadot NS takeover is only allowed on Dynadot-registered domains (current registrar: " + (d.registrar || "unknown") + ").";
                } else if (lander === "unstoppable" && regLow.indexOf("unstoppable") === -1) {
                    mismatchMsg = "Blocked: Unstoppable NS takeover is only allowed on Unstoppable Domains-registered domains (current registrar: " + (d.registrar || "unknown") + ").";
                } else if (!targetNs.length) {
                    mismatchMsg = "No marketplace NS preset exists for '" + lander + "'. Choose Afternic, Atom, Sedo, or Spaceship for NS Takeover.";
                }
                warnBox.style.display = "block";
                if (mismatchMsg) {
                    warnBox.style.borderColor = "#dc2626";
                    warnBox.style.background = "#fef2f2";
                    warnBox.style.color = "#991b1b";
                    warnBox.innerHTML = "<b>NS Takeover blocked:</b> " + escapeHtml(mismatchMsg);
                } else {
                    warnBox.style.borderColor = "#d97706";
                    warnBox.style.background = "#fffbeb";
                    warnBox.style.color = "#92400e";
                    var baseInfo = d.base_nameservers ? d.base_nameservers : (d.current_nameservers || "current registrar NS");
                    var mktTokens = String(d.marketplaces || "").toLowerCase().split(",").map(function (s) { return s.trim(); });
                    var udSt = String(d.unstoppable_status || "").toLowerCase();
                    var hasExtUd = regLow.indexOf("unstoppable") === -1 && lander !== "unstoppable" && (
                        Boolean(d.unstoppable_listed) ||
                        mktTokens.indexOf("unstoppable") !== -1 ||
                        (udSt && ["cancelled", "canceled", "deleted", "removed", "sold", "expired", "inactive", "delisted"].indexOf(udSt) === -1)
                    );
                    var udWarnHtml = hasExtUd
                        ? '<div>- <b>Unstoppable Domains warning:</b> active external Unstoppable listing detected - its verification TXT record must remain permanent, and switching nameservers to an external marketplace risks disabling the Unstoppable listing until base nameservers and the TXT record are restored.</div>'
                        : '';
                    warnBox.innerHTML =
                        '<div><b>Warning - NS Takeover impact on ' + escapeHtml(dom) + ':</b></div>' +
                        '<div>- <b>Target NS:</b> <code>' + escapeHtml(targetNs.join(", ")) + '</code></div>' +
                        '<div>- <b>PurelyMail Catch-All:</b> ' + (caActiveNow ? '<b>CURRENTLY ACTIVE</b> - will be set to <b>Disabled</b> (email catch-all stops working).' : 'will be disabled / blocked while marketplace NS are active.') + '</div>' +
                        '<div>- <b>Registrar TXT records:</b> suspended until you click <b>Restore Original NS</b> (saved base: <code>' + escapeHtml(baseInfo) + '</code>).</div>' +
                        udWarnHtml +
                        '<div>- <b>Commission:</b> ' + escapeHtml(DH_LANDER_COMMISSION_NOTES[lander] || "See marketplace schedule.") + '</div>';
                }
            }
        }
        box.innerHTML =
            '<div style="border:1px solid var(--dh-border, #e2e8f0); border-radius:8px; background:var(--dh-bg-subtle, #f8fafc); padding:10px 12px; line-height:1.65;">' +
            '<div style="font-size:11.5px; font-weight:700; color:var(--dh-text-muted); margin-bottom:4px;">Live impact preview (the server response is the final truth):</div>' +
            '<div><b>Lander:</b> ' + escapeHtml(DH_LANDER_LABELS[lander] || lander) +
            ' | <b>Strategy:</b> ' + escapeHtml(strategyLine) + '</div>' +
            '<div><b>HTTPS mode:</b> <code>' + escapeHtml(takeoverOn ? "ns_takeover_ssl" : p.mode) + '</code> - ' + escapeHtml(p.note) + '</div>' +
            '<div><b>Commission:</b> ' + escapeHtml(DH_LANDER_COMMISSION_NOTES[lander] || "No commission data.") + '</div>' +
            '</div>';
    };

    window.restoreOriginalNsFromLanderTab = function () {
        var hidden = document.getElementById("actions-domain-hidden");
        var dom = hidden ? hidden.value : "";
        var d = findDomainInState(dom);
        if (!d || d.id == null) {
            window.showDhToast("Domain not found in local state.", true);
            return;
        }
        var baseTxt = d.base_nameservers || "registrar default";
        if (!window.confirm("Restore original nameservers (" + baseTxt + ") on " + dom + "? Marketplace NS Takeover will be removed and registrar DNS/Catch-All can be re-enabled.")) {
            return;
        }
        _runAct("restoreNs:" + dom, function () {
            return fetch("/api/domains/" + d.id + "/restore_ns", {
                method: "POST",
                headers: { Accept: "application/json" }
            })
                .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j || {} }; }); })
                .then(function (out) {
                    var res = out.j || {};
                    if (!out.ok || !res.success) {
                        var st = (res.steps || []).map(function (s) { return s.detail; }).join(" | ");
                        window.showDhToast("Restore Original NS failed: " + (res.error || st || "verify in DNS Manager"), true);
                        return;
                    }
                    d.current_nameservers = res.current_nameservers || (res.nameservers || []).join(",");
                    d.base_nameservers = res.base_nameservers !== undefined ? res.base_nameservers : d.base_nameservers;
                    if (res.lander_delivery_mode) d.lander_delivery_mode = res.lander_delivery_mode;
                    if (res.lander_ns_provider !== undefined) d.lander_ns_provider = res.lander_ns_provider;
                    if (res.lander_active_label) d.lander_active_label = res.lander_active_label;
                    if (res.catchall_impacted_by_ns !== undefined) d.catchall_impacted_by_ns = Boolean(res.catchall_impacted_by_ns);
                    if (res.lander_delivery_mode === "none") d.sales_lander = "";
                    if (window._applyLanderTabState) window._applyLanderTabState(dom);
                    if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                    var msg = dom + ": original NS restored (" + (res.nameservers || []).join(", ") + ").";
                    if (res.catchall_restore_note) msg += " " + res.catchall_restore_note;
                    window.showDhToast(msg);
                })
                .catch(function (e) {
                    window.showDhToast("Restore Original NS error: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Restore Original NS", domain: dom });
    };

    /**
     * Tab 3 (Sales Lander HTTPS): switcher state for the current domain.
     * Strict Cloudflare rule: an active Cloudflare website disables the whole
     * switcher with a clear explanation. NS Takeover is only offered when the
     * domain is NOT Cloudflare AND ns_locked == 0 (otherwise it stays
     * disabled with the exact reason).
     */
    window._applyLanderTabState = function (dom) {
        var d = findDomainInState(dom);
        if (!d) return;
        var sel = document.getElementById("act-lander-select");
        var btn = document.getElementById("act-lander-apply-btn");
        var cb = document.getElementById("act-lander-ns-takeover");
        var cbNote = document.getElementById("act-lander-ns-takeover-note");
        var cfBox = document.getElementById("act-lander-cf-warning");
        var modeBanner = document.getElementById("act-lander-active-mode-banner");
        var warnBox = document.getElementById("act-lander-ns-takeover-warning");
        var fb = document.getElementById("act-lander-v2-feedback");
        var isCf = window.hasCloudflareNameservers(d);
        var nsLocked = window.isDomainNsLocked(d);
        var disp = _resolveLanderDisplayForModal(d);
        if (modeBanner) {
            modeBanner.style.display = "block";
            var isNsMode = disp.mode === "ns_lander";
            modeBanner.style.borderColor = isNsMode ? "#d97706" : "var(--dh-border, #e2e8f0)";
            modeBanner.style.background = isNsMode ? "#fffbeb" : "var(--dh-bg-subtle, #f8fafc)";
            modeBanner.style.color = isNsMode ? "#92400e" : "var(--dh-text-secondary)";
            var restoreBtnHtml = (isNsMode && d.base_nameservers && String(d.base_nameservers).trim())
                ? '<div style="margin-top:8px; display:flex; align-items:center; gap:8px; flex-wrap:wrap;">' +
                  '<button type="button" id="act-lander-restore-ns-btn" class="dh-btn dh-btn-sm dh-btn-outline" onclick="window.restoreOriginalNsFromLanderTab()">Restore Original NS</button>' +
                  '<span style="font-size:11.5px;">Saved base NS: <code>' + escapeHtml(String(d.base_nameservers)) + '</code></span>' +
                  '</div>'
                : "";
            modeBanner.innerHTML =
                '<div><b>Current Active Sales Page:</b> ' + escapeHtml(disp.label) +
                ' | <b>Current NS:</b> <code>' + escapeHtml(d.current_nameservers || (isCf ? "Cloudflare NS" : "Default")) + '</code></div>' +
                restoreBtnHtml;
        }
        if (warnBox) { warnBox.style.display = "none"; warnBox.innerHTML = ""; }
        if (isCf && nsLocked) {
            if (cfBox) {
                cfBox.style.display = "block";
                cfBox.innerHTML =
                    '<b style="color:#dc2626;">Active Cloudflare website - Sales Landers are disabled while NS are locked.</b><br>' +
                    'Use Save &amp; Align 6 Marketplaces for TXT verification, Tab 1 for manual DNS records, or unlock NS in the Inspection popup to allow NS Takeover.';
            }
            if (sel) sel.disabled = true;
            if (btn) btn.disabled = true;
            if (cb) { cb.checked = false; cb.disabled = true; }
            if (cbNote) { cbNote.style.display = "none"; cbNote.textContent = ""; }
            if (fb) fb.innerHTML = "";
            return;
        }
        if (isCf && !nsLocked) {
            if (cfBox) {
                cfBox.style.display = "block";
                cfBox.innerHTML =
                    '<b style="color:#b45309;">Cloudflare domain with Nameservers unlocked (ns_locked = 0):</b> ' +
                    'direct DNS-Safe Sales Landers remain blocked (403), while <b>NS Takeover</b> (switching nameservers away from Cloudflare) is enabled below.';
            }
        } else if (cfBox) {
            cfBox.style.display = "none";
        }
        if (sel) sel.disabled = false;
        if (btn) btn.disabled = false;
        if (cb) {
            cb.checked = false;
            cb.disabled = nsLocked;
            if (cbNote) {
                if (nsLocked) {
                    cbNote.style.display = "block";
                    cbNote.textContent =
                        "NS Takeover is disabled on this domain: its nameservers are locked (ns_locked = 1). " +
                        "Unlock the NS in the Inspection popup (NS Lock Policy) to enable this opt-in.";
                } else {
                    cbNote.style.display = "none";
                    cbNote.textContent = "";
                }
            }
        }
        if (window._updateLanderV2Feedback) window._updateLanderV2Feedback(dom);
    };

    /**
     * Tab 3 (Sales Lander HTTPS): renders the server structured contract
     * (lander_status, https_mode, commission_note, steps[], blocking_lock)
     * in #act-lander-v2-feedback, every value escapeHtml-safe (XSS-safe).
     * Fail Loud: a blocked_forwarding_lock status renders a red alert with
     * the exact blocking_lock.reason and blocking_lock.manual_action.
     */
    window._renderLanderV2Result = function (res) {
        var fb = document.getElementById("act-lander-v2-feedback");
        if (!fb || !res) return;
        var status = String(res.lander_status || (res.success === false ? "error" : "applied"));
        var blocks = [];
        if (status === "blocked_forwarding_lock") {
            var bl = res.blocking_lock || {};
            blocks.push(
                '<div style="border:1px solid #dc2626; background:#fef2f2; border-radius:8px; padding:12px 14px; line-height:1.6; margin-bottom:10px;">' +
                '<div style="color:#dc2626; font-weight:800; font-size:13px;">FAIL LOUD - the registrar blocks the DNS writes (domain forwarding lock).</div>' +
                '<div style="margin-top:6px;"><b>blocking_lock.reason:</b> <code>' + escapeHtml(String(bl.reason || "unknown lock")) + '</code></div>' +
                (bl.provider ? '<div><b>Provider:</b> ' + escapeHtml(String(bl.provider)) + '</div>' : '') +
                (bl.error ? '<div><b>Error:</b> ' + escapeHtml(String(bl.error)) + '</div>' : '') +
                (bl.manual_action ? '<div style="margin-top:6px;"><b>Manual action required:</b> ' + escapeHtml(String(bl.manual_action)) + '</div>' : '') +
                '</div>'
            );
        } else if (status === "blocked_cloudflare") {
            blocks.push(
                '<div style="border:1px solid #dc2626; background:#fef2f2; border-radius:8px; padding:12px 14px; line-height:1.6; margin-bottom:10px;">' +
                '<div style="color:#dc2626; font-weight:800; font-size:13px;">FAIL LOUD - active Cloudflare website: all Sales Landers are blocked (strict protection, zero writes).</div>' +
                '</div>'
            );
        }
        if (res.catchall_disabled_warning) {
            blocks.push(
                '<div style="border:1px solid #d97706; background:#fffbeb; color:#92400e; border-radius:8px; padding:10px 12px; line-height:1.6; margin-bottom:10px;">' +
                '<b>Catch-All &amp; TXT Notice:</b> ' + escapeHtml(String(res.catchall_disabled_warning)) +
                '</div>'
            );
        }
        var steps = (res.steps || []).filter(function (st) { return st && typeof st === "object"; });
        // LANDER-V3-2: explicit labels for NS auto-heal and CapRover v2 (Sovereign SSL) steps.
        var nsCaproverStepLabels = {
            ns_auto_heal: "NS auto-heal",
            restore_base_ns: "NS auto-heal (restore base NS)",
            ud_default_ns_autoheal: "NS auto-heal (Unstoppable default NS)",
            base_ns_saved: "NS auto-heal (base NS saved)",
            ns_autoheal_guard: "NS auto-heal guard",
            caprover_attach: "CapRover v2 (Sovereign SSL) attach",
            caprover_ssl: "CapRover v2 (Sovereign SSL) certificate",
            caprover_detach: "CapRover v2 (Sovereign SSL) detach"
        };
        var amberStepStatuses = { manual: true, warning: true, ssl_pending: true };
        var stepLines = steps.map(function (st) {
            var stt = String(st.status || "");
            var stName = String(st.step || "");
            var color = stt === "ok" ? "#059669" : (stt === "failed" ? "#dc2626" : (amberStepStatuses[stt] ? "#d97706" : "var(--dh-text-muted)"));
            var stepLabel = nsCaproverStepLabels[stName] ? (nsCaproverStepLabels[stName] + " [" + stName + "]") : stName;
            var pendingBadge = stt === "ssl_pending"
                ? ' <span class="dh-badge dh-badge-amber" style="font-size:10px; padding:1px 6px;">SSL pending - waiting for DNS propagation</span>'
                : "";
            return '<div style="color:' + color + ';">[' + escapeHtml(stt) + '] ' + escapeHtml(stepLabel) + (st.detail ? ' - ' + escapeHtml(String(st.detail)) : '') + pendingBadge + '</div>';
        }).join("");
        blocks.push(
            '<div style="border:1px solid var(--dh-border, #e2e8f0); border-radius:8px; background:var(--dh-bg-subtle, #f8fafc); padding:10px 12px; line-height:1.65;">' +
            '<div style="font-size:11.5px; font-weight:700; color:var(--dh-text-muted); margin-bottom:4px;">Server result (structured contract):</div>' +
            '<div><b>lander_status:</b> <code>' + escapeHtml(status) + '</code> | <b>https_mode:</b> <code>' + escapeHtml(String(res.https_mode || "none")) + '</code>' +
            (res.strategy ? ' | <b>strategy:</b> <code>' + escapeHtml(String(res.strategy)) + '</code>' : '') + '</div>' +
            (res.lander_active_label ? '<div><b>Active mode:</b> ' + escapeHtml(String(res.lander_active_label)) + '</div>' : '') +
            (res.commission_note ? '<div><b>Commission:</b> ' + escapeHtml(String(res.commission_note)) + '</div>' : '') +
            (stepLines ? '<div style="margin-top:6px; font-size:11.5px;"><b>steps[]:</b>' + stepLines + '</div>' : '') +
            '</div>'
        );
        fb.innerHTML = blocks.join("");
    };

    function _landerWatchChainHtml(res) {
        var lines = (res.chain || []).map(function (c) {
            return escapeHtml(String(c.status)) + " " + escapeHtml(c.url);
        });
        return lines.length ? lines.join("<br>") : "";
    }

    function _fallbackLanderDiagnosis(res) {
        var v = String((res && res.verdict) || "error");
        var headline = "Probe Diagnostic Unavailable";
        var severity = "error";
        var cause = String((res && (res.warning || res.error)) || "Unable to verify live routing.");
        var actions = [];
        if (v === "ok") {
            severity = "ok";
            headline = "COMPLIANT: HTTPS serves the " + String(res.lander || "") + " sales page (" + String(res.final_host || res.final_url || "") + ")";
            cause = "HTTPS completed with valid TLS (HTTP " + String(res.final_status || 200) + ").";
            actions = ["No action required: live HTTPS sales lander routing is healthy."];
        } else if (v === "ssl_pending") {
            severity = "warning";
            headline = "SSL Pending: HTTP Live, HTTPS Not Ready Yet";
            actions = ["Wait for SSL certificate issuance and re-run Test the Redirect, or switch to Sovereign Lander."];
        } else if (v === "http_only") {
            severity = "warning";
            headline = "HTTP-Only Forwarding: HTTPS Failed";
            actions = ["Switch to Sovereign Lander (VPS, White-Label) for full HTTPS and active Catch-All."];
        } else if (v === "caprover_unattached") {
            headline = "CapRover Unattached: Default Page Served";
            actions = ["Attach the domain on CapRover App 2 and enable SSL."];
        } else if (v === "caprover_redirect_misconfig") {
            headline = "CapRover Misconfiguration: Redirects to Storefront";
            actions = ["Disable Redirect all domains to on CapRover App 2."];
        } else if (v === "dead_page") {
            headline = "DEAD PAGE (HTTP 404): " + String(res.final_host || res.final_url || "-");
            actions = ["Verify the listing or switch to Sovereign Lander (Actions Tab 3)."];
        } else if (v === "mismatch") {
            headline = "MISMATCH: Expected " + String(res.expected_url || res.lander || "-");
            actions = ["Inspect DNS records in Actions Tab 1 and re-apply the Sales Page in Tab 3."];
        } else if (v === "no_lander") {
            severity = "warning";
            headline = "No Sales Page (none): Direct Domain Response";
            actions = ["Apply a Sales Page in Actions Tab 3 if you want visitors to see a lander."];
        } else {
            headline = "Probe Failed: Unable to Reach Sales Page";
            actions = ["Check DNS resolution in Actions Tab 1 and re-test shortly."];
        }
        return {
            code: v,
            severity: severity,
            headline: headline,
            cause: cause,
            recommended_actions: actions,
            technical_detail: String((res && res.error) || "")
        };
    }

    function _diagPillHtml(label, value, bg, fg, bd) {
        return '<span style="display:inline-flex; align-items:center; gap:4px; font-size:11px; font-weight:700; ' +
            'font-variant-numeric:tabular-nums; padding:2px 8px; border-radius:999px; ' +
            'background:' + bg + '; color:' + fg + '; border:1px solid ' + bd + ';">' +
            escapeHtml(label) + ': ' + escapeHtml(value) + '</span>';
    }

    window._renderLanderDiagnosticCard = function (res) {
        res = res || {};
        var diag = (res.diagnosis && typeof res.diagnosis === "object") ? res.diagnosis : _fallbackLanderDiagnosis(res);
        var sev = String(diag.severity || (res.verdict === "ok" ? "ok" : ((res.verdict === "ssl_pending" || res.verdict === "http_only" || res.verdict === "no_lander") ? "warning" : "error")));
        var theme = {
            ok:      { bg: "#ecfdf5", bd: "#86efac", title: "#065f46" },
            warning: { bg: "#fffbeb", bd: "#fcd34d", title: "#92400e" },
            error:   { bg: "#fef2f2", bd: "#fca5a5", title: "#991b1b" }
        }[sev] || { bg: "#fef2f2", bd: "#fca5a5", title: "#991b1b" };

        var pillOk = { bg: "#d1fae5", fg: "#065f46", bd: "#6ee7b7" };
        var pillWarn = { bg: "#fef3c7", fg: "#92400e", bd: "#fcd34d" };
        var pillErr = { bg: "#fee2e2", fg: "#991b1b", bd: "#fca5a5" };
        var pillNeutral = { bg: "#f1f5f9", fg: "#334155", bd: "#cbd5e1" };

        var probes = res.probes || {};
        var httpsP = probes.https || {};
        var httpP = probes.http || {};

        var httpsText = "FAILED";
        var httpsStyle = pillErr;
        if (res.https_ok === true) {
            httpsText = httpsP.status ? ("OK (" + String(httpsP.status) + ")") : "OK";
            httpsStyle = pillOk;
        } else if (res.verdict === "ssl_pending") {
            httpsText = "SSL PENDING";
            httpsStyle = pillWarn;
        } else if (httpsP.responded && httpsP.status) {
            httpsText = "HTTP " + String(httpsP.status);
            httpsStyle = (res.verdict === "no_lander") ? pillWarn : pillErr;
        }

        var httpText = "FAILED";
        var httpStyle = pillErr;
        if (res.http_ok === true) {
            httpText = httpP.status ? ("OK (" + String(httpP.status) + ")") : "OK";
            httpStyle = pillOk;
        } else if (httpP.responded && httpP.status) {
            httpText = "HTTP " + String(httpP.status);
            httpStyle = pillWarn;
        } else if (!probes.http && res.https_ok === true) {
            httpText = "NOT NEEDED";
            httpStyle = pillNeutral;
        }

        var dnsIps = Array.isArray(res.dns_ips) ? res.dns_ips : [];
        var dnsText = "UNKNOWN";
        var dnsStyle = pillNeutral;
        if (dnsIps.length) {
            dnsText = dnsIps.slice(0, 2).join(", ") + (dnsIps.length > 2 ? (" +" + String(dnsIps.length - 2)) : "");
            dnsStyle = pillOk;
        } else if (diag.code === "dns_missing") {
            dnsText = "MISSING";
            dnsStyle = pillErr;
        }

        var headlineHtml = '<div style="font-weight:700; font-size:12.5px; color:' + theme.title + '; line-height:1.45;">' +
            escapeHtml(String(diag.headline || "Redirect Diagnostic")) + '</div>';

        var savedNoteHtml = "";
        if (res.lander && res.lander !== "none" && res.saved_lander && res.saved_lander !== res.lander) {
            savedNoteHtml = '<div style="margin-top:4px; font-size:11.5px; color:#92400e;">' +
                escapeHtml("Note: portfolio.db has " + String(res.saved_lander) + " stored - to be applied.") + '</div>';
        }

        var pillsHtml = '<div style="display:flex; flex-wrap:wrap; gap:6px; margin-top:7px;">' +
            _diagPillHtml("HTTPS", httpsText, httpsStyle.bg, httpsStyle.fg, httpsStyle.bd) +
            _diagPillHtml("HTTP", httpText, httpStyle.bg, httpStyle.fg, httpStyle.bd) +
            _diagPillHtml("DNS Apex", dnsText, dnsStyle.bg, dnsStyle.fg, dnsStyle.bd) +
            '</div>';

        var causeText = String(diag.cause || "");
        var causeHtml = causeText
            ? '<div style="margin-top:8px; font-size:12px; color:#1e293b; line-height:1.5;"><strong>Cause:</strong> ' +
              escapeHtml(causeText) + '</div>'
            : "";

        var warnExtraHtml = "";
        if (res.warning && causeText.indexOf(String(res.warning)) === -1) {
            warnExtraHtml = '<div style="margin-top:6px; font-size:11.5px; color:#92400e; line-height:1.5;">' +
                escapeHtml(String(res.warning)) + '</div>';
        }

        var actions = Array.isArray(diag.recommended_actions) ? diag.recommended_actions : [];
        var actionsHtml = "";
        if (actions.length) {
            actionsHtml = '<div style="margin-top:8px; font-size:12px; color:#1e293b; line-height:1.5;">' +
                '<strong>Recommended Actions:</strong>' +
                '<ul style="margin:4px 0 0 18px; padding:0;">' +
                actions.map(function (a) {
                    return '<li style="margin-bottom:2px;">' + escapeHtml(String(a)) + '</li>';
                }).join("") +
                '</ul></div>';
        }

        var chainParts = [];
        var httpsChain = Array.isArray(httpsP.chain) ? httpsP.chain : [];
        var httpChain = Array.isArray(httpP.chain) ? httpP.chain : [];
        if (httpsChain.length) {
            chainParts.push("<div><strong>HTTPS chain:</strong><br>" + httpsChain.map(function (c) {
                return escapeHtml(String(c.status)) + " " + escapeHtml(String(c.url || ""));
            }).join("<br>") + "</div>");
        }
        if (httpChain.length) {
            chainParts.push('<div style="margin-top:4px;"><strong>HTTP chain:</strong><br>' + httpChain.map(function (c) {
                return escapeHtml(String(c.status)) + " " + escapeHtml(String(c.url || ""));
            }).join("<br>") + "</div>");
        }
        if (!chainParts.length && Array.isArray(res.chain) && res.chain.length) {
            chainParts.push("<div><strong>Redirect chain:</strong><br>" + _landerWatchChainHtml(res) + "</div>");
        }

        var techStr = String(diag.technical_detail || "");
        var detailsHtml = "";
        if (techStr || chainParts.length) {
            detailsHtml = '<details style="margin-top:8px; font-size:11.5px; color:#334155;">' +
                '<summary style="cursor:pointer; font-weight:600; color:#334155;">Technical details</summary>' +
                '<div style="margin-top:6px; padding-top:6px; border-top:1px solid ' + theme.bd + '; line-height:1.55; word-break:break-word;">' +
                (techStr ? '<div><code>' + escapeHtml(techStr) + '</code></div>' : '') +
                (chainParts.length ? '<div style="margin-top:6px;">' + chainParts.join("") + '</div>' : '') +
                '</div></details>';
        }

        return '<div class="dh-diag-card" style="background:' + theme.bg + '; border:1px solid ' + theme.bd + '; border-radius:8px; padding:10px 12px; color:#1e293b;">' +
            headlineHtml + savedNoteHtml + pillsHtml + causeHtml + warnExtraHtml + actionsHtml + detailsHtml +
            '</div>';
    };

    function _landerWatch(dom, lander, boxId, opts) {
        _landerWatchStop(dom);
        var parent = document.getElementById(boxId);
        if (!parent) return;
        opts = opts || {};
        // The status is rendered in a sub-element to preserve the manual steps
        // (e.g. the Spaceship URL Redirect product) shown above.
        var box = document.getElementById(boxId + "-watch");
        if (!box) {
            box = document.createElement("div");
            box.id = boxId + "-watch";
            parent.appendChild(box);
        }
        var MAX = opts.max || 10;
        var DELAY = opts.delay || 20000;
        var t0 = Date.now();
        var attempt = 0;
        var delayTxt = Math.round(DELAY / 1000) + ' s';

        function schedule() {
            _landerWatchTimers[dom] = setTimeout(tick, DELAY);
        }

        function tick() {
            attempt++;
            if (attempt > MAX) {
                _landerWatchStop(dom);
                var mins = Math.round((Date.now() - t0) / 60000 * 10) / 10;
                box.innerHTML =
                    '<span style="color:#92400e; font-weight:700;">Not yet compliant after ' + mins + " min.</span><br>" +
                    '<span style="color:var(--dh-text-secondary);">' + escapeHtml(opts.timeoutMsg || 'Propagation can take up to 30 minutes depending on the registrar. The domain remains operational: re-check later with "Test the Redirect". You can close this window.') + '</span>';
                window.showDhToast(dom + " : automatic verification ended without COMPLIANT - re-testing in a few minutes.", true);
                return;
            }
            fetch("/api/domain/" + encodeURIComponent(dom) + "/test_sales_lander", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ lander: lander })
            })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    if (!res || !res.success) {
                        box.innerHTML =
                            '<span style="color:#92400e; font-weight:700;">DNS propagation in progress - attempt ' + attempt + '/' + MAX + ' (' + Math.round((Date.now() - t0) / 1000) + " s)</span><br>" +
                            '<span style="color:var(--dh-text-muted);">Probe unavailable, next verification in ' + delayTxt + '...</span>';
                        schedule();
                        return;
                    }
                    if (res.verdict === "ok") {
                        _landerWatchStop(dom);
                        var secs = Math.round((Date.now() - t0) / 1000);
                        box.innerHTML =
                            '<div style="color:#065f46; font-weight:700; margin-bottom:6px;">COMPLIANT - PROPAGATION COMPLETE (' + secs + ' s)</div>' +
                            window._renderLanderDiagnosticCard(res);
                        window.showDhToast(dom + " : Sales Page " + res.lander + " compliant - propagation complete (" + secs + " s).");
                        return;
                    }
                    box.innerHTML =
                        '<div style="color:#92400e; font-weight:700; margin-bottom:6px;">Verification attempt ' + attempt + '/' + MAX + ' (' + Math.round((Date.now() - t0) / 1000) + ' s) - next check in ' + delayTxt + '</div>' +
                        window._renderLanderDiagnosticCard(res);
                    schedule();
                })
                .catch(function () {
                    box.innerHTML =
                        '<span style="color:#92400e; font-weight:700;">DNS propagation in progress - attempt ' + attempt + '/' + MAX + ' (' + Math.round((Date.now() - t0) / 1000) + " s)</span><br>" +
                        '<span style="color:var(--dh-text-muted);">Network error, next verification in ' + delayTxt + '...</span>';
                    schedule();
                });
        }

        box.innerHTML =
            '<span style="color:#92400e; font-weight:700;">Sales Page ' + escapeHtml(lander) + " applied - DNS propagation in progress...</span><br>" +
            '<span style="color:var(--dh-text-secondary);">The redirect generally takes 1 to 10 minutes to take effect (up to 30 minutes for some records). Automatic verification every 20 s - this message updates by itself, there is nothing to do. You can close the window at any time.</span>';
        _landerWatchTimers[dom] = setTimeout(tick, 8000);
    }

    /**
     * Popup header: copies the domain name with one click (clipboard).
     */
    window.copyInspectDomainName = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        if (!dom) return;
        _dhCopyToClipboard(dom).then(function (okc) {
            if (okc) {
                window.showDhToast(dom + " copied to the clipboard.");
            } else {
                window.showDhToast("Unable to copy the domain name.", true);
            }
        });
    };

    /**
     * Shared validation + payload builder for the inspect-modal save buttons
     * (ALN-1). Reads the form, validates it, applies the in-memory state
     * update, and returns the submission - NO network I/O here.
     * Returns {ok:false, error} on validation failure, or
     * {ok:true, dom, d, prevState, prevStatus, isVendu, sale, payload,
     * statusVal} on success.
     */
    /**
     * BATCH-1: client-side mirror of the server's _adapt_prices_for_marketplace
     * (same rules: Afternic/Sedo/Dynadot/Unstoppable $20, Spaceship SellerHub
     * SELLERHUB_MIN_OFFER_USD with Min Offer auto-adjust, Atom $100 BIN-only).
     * Used ONLY for the live preview banner - the server adapter is the
     * single source of truth at listing time.
     */
    window._dhMpPreviewAdapt = function (mp, bin, minOffer, shRule) {
        var r = { supported: true, reason: "", min: minOffer, adjusted: false };
        if (!(bin > 0)) { r.supported = false; r.reason = "no Buy Now price"; return r; }
        if (mp === "spaceship") {
            if (bin < shRule) { r.supported = false; r.reason = "Buy Now < $" + Math.round(shRule); return r; }
            var m = Math.min(bin, Math.max(shRule, minOffer));
            r.min = m;
            r.adjusted = minOffer < shRule;
            return r;
        }
        if (mp === "atom") {
            if (bin < 100) { r.supported = false; r.reason = "Buy Now < $100"; return r; }
            return r;
        }
        if (bin < 20) { r.supported = false; r.reason = "Buy Now < $20"; return r; }
        var m2 = Math.min(bin, Math.max(20, minOffer));
        r.min = m2;
        r.adjusted = minOffer < 20;
        return r;
    };

    /**
     * BATCH-1: live preview under the 4 price fields of modal-domain-inspect:
     * (1) a clear alert when Min Offer <= Floor <= Target <= Buy Now is not
     * respected, (2) the effective price per marketplace (SellerHub auto-
     * adjust and skipped marketplaces are clearly flagged).
     */
    window._dhRenderMpPricePreview = function () {
        var box = document.getElementById("inspect-mp-price-preview");
        if (!box) return;
        var minEl = document.getElementById("inspect-min-offer");
        var flrEl = document.getElementById("inspect-floor-price");
        var binEl = document.getElementById("inspect-buy-now");
        var tgtEl = document.getElementById("inspect-target-price");
        if (!minEl || !flrEl || !binEl || !tgtEl) return;
        var minOffer = Number(minEl.value);
        var floorPrice = Number(flrEl.value);
        var buyNow = Number(binEl.value);
        var targetPrice = Number(tgtEl.value);
        var hasAny = [minEl, flrEl, binEl, tgtEl].some(function (e) { return e.value !== ""; });
        if (!hasAny) { box.style.display = "none"; box.innerHTML = ""; return; }
        var shRule = Number(window.CRM_RUNTIME_CONFIG && window.CRM_RUNTIME_CONFIG.sellerhubMinOfferUsd) || 100;
        var html = "";
        if (minOffer > floorPrice || floorPrice > targetPrice || targetPrice > buyNow) {
            html += '<div style="font-size:12px; font-weight:700; color:#dc2626; background:rgba(220,38,38,0.07); border:1px solid rgba(220,38,38,0.35); border-radius:8px; padding:8px 10px; margin-bottom:8px;">'
                + "Invariant not respected: Min Offer (" + (isFinite(minOffer) ? minOffer : 0)
                + ") &lt;= Floor (" + (isFinite(floorPrice) ? floorPrice : 0)
                + ") &lt;= Target (" + (isFinite(targetPrice) ? targetPrice : 0)
                + ") &lt;= Buy Now (" + (isFinite(buyNow) ? buyNow : 0) + ")</div>";
        }
        var names = { afternic: "Afternic", spaceship: "SellerHub (Spaceship)", atom: "Atom",
                      sedo: "Sedo", dynadot: "Dynadot", unstoppable: "Unstoppable" };
        var rows = "";
        ["afternic", "spaceship", "atom", "sedo", "dynadot", "unstoppable"].forEach(function (mp) {
            var a = window._dhMpPreviewAdapt(mp, buyNow, minOffer, shRule);
            var txt;
            if (!a.supported) {
                txt = '<span style="color:#dc2626; font-weight:600;">skipped - ' + a.reason + "</span>";
            } else if (mp === "atom") {
                txt = "BIN $" + Math.round(buyNow);
            } else {
                var flag = a.adjusted
                    ? ' <span style="color:#b45309;">(Min auto-adjusted to $' + Math.round(a.min) + ")</span>"
                    : "";
                txt = "BIN $" + Math.round(buyNow) + " &middot; Min $" + Math.round(a.min) + flag;
            }
            rows += '<div style="font-size:11.5px; padding:2px 0; color:var(--dh-text-main);"><b>' + names[mp] + "</b>: " + txt + "</div>";
        });
        html += '<div style="border:1px solid var(--dh-border, #e2e8f0); border-radius:8px; padding:8px 10px; background:var(--dh-bg-subtle, #f8fafc);">'
            + '<div style="font-size:11px; font-weight:700; color:var(--dh-text-muted); margin-bottom:3px;">Marketplace price preview (effective at listing)</div>'
            + rows + "</div>";
        box.innerHTML = html;
        box.style.display = "block";
    };

    /**
     * BATCH-2: single source of truth for the inspect modal's DNS policy UI.
     * Reads the currently inspected domain from state and renders:
     *   - the "Current NS" summary (never "Default" on a Cloudflare row),
     *   - the "Route DNS" badge,
     *   - the NS lock checkbox: checked AND disabled on Cloudflare (the NS
     *     delegation is managed by the CF zone; the backend forces 403 on
     *     ns_locked=0) with an explanatory note,
     *   - the records checkbox: ALWAYS enabled (even on Cloudflare, it is an
     *     explicit operator toggle) with a dynamic note per policy mode.
     */
    window._dhUpdateInspectDnsPolicyUi = function () {
        var hidden = document.getElementById("inspect-domain-hidden");
        if (!hidden || !hidden.value) return;
        var d = findDomainInState(hidden.value);
        if (!d) return;
        var isCf = window.hasCloudflareNameservers(d);
        var target = window.resolveActiveDnsTarget(d);
        var summary = document.getElementById("inspect-active-ns-summary");
        var badge = document.getElementById("inspect-active-dns-api-badge");
        var nsCb = document.getElementById("inspect-ns-locked-cb");
        var recCb = document.getElementById("inspect-records-unlocked-cb");
        var nsNote = document.getElementById("inspect-ns-lock-policy-note");
        var recNote = document.getElementById("inspect-records-policy-note");
        // Live checkbox state: NS checkbox is clickable on Cloudflare too, with
        // explicit confirmation before unlocking an active Cloudflare zone.
        var confirmFn = (typeof window !== "undefined" && typeof window.confirm === "function")
            ? window.confirm
            : (typeof confirm === "function" ? confirm : null);
        if (isCf && nsCb && !nsCb.checked && nsCb.getAttribute("data-cf-prev-locked") === "1" && confirmFn) {
            var okUnlock = confirmFn(
                "Warning: " + d.domain_name + " uses Cloudflare nameservers (active website). " +
                "Unlocking nameservers allows NS changes (NS Takeover / Restore NS / DNS Manager) and can take your live site offline. Continue?"
            );
            if (!okUnlock) {
                nsCb.checked = true;
            }
        }
        if (nsCb) {
            nsCb.setAttribute("data-cf-prev-locked", nsCb.checked ? "1" : "0");
            nsCb.disabled = false;
        }
        var nsLocked = nsCb ? !!nsCb.checked : window.isDomainNsLocked(d);
        var recordsUnlocked = recCb ? !!recCb.checked : window.canPushRecordsOnActiveNs(d);

        if (summary) summary.textContent =
            "Registrar: " + (d.registrar || "-") + " | Current NS: " +
            (d.current_nameservers || (isCf ? "Cloudflare NS" : "Default"));
        if (badge) badge.textContent = "Route DNS: " + target.provider;

        if (recCb) {
            recCb.disabled = false;
        }
        if (nsNote) {
            if (isCf && nsLocked) {
                nsNote.textContent = "Cloudflare active zone: Nameservers are locked by default to protect your live website. Uncheck to allow NS changes (confirmation required).";
            } else if (isCf) {
                nsNote.textContent = "Warning: Nameservers unlocked on this Cloudflare domain. NS changes (NS Takeover / Restore NS / DNS Manager) are allowed and can take your site offline. Direct DNS-Safe Sales Landers remain blocked (403).";
            } else {
                nsNote.textContent = "";
            }
        }
        if (recNote) {
            var modeNote;
            if (isCf && recordsUnlocked) {
                modeNote = "Cloudflare manual records unlocked: you can add/delete A, CNAME, MX, AAAA, TXT via Cloudflare API. Automatic dns_safe Sales Landers & bulk Catch-All will NOT overwrite your site; Save & Align 6 Marketplaces pushes TXT via Cloudflare API.";
            } else if (isCf) {
                modeNote = "Cloudflare TXT-only mode: Save & Align 6 Marketplaces pushes TXT via Cloudflare API and lists on all 6 marketplaces. Check this box to allow manual A/CNAME/MX edits via Cloudflare API.";
            } else if (nsLocked && !recordsUnlocked) {
                modeNote = "NS locked (TXT-only): verification TXT allowed; check this box to allow manual A/CNAME/MX on " + target.provider + ".";
            } else if (nsLocked) {
                modeNote = "NS locked, manual A/CNAME/MX/TXT allowed on " + target.provider + ".";
            } else {
                modeNote = "Standard mode: full DNS and marketplace management enabled.";
            }
            recNote.textContent = modeNote;
        }
    };

    window._buildCalibrationSubmission = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        if (!dom) return { ok: false, error: "No domain selected." };
        // BATCH-1: no global Min Offer floor anymore - each marketplace
        // enforces its own minimum at listing time (smart adapter: SellerHub
        // auto-adjusts the Min Offer to SELLERHUB_MIN_OFFER_USD, the others
        // to $20 - see the live preview #inspect-mp-price-preview).
        var minOffer = Number(document.getElementById("inspect-min-offer").value) || 0;
        var floorPrice = Number(document.getElementById("inspect-floor-price").value) || minOffer;
        var buyNow = Number(document.getElementById("inspect-buy-now").value) || floorPrice;
        var targetPrice = Number(document.getElementById("inspect-target-price").value) || buyNow;

        if (minOffer < 0 || buyNow <= 0 || targetPrice <= 0) {
            return { ok: false, error: "Buy Now and Target must be positive numbers (Min Offer and Floor >= 0)." };
        }
        if (minOffer > floorPrice || floorPrice > targetPrice || targetPrice > buyNow) {
            return { ok: false, error: "Price invariant not respected: Min Offer <= Floor <= Target <= Buy Now." };
        }

        // Domain Identity, Organization & Notes
        var displayNameVal = String(document.getElementById("inspect-display-name").value || "").trim();
        var folderVal = String(document.getElementById("inspect-folder").value || "").trim();
        var categoryVal = String(document.getElementById("inspect-category").value || "").trim();
        var notesVal = String(document.getElementById("inspect-notes").value || "").trim();
        if (displayNameVal && displayNameVal.toLowerCase() !== String(dom).toLowerCase()) {
            return { ok: false, error: "Display Capitalization must match the domain name (only the casing can differ) - it must be a case variant of " + dom + "." };
        }

        var nsLocked = document.getElementById("inspect-ns-locked-cb").checked ? 1 : 0;
        var recordsUnlocked = document.getElementById("inspect-records-unlocked-cb").checked ? 1 : 0;
        var dnrManualEl = document.getElementById("inspect-dnrater-manual-input");
        var dnrManualRaw = dnrManualEl ? String(dnrManualEl.value || "").trim() : "";
        var dnrManualVal = null;
        if (dnrManualRaw !== "") {
            var dnrManualNum = Number(dnrManualRaw);
            if (!isFinite(dnrManualNum) || dnrManualNum <= 0 || dnrManualNum > 10000000) {
                return { ok: false, error: "Manual BIN estimate must be a number between $1 and $10,000,000." };
            }
            dnrManualVal = Math.round(dnrManualNum * 100) / 100;
        }
        var statusVal = document.getElementById("inspect-status-select").value;

        var isVendu = (statusVal === "Vendu");
        var salePrice = 0;
        var saleChannel = "Outbound";
        var saleMarketplace = "Direct";
        var saleClosing = "Autre";
        var saleDate = "";
        var saleBuyer = "";
        var saleNotes = "";
        if (isVendu) {
            salePrice = Number(document.getElementById("inspect-sale-price").value);
            if (!salePrice || salePrice <= 0) {
                return { ok: false, error: "Sale price is required to record a sale." };
            }
            saleChannel = document.getElementById("inspect-sale-channel").value || "Outbound";
            saleMarketplace = document.getElementById("inspect-sale-marketplace").value || "Direct";
            saleClosing = document.getElementById("inspect-sale-closing").value || "Autre";
            saleDate = document.getElementById("inspect-sale-date").value.trim();
            if (!saleDate) {
                var nowD = new Date();
                var mmD = String(nowD.getMonth() + 1);
                var ddD = String(nowD.getDate());
                if (mmD.length < 2) mmD = "0" + mmD;
                if (ddD.length < 2) ddD = "0" + ddD;
                saleDate = nowD.getFullYear() + "-" + mmD + "-" + ddD;
            }
            saleBuyer = document.getElementById("inspect-sale-buyer").value.trim();
            saleNotes = document.getElementById("inspect-sale-notes").value.trim();
        }

        var d = findDomainInState(dom);
        var prevStatus = d ? d.status : null;
        // Full in-memory snapshot for a clean rollback if the HTTP update fails.
        var prevState = d ? {
            min_offer: d.min_offer, floor_price: d.floor_price,
            buy_now_price: d.buy_now_price, target_price: d.target_price,
            ns_locked: d.ns_locked, records_unlocked: d.records_unlocked,
            effective_ns_locked: d.effective_ns_locked,
            effective_records_unlocked: d.effective_records_unlocked,
            dnrater_bin_usd: d.dnrater_bin_usd, dnrater_note: d.dnrater_note,
            status: d.status,
            display_name: d.display_name || "", folder: d.folder || "",
            category: d.category || "", notes: d.notes || ""
        } : null;
        if (d) {
            d.min_offer = minOffer;
            d.floor_price = floorPrice;
            d.buy_now_price = buyNow;
            d.target_price = targetPrice;
            d.ns_locked = nsLocked;
            d.records_unlocked = recordsUnlocked;
            d.effective_ns_locked = Boolean(nsLocked);
            d.effective_records_unlocked = Boolean(recordsUnlocked);
            if (dnrManualVal !== null) {
                d.dnrater_bin_usd = dnrManualVal;
            }
            d.status = statusVal;
            d.display_name = displayNameVal;
            d.folder = folderVal;
            d.category = categoryVal;
            d.notes = notesVal;
        }

        var payload = {
            domain_name: dom,
            min_offer: minOffer,
            floor_price: floorPrice,
            buy_now_price: buyNow,
            target_price: targetPrice,
            ns_locked: nsLocked,
            records_unlocked: recordsUnlocked,
            display_name: displayNameVal,
            folder: folderVal,
            category: categoryVal,
            notes: notesVal
        };
        if (dnrManualVal !== null) {
            payload.dnrater_bin_usd = dnrManualVal;
        }
        if (!isVendu) {
            payload.status = statusVal;
        }
        return {
            ok: true, dom: dom, d: d, prevState: prevState, prevStatus: prevStatus,
            isVendu: isVendu,
            sale: { salePrice: salePrice, saleChannel: saleChannel, saleMarketplace: saleMarketplace,
                    saleClosing: saleClosing, saleDate: saleDate, saleBuyer: saleBuyer, saleNotes: saleNotes },
            payload: payload, statusVal: statusVal
        };
    };

    /**
     * Rolls back the in-memory domain state from the pre-save snapshot
     * (shared by the save flows - one rollback implementation).
     */
    function _dhRollbackCalibrationState(built) {
        var d = built.d;
        var prevState = built.prevState;
        if (d && prevState) {
            d.min_offer = prevState.min_offer;
            d.floor_price = prevState.floor_price;
            d.buy_now_price = prevState.buy_now_price;
            d.target_price = prevState.target_price;
            d.ns_locked = prevState.ns_locked;
            d.records_unlocked = prevState.records_unlocked;
            d.effective_ns_locked = prevState.effective_ns_locked;
            d.effective_records_unlocked = prevState.effective_records_unlocked;
            d.dnrater_bin_usd = prevState.dnrater_bin_usd;
            d.dnrater_note = prevState.dnrater_note;
            d.status = prevState.status;
            d.display_name = prevState.display_name;
            d.folder = prevState.folder;
            d.category = prevState.category;
            d.notes = prevState.notes;
        }
    }

    window.saveDomainCalibrationToDb = function (andAlign5) {
        // "Save & Align" now lives in saveDomainCalibrationAndAlign5 (one
        // server-orchestrated request); this button is the plain save.
        if (andAlign5) { window.saveDomainCalibrationAndAlign5(); return; }
        var built = window._buildCalibrationSubmission();
        if (!built.ok) {
            window.showDhToast(built.error, true);
            return;
        }
        var dom = built.dom;
        var d = built.d;
        var prevStatus = built.prevStatus;
        var isVendu = built.isVendu;
        var sale = built.sale;

        _runAct("saveCal:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/update", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify(built.payload)
            })
                .then(function (r) {
                    return r.text().then(function (t) {
                        var j = {};
                        try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                        return { ok: r.ok, status: r.status, j: j };
                    });
                })
                .then(function (res) {
                    if (!res.ok || (res.j && res.j.success === false)) {
                        // Non-OK HTTP: roll back the in-memory state, keep the modal open
                        // and surface the backend error (no more silent close).
                        _dhRollbackCalibrationState(built);
                        window.applyPortfolioFilters();
                        window.showDhToast((res.j && res.j.error) || ("Update failed: " + window._dhPlainHttp(res.status) + " The form was not saved."), true);
                        return;
                    }
                    if (isVendu && d) {
                        return fetch("/api/record_sale", {
                            method: "POST",
                            headers: { "Content-Type": "application/json", Accept: "application/json" },
                            body: JSON.stringify({
                                domain_id: d.id,
                                sale_price: sale.salePrice,
                                sale_channel: sale.saleChannel,
                                marketplace: sale.saleMarketplace,
                                closing_method: sale.saleClosing,
                                sale_date: sale.saleDate,
                                buyer_info: sale.saleBuyer,
                                notes: sale.saleNotes
                            })
                        })
                            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
                            .then(function (res) {
                                if (res.ok && res.j && res.j.success !== false) {
                                    d.sale_info = {
                                        sale_price: sale.salePrice,
                                        sale_channel: sale.saleChannel,
                                        marketplace: sale.saleMarketplace,
                                        closing_method: sale.saleClosing,
                                        sale_date: sale.saleDate,
                                        buyer_info: sale.saleBuyer,
                                        notes: sale.saleNotes
                                    };
                                    window.showDhToast("Sale recorded - automatic delisting cascade started for " + dom + ".");
                                    window.applyPortfolioFilters();
                                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                                    // NEVER re-list a sold domain: align5 is deliberately ignored here.
                                    window.closeDhModal("modal-domain-inspect");
                                } else {
                                    if (d) d.status = prevStatus;
                                    window.applyPortfolioFilters();
                                    window.showDhToast((res.j && res.j.error) || "Unable to record the sale.", true);
                                }
                            })
                            .catch(function () {
                                if (d) d.status = prevStatus;
                                window.applyPortfolioFilters();
                                window.showDhToast("Network error while recording the sale.", true);
                            });
                    } else {
                        window.applyPortfolioFilters();
                        window.showDhToast(dom + " updated in portfolio.db.");
                        window.closeDhModal("modal-domain-inspect");
                    }
                })
                .catch(function () {
                    _dhRollbackCalibrationState(built);
                    window.applyPortfolioFilters();
                    window.showDhToast("Network error while saving - the form was not saved.", true);
                });
        }, { label: "Save Changes", domain: dom });
    };

    /* =====================================================================
     * ALN-1: Save & Align 6 Marketplaces - server-orchestrated operation.
     *
     * One request saves the prices AND registers the alignment job on the
     * server (202 + job_id). The browser only TRACKS the job from then on:
     * a refresh / navigation after the server acknowledgement can no longer
     * abort the marketplace work, and any fresh page recovers the running
     * job from GET /api/jobs/active (see _dhRecoverAlignJobs).
     * ===================================================================== */

    window._dhAlignCanonicalMps = ["afternic", "spaceship", "atom", "sedo",
                                   "dynadot", "unstoppable"];
    window._dhAlignDisplay = { afternic: "Afternic", spaceship: "Spaceship",
                               atom: "Atom", sedo: "Sedo", dynadot: "Dynadot",
                               unstoppable: "Unstoppable" };

    // Plain-English labels: technical provider statuses are never shown raw.
    window._dhAlignProviderLabel = function (status) {
        var map = {
            waiting: "Waiting",
            processing: "Processing",
            success: "Synchronized",
            no_change: "No change needed",
            attention: "Needs attention",
            failed: "Needs attention",
            manual: "Manual step needed",
            pending: "Pending",
            skipped: "Skipped"
        };
        return map[status] || "Waiting";
    };

    window._dhAlignProviderTone = function (status) {
        if (status === "success" || status === "no_change" || status === "skipped") return "ok";
        if (status === "failed" || status === "attention") return "warn";
        if (status === "manual") return "warn";
        if (status === "processing") return "busy";
        return "idle";
    };

    window._dhAlignDnsLabel = function (status, detail) {
        var d = String(detail || "");
        if (status === "done") return "Record pushed";
        if (status === "manual") return "Add it manually (details in the Actions tab)";
        if (status === "skipped") return "Not needed";
        if (status === "failed") {
            if (/no change|NO_CHANGE/i.test(d)) return "Already up to date";
            if (/concurrent/i.test(d)) return "DNS update is in progress on your DNS provider";
            return "DNS update needs attention";
        }
        return "Waiting";
    };

    // Per-domain registry of the tracked alignment jobs (survives modal
    // closes; rebuilt after a reload by _dhRecoverAlignJobs).
    window._dhAlignJobs = window._dhAlignJobs || {};

    // ============================================================
    // BATCH-4: OPERATION CENTER - persistent final state + history.
    // Every finished operation (alignment or generic) is recorded in
    // window._dhOpHistory (max 15, newest first) and pointed to by
    // window._dhLastFinishedOp. The pill is NOT hidden when a job ends:
    // it keeps showing the final colored state (SUCCESS / PARTIAL / ERROR)
    // until the user dismisses it (x / _dhDismissOpPill) or a new job
    // starts. After a page reload, _dhRecoverAlignJobs re-hydrates the
    // history from recent_jobs of GET /api/jobs/active (server store).
    // ============================================================
    window._dhOpHistory = window._dhOpHistory || [];
    window._dhLastFinishedOp = window._dhLastFinishedOp || null;
    window._dhOpModalJobId = null;  // job currently displayed in modal-op-progress
    window._dhOpStarting = null;    // pre-202 "Starting Save & Align..." pill state

    window._dhRecordOpHistory = function (jobId, outcome, summary, meta) {
        if (!jobId) return;
        meta = meta || {};
        var norm = (outcome === "success" || outcome === "partial") ? outcome : "error";
        // update in place when the same job is reported twice (recovery)
        for (var i = 0; i < window._dhOpHistory.length; i++) {
            if (window._dhOpHistory[i].jobId === jobId) window._dhOpHistory.splice(i, 1);
        }
        var entry = {
            jobId: jobId,
            domain: meta.domain || null,
            label: meta.label || "Operation",
            outcome: norm,
            summary: summary || "",
            finishedAt: Date.now(),
            lastJob: meta.lastJob || null
        };
        window._dhOpHistory.unshift(entry);
        if (window._dhOpHistory.length > 15) window._dhOpHistory.length = 15;
        window._dhLastFinishedOp = entry;
        // live-refresh the open detail modal when it shows exactly this job
        var m = document.getElementById("modal-op-progress");
        if (window._dhOpModalJobId === jobId && m && m.classList.contains("open")) {
            window._dhSetOpBanner("done", norm, entry.summary);
            window._dhRenderOpHistory();
        }
        window._dhRenderOpPill();
    };

    window._dhDismissOpPill = function () {
        window._dhLastFinishedOp = null;
        window._dhRenderOpPill();
    };

    // Colored status banner at the top of modal-op-progress.
    window._dhSetOpBanner = function (phase, outcome, summary) {
        var modal = document.getElementById("modal-op-progress");
        var b = document.getElementById("op-progress-banner");
        if (!modal || !modal.classList.contains("open") || !b) return;
        var label, cls;
        if (phase === "running") { label = "RUNNING IN BACKGROUND"; cls = "running"; }
        else if (outcome === "success") { label = "SUCCESS"; cls = "success"; }
        else if (outcome === "partial") { label = "PARTIAL \u2014 ATTENTION REQUIRED"; cls = "partial"; }
        else { label = "FAILED \u2014 ERROR"; cls = "error"; }
        b.className = "dh-op-banner dh-op-banner-" + cls;
        b.innerHTML = '<span class="dh-op-banner-label">' + label + "</span>"
            + (summary ? '<span class="dh-op-banner-summary">' + escapeHtml(summary) + "</span>" : "");
        b.style.display = "flex";
    };

    // "Recent Background Operations" list at the bottom of modal-op-progress.
    window._dhRenderOpHistory = function () {
        var box = document.getElementById("op-progress-history");
        if (!box) return;
        var h = window._dhOpHistory || [];
        if (h.length === 0) { box.innerHTML = ""; return; }
        box.innerHTML = '<div class="dh-op-hist-title">Recent Background Operations</div>'
            + h.map(function (e) {
                var tone = (e.outcome === "success") ? "success" : ((e.outcome === "partial") ? "partial" : "error");
                var when = new Date(e.finishedAt).toLocaleTimeString();
                return '<button type="button" class="dh-op-hist-row" '
                    + 'onclick="window._dhOpenFinishedOp(\'' + String(e.jobId).replace(/'/g, "\\'") + '\')">'
                    + '<span class="dh-op-hist-dot dh-op-hist-dot-' + tone + '"></span>'
                    + '<span class="dh-op-hist-label">' + escapeHtml(e.label)
                    + (e.domain ? " \u2014 " + escapeHtml(e.domain) : "") + "</span>"
                    + '<span class="dh-op-hist-when">' + when + "</span></button>";
            }).join("");
    };

    function _dhAlignButton() {
        return document.getElementById("inspect-save-align-btn");
    }

    function _dhSetAlignButton(label) {
        var btn = _dhAlignButton();
        if (!btn) return;
        if (label === null) {
            // Restore: the tracking ended - the button goes back to normal.
            btn.disabled = false;
            btn.textContent = "Save & Align 6 Marketplaces";
            return;
        }
        btn.disabled = true;
        btn.textContent = label;
    }

    // Builds the progress card HTML from a REAL job snapshot (never invented).
    function _dhAlignProgressHtml(dom, job, phase) {
        var prog = (job && job.progress) || null;
        var mps = window._dhAlignCanonicalMps;
        var total = prog ? prog.total : mps.length;
        var completed = prog ? prog.completed : 0;
        var failed = prog ? prog.failed : 0;
        var running = (phase === "running");

        // A provider is "processing" while the job runs and it is the first
        // one (canonical order) that has not reported a terminal state yet.
        var processingSeen = false;
        var rows = mps.map(function (mp) {
            var p = (prog && prog.providers && prog.providers[mp]) || null;
            var st = p ? p.status : "waiting";
            var detail = p ? (p.detail || "") : "";
            if (running && st === "waiting" && !processingSeen) {
                // Only the FIRST not-yet-reached provider shows "Processing"
                // once the previous ones are done - the rest stay "Waiting".
                var earlierDone = mps.slice(0, mps.indexOf(mp)).every(function (m2) {
                    var q = prog && prog.providers && prog.providers[m2];
                    return q && ["success", "no_change", "failed", "attention", "manual", "skipped", "pending"].indexOf(q.status) >= 0;
                });
                if (earlierDone) { st = "processing"; processingSeen = true; }
            }
            var chipCls = "dh-aln-chip dh-aln-" + window._dhAlignProviderTone(st);
            return '<div class="dh-aln-row">'
                + '<span class="dh-aln-name">' + escapeHtml(window._dhAlignDisplay[mp] || mp) + "</span>"
                + '<span class="' + chipCls + '">' + window._dhAlignProviderLabel(st) + "</span>"
                + (detail ? '<span class="dh-aln-detail" title="' + escapeHtml(detail) + '">' + escapeHtml(detail.length > 90 ? detail.slice(0, 90) + "\u2026" : detail) + "</span>" : "")
                + "</div>";
        }).join("");

        var dnsRows = "";
        if (prog && prog.dns && Object.keys(prog.dns).length) {
            dnsRows = '<div class="dh-aln-dns"><div class="dh-aln-dns-title">DNS verification (TXT records)</div>'
                + Object.keys(prog.dns).map(function (mp) {
                    var e = prog.dns[mp];
                    var lbl = window._dhAlignDnsLabel(e.status, e.detail);
                    var tone = (e.status === "done" || /up to date/i.test(lbl)) ? "ok"
                                : (e.status === "manual" || /attention/i.test(lbl)) ? "warn" : "busy";
                    return '<div class="dh-aln-row"><span class="dh-aln-name">'
                        + escapeHtml(window._dhAlignDisplay[mp] || mp) + '</span>'
                        + '<span class="dh-aln-chip dh-aln-' + tone + '">' + lbl + "</span></div>";
                }).join("")
                + "</div>";
        }

        var badge, badgeCls, footer;
        if (phase === "running") {
            badge = "In progress"; badgeCls = "dh-badge dh-badge-listed";
            footer = "Your changes are being processed. You do not need to click again - you can safely refresh or navigate away.";
        } else if (phase === "unknown") {
            badge = "State unknown"; badgeCls = "dh-badge dh-badge-amber";
            footer = "The operation state is unknown (the server may have restarted). Your saved prices are safe - re-running the alignment is safe.";
        } else if (phase === "error") {
            badge = "Error"; badgeCls = "dh-badge dh-badge-amber";
            footer = "The alignment ran into an error. Your prices are saved. You can retry the alignment.";
        } else {
            // done: full or partial success, computed from the REAL steps.
            var res = job ? job.result : null;
            var steps = (res && res.steps) || [];
            var badMps = [];
            var okCount = 0;
            mps.forEach(function (mp) {
                var s = null;
                for (var i = 0; i < steps.length; i++) { if (steps[i].step === "mp_" + mp) s = steps[i]; }
                if (!s || s.status === "ok" || s.status === "skipped") { if (s) okCount++; return; }
                badMps.push(mp);
            });
            if (badMps.length === 0) {
                badge = "Completed"; badgeCls = "dh-badge dh-badge-listed";
                footer = "Your domain is now synchronized across all 6 marketplaces.";
            } else {
                badge = "Needs attention"; badgeCls = "dh-badge dh-badge-amber";
                var names = badMps.map(function (m) { return window._dhAlignDisplay[m] || m; }).join(", ");
                footer = "Your prices were saved. " + okCount + " of 6 marketplaces synchronized successfully. "
                    + badMps.length + " need attention: " + names + ".";
            }
        }

        var retryBtn = "";
        if (phase === "done" || phase === "error" || phase === "unknown") {
            var steps2 = (job && job.result && job.result.steps) || [];
            var retryMps = window._dhAlignCanonicalMps.filter(function (mp) {
                var s = null;
                for (var i = 0; i < steps2.length; i++) { if (steps2[i].step === "mp_" + mp) s = steps2[i]; }
                return s && s.status !== "ok" && s.status !== "skipped";
            });
            if (retryMps.length > 0) {
                retryBtn = '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" '
                    + 'onclick="window._dhRetryFailedAlign(\'' + escapeHtml(dom) + '\', '
                    + JSON.stringify(retryMps).replace(/"/g, "&quot;") + ')">Retry the marketplaces that need attention</button>';
            }
        }

        return '<div class="dh-aln-head">'
            + '<span class="dh-aln-title">Marketplace Alignment</span>'
            + '<span class="' + badgeCls + '">' + badge + "</span></div>"
            + '<div class="dh-aln-sub">' + escapeHtml(dom) + "</div>"
            + '<div class="dh-aln-count">' + completed + " / " + total + " marketplaces aligned"
            + (failed > 0 ? " \u00b7 " + failed + " need attention" : "") + "</div>"
            + '<div class="dh-aln-rows">' + rows + "</div>"
            + dnsRows
            + '<div class="dh-aln-footer">' + footer + "</div>"
            + (retryBtn ? '<div class="dh-aln-retry">' + retryBtn + "</div>" : "");
    }

    // Renders the progress card into every open container that shows this job.
    // AUDIT-UX (2026-11-28): exported to window - the poll/finish/recovery
    // paths call it as window._dhRenderAlignProgress (a local-only function
    // there was a silent TypeError swallowed by the poll .catch, which kept
    // the operation pill hidden and skipped _dhFinishAlignJob).
    window._dhRenderAlignProgress = function (dom, job, phase) {
        var html = _dhAlignProgressHtml(dom, phase === "running" ? job : (job || {}), phase);
        // 1) inspect modal box (only if the modal is open for this domain)
        var box = document.getElementById("inspect-align-progress");
        var hiddenDom = document.getElementById("inspect-domain-hidden");
        if (box && hiddenDom && hiddenDom.value && String(hiddenDom.value).toLowerCase() === String(dom).toLowerCase()) {
            box.innerHTML = html;
            box.style.display = "block";
        }
        // 2) operation detail modal (if open for this job)
        var opBody = document.getElementById("op-progress-body");
        var opDom = document.getElementById("op-progress-domain");
        if (opBody && opDom && opDom.textContent === dom) {
            opBody.innerHTML = html;
        }
        // 3) global operation pill
        window._dhRenderOpPill(dom, job, phase);
        // 4) BATCH-4: live status banner in the operation detail modal
        //    (only when the modal shows exactly this job)
        if (window._dhOpModalJobId && job && job.id === window._dhOpModalJobId) {
            window._dhSetOpBanner(
                phase === "running" ? "running" : "done",
                (job.outcome) || (phase === "done" ? "success" : "error"),
                (job.outcome_summary) || "");
        }
    }

    // Global operation pill (base.html): visible from ANY CRM page while
    // ANY server-side job is running (alignments + sync/drift/bulk/
    // watchlist). Non-blocking: a click opens the detail modal.
    // AUDIT-UX (P7): real server states only - progress numbers appear
    // only when the server provides them (alignments), otherwise an
    // honest "in progress" (never a simulated percentage).
    window._dhRenderOpPill = function (dom, job, phase) {
        var wrap = document.getElementById("dh-op-pill");
        if (!wrap) return;
        var entries = Object.keys(window._dhAlignJobs).map(function (k) { return window._dhAlignJobs[k]; })
            .filter(function (e) { return e && e.jobId && e.phase === "running"; });
        var generic = Object.keys(window._dhOpJobs).map(function (k) {
            var e = window._dhOpJobs[k];
            return (e && e.label) ? { jobId: k, label: e.label, domain: e.domain || null } : null;
        }).filter(Boolean);
        var localOps = Object.keys(window._dhLocalOps || {}).map(function (k) {
            var e = window._dhLocalOps[k];
            return (e && e.label) ? { key: k, label: e.label, domain: e.domain || null } : null;
        }).filter(Boolean);
        var total = entries.length + generic.length + localOps.length;
        if (total === 0) {
            // BATCH-4: PERSISTENT FINAL STATE - when no job is running the
            // pill is NOT hidden: it first shows the pre-202 "Starting"
            // state, then the last finished operation's colored result
            // (SUCCESS / PARTIAL / ERROR) until the user clicks the x
            // (_dhDismissOpPill) or a new job takes over.
            var starting = window._dhOpStarting;
            if (starting) {
                wrap.className = "dh-op-pill";
                wrap.innerHTML = '<span class="dh-op-pill-dot"></span>'
                    + "<span>Starting " + escapeHtml(starting.label)
                    + (starting.domain ? " \u2014 " + escapeHtml(starting.domain) : "") + "\u2026</span>";
                wrap.style.display = "flex";
                return;
            }
            var last = window._dhLastFinishedOp;
            if (last && last.jobId) {
                var tone = (last.outcome === "success") ? "success" : ((last.outcome === "partial") ? "partial" : "error");
                var badge = (tone === "success") ? "SUCCESS" : ((tone === "partial") ? "PARTIAL" : "ERROR");
                wrap.className = "dh-op-pill dh-op-pill-" + tone;
                wrap.innerHTML = '<span class="dh-op-pill-dot dh-op-pill-dot-' + tone + '"></span>'
                    + '<span class="dh-op-pill-badge dh-op-pill-badge-' + tone + '">' + badge + "</span>"
                    + "<span>" + escapeHtml(last.label)
                    + (last.domain ? " \u2014 " + escapeHtml(last.domain) : "")
                    + " \u00b7 " + escapeHtml(last.summary || (tone === "success" ? "Completed" : "Needs attention")) + "</span>"
                    + '<button type="button" class="dh-op-pill-btn" '
                    + 'onclick="window._dhOpenFinishedOp(\'' + String(last.jobId).replace(/'/g, "\\'") + '\')">Details</button>'
                    + '<button type="button" class="dh-op-pill-btn dh-op-pill-close" '
                    + 'onclick="window._dhDismissOpPill()" aria-label="Dismiss result">&times;</button>';
                wrap.style.display = "flex";
                return;
            }
            wrap.className = "dh-op-pill";
            wrap.innerHTML = "";
            wrap.style.display = "none";
            return;
        }
        wrap.className = "dh-op-pill";
        var extra = total > 1 ? " \u00b7 +" + (total - 1) + " more" : "";
        if (entries.length > 0) {
            var e = entries[0];
            var j = e.lastJob || {};
            var prog = j.progress || {};
            wrap.innerHTML = '<span class="dh-op-pill-dot"></span>'
                + "<span>Marketplace Alignment \u2014 " + escapeHtml(e.dom)
                + " \u00b7 " + (prog.completed || 0) + "/" + (prog.total || 6) + extra + "</span>"
                + '<button type="button" class="dh-op-pill-btn" '
                + 'onclick="window._dhOpenOpProgress(\'' + escapeHtml(e.dom) + '\', \'' + e.jobId + '\')">Details</button>';
        } else if (generic.length > 0) {
            var g = generic[0];
            var gDom = g.domain ? " \u2014 " + escapeHtml(g.domain) : "";
            wrap.innerHTML = '<span class="dh-op-pill-dot"></span>'
                + "<span>" + escapeHtml(g.label) + gDom + " \u00b7 in progress" + extra + "</span>"
                + '<button type="button" class="dh-op-pill-btn" '
                + 'onclick="window._dhOpenGenericOpProgress(\'' + g.jobId + '\', \'' + escapeHtml(g.label) + '\', '
                + (g.domain ? "'" + escapeHtml(g.domain) + "'" : "null") + ')">Details</button>';
        } else {
            var lo = localOps[0];
            var loDom = lo.domain ? " \u2014 " + escapeHtml(lo.domain) : "";
            wrap.innerHTML = '<span class="dh-op-pill-dot"></span>'
                + "<span>" + escapeHtml(lo.label) + loDom + " \u00b7 in progress" + extra + "</span>";
        }
        wrap.style.display = "flex";
    };

    window._dhOpenOpProgress = function (dom, jobId) {
        var modal = document.getElementById("modal-op-progress");
        if (!modal) return;
        var opDom = document.getElementById("op-progress-domain");
        if (opDom) opDom.textContent = dom;
        var body = document.getElementById("op-progress-body");
        if (body) body.innerHTML = '<div style="color:var(--dh-text-muted);">Loading the operation state\u2026</div>';
        modal.classList.add("open");
        window._dhOpModalJobId = jobId;
        var entry = window._dhAlignJobs[dom];
        if (entry && entry.lastJob) {
            window._dhRenderAlignProgress(dom, entry.lastJob, entry.phase);
        }
        window._dhSetOpBanner(
            entry ? (entry.phase || "running") : "running",
            (entry && entry.lastJob && entry.lastJob.outcome) || null,
            (entry && entry.lastJob && entry.lastJob.outcome_summary) || "");
        window._dhRenderOpHistory();
        // ensure tracking is alive for this job
        window._dhTrackAlignJob(dom, jobId, "op-modal");
    };

    // AUDIT-UX (P7): detail view for a NON-alignment job (Master Sync,
    // Price Drift Fix, Bulk Marketplace Listing, Watchlist Check, ...).
    // Honest states only: "running" stays "running" (no fake progress),
    // completion / error come from the server.
    window._dhOpenGenericOpProgress = function (jobId, label, domain) {
        var modal = document.getElementById("modal-op-progress");
        if (!modal) return;
        var opDom = document.getElementById("op-progress-domain");
        if (opDom) opDom.textContent = domain ? (label + " \u2014 " + domain) : label;
        var body = document.getElementById("op-progress-body");
        if (body) body.innerHTML = '<div style="color:var(--dh-text-muted);">Running\u2026 The server is working on this operation. You can close this tab: it continues on the server.</div>';
        modal.classList.add("open");
        window._dhOpModalJobId = jobId;
        window._dhSetOpBanner("running", null, "");
        window._dhRenderOpHistory();
        window._dhOpJobs = window._dhOpJobs || {};
        if (!window._dhOpJobs[jobId]) {
            window._dhOpJobs[jobId] = { label: label, domain: domain || null, startedAt: Date.now() };
        }
        window.pollJob(jobId, function (result) {
            var b = document.getElementById("op-progress-body");
            var msg = "Completed.";
            if (result && typeof result === "object") {
                if (result.message) msg = result.message;
                else if (Array.isArray(result.errors) && result.errors.length) {
                    msg = "Finished with " + result.errors.length + " issue(s): " + result.errors.join(" | ");
                }
            }
            if (b) b.innerHTML = '<div style="color:var(--dh-text-muted);">' + escapeHtml(msg) + "</div>";
            if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
        }, function (err) {
            var b = document.getElementById("op-progress-body");
            if (b) b.innerHTML = '<div style="color:#dc2626;">' + escapeHtml(err) + "</div>";
        }, { intervalMs: 2500, timeoutMs: 3600000 });
    };

    // BATCH-4: reopen the full detail of a FINISHED operation from the
    // persistent history (pill "Details" button or the "Recent Background
    // Operations" list). Static replay of the stored job snapshot: the
    // colored banner + the per-marketplace card (6 MP + DNS TXT when the
    // snapshot carries steps) + the history list.
    window._dhOpenFinishedOp = function (jobId) {
        var modal = document.getElementById("modal-op-progress");
        if (!modal) return;
        var entry = null;
        for (var i = 0; i < window._dhOpHistory.length; i++) {
            if (window._dhOpHistory[i].jobId === jobId) { entry = window._dhOpHistory[i]; break; }
        }
        if (!entry && window._dhLastFinishedOp && window._dhLastFinishedOp.jobId === jobId) {
            entry = window._dhLastFinishedOp;
        }
        if (!entry) return;
        var opDom = document.getElementById("op-progress-domain");
        if (opDom) {
            opDom.textContent = entry.domain ? (entry.label + " \u2014 " + entry.domain) : entry.label;
            opDom.style.display = "inline-block";
        }
        window._dhOpModalJobId = jobId;
        // The banner is only rendered while the modal is open (its guard):
        // open the modal BEFORE setting the banner (BATCH-5 live E2E fix).
        modal.classList.add("open");
        var body = document.getElementById("op-progress-body");
        if (body) {
            var job = entry.lastJob || {};
            var res = (job && typeof job.result === "object" && job.result) || {};
            var steps = Array.isArray(res.steps) ? res.steps : [];
            if (steps.length && entry.domain) {
                body.innerHTML = _dhAlignProgressHtml(entry.domain, job, "done");
            } else {
                var msg = (res && (res.message || res.error)) || entry.summary || "The operation completed.";
                body.innerHTML = '<div style="font-size:13px; line-height:1.5; color:var(--dh-text-secondary);">'
                    + escapeHtml(msg) + "</div>";
            }
        }
        window._dhSetOpBanner("done", entry.outcome, entry.summary);
        window._dhRenderOpHistory();
    };

    // Polls one job until terminal, then finalizes (UI + portfolio refresh).
    window._dhPollAlignJob = function (dom, jobId) {
        fetch("/api/jobs/" + encodeURIComponent(jobId), { headers: { Accept: "application/json" } })
            .then(function (r) { return r.text().then(function (t) {
                var j = {};
                try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                return { status: r.status, j: j };
            }); })
            .then(function (res) {
                if (res.status === 401) {
                    // Session expired: base.html already notified + is
                    // redirecting. Stop this poll silently (a 401 is NOT
                    // a server restart, so no "unknown" state is shown).
                    var e401 = window._dhAlignJobs[dom];
                    if (e401 && e401.timer) {
                        window.clearInterval(e401.timer);
                        e401.timer = null;
                    }
                    delete window._dhAlignJobs[dom];
                    window._dhRenderOpPill();
                    return;
                }
                var entry = window._dhAlignJobs[dom];
                if (res.status === 404) {
                    // The server no longer knows this job (e.g. a server
                    // restart cleared the in-memory store). Honest state,
                    // never invented completion.
                    if (entry) entry.phase = "unknown";
                    window._dhRenderAlignProgress(dom, { progress: null }, "unknown");
                    window._dhFinishAlignJob(dom, jobId, "unknown");
                    return;
                }
                var job = res.j;
                if (!job || job.status === "running") {
                    if (entry) { entry.lastJob = job; entry.phase = "running"; }
                    window._dhRenderAlignProgress(dom, job, "running");
                    return;
                }
                if (entry) { entry.lastJob = job; entry.phase = job.status === "done" ? "done" : "error"; }
                window._dhRenderAlignProgress(dom, job, job.status === "done" ? "done" : "error");
                window._dhFinishAlignJob(dom, jobId, job.status === "done" ? "done" : "error");
            })
            .catch(function () {
                /* transient network blip: the next poll retries */
            });
    };

    window._dhFinishAlignJob = function (dom, jobId, kind) {
        var entry = window._dhAlignJobs[dom];
        if (entry && entry.jobId === jobId && entry.timer) {
            window.clearInterval(entry.timer);
            entry.timer = null;
        }
        window._dhAlignSubmitting = false;
        // Only restore the button if the inspect modal is open for this domain.
        var hiddenDom = document.getElementById("inspect-domain-hidden");
        var modalOpen = false;
        var m = document.getElementById("modal-domain-inspect");
        if (m && m.classList.contains("open") && hiddenDom
                && String(hiddenDom.value).toLowerCase() === String(dom).toLowerCase()) {
            modalOpen = true;
        }
        if (modalOpen) _dhSetAlignButton(null);

        var job = entry ? entry.lastJob : null;
        var steps = (job && job.result && job.result.steps) || [];
        var badMps = window._dhAlignCanonicalMps.filter(function (mp) {
            var s = null;
            for (var i = 0; i < steps.length; i++) { if (steps[i].step === "mp_" + mp) s = steps[i]; }
            return s && s.status !== "ok" && s.status !== "skipped";
        });
        if (kind === "unknown") {
            window.showDhToast(dom + " - the operation state is unknown (the server may have restarted). Your prices are saved; re-running the alignment is safe.", true);
        } else if (kind === "error") {
            window.showDhToast(dom + " - the alignment ran into an error. Your prices are saved. You can retry it.", true);
        } else if (badMps.length === 0) {
            window.showDhToast(dom + " - all 6 marketplaces are synchronized.");
        } else {
            var names = badMps.map(function (m2) { return window._dhAlignDisplay[m2] || m2; }).join(", ");
            window.showDhToast(dom + " - your prices were saved. " + badMps.length + " marketplace(s) need attention: " + names + ".", true);
        }
        // BATCH-4: record the finished operation in the persistent Operation
        // Center (colored final pill state + history). The authoritative
        // outcome comes from the server snapshot; the local badMps/kind is
        // only the fallback when the snapshot predates the enrichment.
        var out = (job && job.outcome) || (kind === "done" ? (badMps.length ? "partial" : "success") : "error");
        var sum = (job && job.outcome_summary) || (kind === "unknown"
            ? "State unknown (the server may have restarted). Your prices are saved."
            : (kind === "error" ? "The alignment ran into an error. Your prices are saved."
            : (badMps.length ? badMps.length + " marketplace(s) need attention." : "All 6 marketplaces are synchronized.")));
        window._dhRecordOpHistory(jobId, out, sum, {
            domain: dom,
            label: window._dhJobTypeLabel((job && job.job_type) || "omni_alignment"),
            lastJob: job || null
        });
        window._dhRenderOpPill();
        if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
    };

    window._dhTrackAlignJob = function (dom, jobId, scope) {
        var reg = window._dhAlignJobs;
        var existing = reg[dom];
        if (existing && existing.jobId === jobId) {
            // Same job already tracked: just re-render (e.g. recovery found
            // the job the user started before a reload).
            window._dhPollAlignJob(dom, jobId);
            return;
        }
        if (existing && existing.timer) window.clearInterval(existing.timer);
        var entry = { jobId: jobId, dom: dom, timer: null, phase: "running", lastJob: null };
        reg[dom] = entry;
        entry.timer = window.setInterval(function () { window._dhPollAlignJob(dom, jobId); }, 2500);
        window._dhAlignSubmitting = true;
        var hiddenDom = document.getElementById("inspect-domain-hidden");
        var m = document.getElementById("modal-domain-inspect");
        if (m && m.classList.contains("open") && hiddenDom
                && String(hiddenDom.value).toLowerCase() === String(dom).toLowerCase()) {
            _dhSetAlignButton("Aligning marketplaces\u2026");
        }
        window._dhPollAlignJob(dom, jobId);
    };

    // Recovery: after ANY page load / modal open, ask the server for the
    // alignment jobs that are still running. The browser never owns the
    // lifetime of an accepted operation.
    window._dhRecoverAlignJobs = function (focusDom) {
        var url = "/api/jobs/active" + (focusDom ? "?domain_name=" + encodeURIComponent(focusDom) : "");
        fetch(url, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                var jobs = (data && data.jobs) || [];
                var found = jobs.filter(function (j) { return j.job_type === "omni_alignment" && j.domain; });
                found.forEach(function (j) { window._dhTrackAlignJob(j.domain, j.id, "recovery"); });
                // AUDIT-UX (P7): every OTHER job type (Master Sync, Price
                // Drift Fix, Bulk Marketplace Listing, Watchlist Check,
                // Bulk Lander Update) is recovered too, so the Operation
                // Center never loses a running operation after a refresh.
                // A job already tracked on this page is not polled twice.
                var generic = jobs.filter(function (j) {
                    return j.job_type !== "omni_alignment" && j.id && !window._dhOpJobs[j.id];
                });
                generic.forEach(function (j) {
                    var label = window._dhJobTypeLabel(j.job_type);
                    window._dhOpJobs[j.id] = { label: label, domain: j.domain || null, recovered: true, startedAt: Date.now() };
                    window.pollJob(j.id, function (result) {
                        var msg = (result && result.message) || (label + (j.domain ? " for " + j.domain : "") + " - completed.");
                        window.showDhToast(msg);
                        if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                    }, function (err) {
                        window.showDhToast(label + (j.domain ? " for " + j.domain : "") + " : " + err, true);
                    }, { intervalMs: 2500, timeoutMs: 3600000 });
                });
                // BATCH-4: re-hydrate the persistent history from the
                // server's recent FINISHED jobs (in-memory store). The
                // endpoint returns them finished_at DESC: replay ascending
                // so the most recent ends up first (and becomes
                // _dhLastFinishedOp -> the persistent final pill state).
                var recent = ((data && data.recent_jobs) || []).slice().reverse();
                recent.forEach(function (j) {
                    window._dhRecordOpHistory(j.id,
                        j.outcome || (j.status === "error" ? "error" : "success"),
                        j.outcome_summary || "",
                        { domain: j.domain || null,
                          label: window._dhJobTypeLabel(j.job_type),
                          lastJob: j });
                });
                if (found.length === 0 && generic.length === 0) window._dhRenderOpPill();
            })
            .catch(function () {});
    };

    // Alignment-only (re)start with the saved prices - used by the
    // "Start alignment" state and by "Retry the marketplaces that need
    // attention" (which passes the failed subset only).
    window._dhStartAlignOnly = function (dom, mps) {
        var d = findDomainInState(dom);
        var payload = {
            domain_name: dom,
            marketplaces: mps || window._dhAlignCanonicalMps,
            buy_now_price: d ? d.buy_now_price : undefined,
            floor_price: d ? d.floor_price : undefined,
            min_offer: d ? d.min_offer : undefined
        };
        fetch("/api/omni-list", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.text().then(function (t) {
                var j = {};
                try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                return { status: r.status, j: j };
            }); })
            .then(function (res) {
                if (res.status === 202 && res.j.job_id) {
                    window.showDhToast(dom + " - the alignment has started. It continues on the server even if you leave this page.");
                    window._dhTrackAlignJob(dom, res.j.job_id, "align-only");
                } else if (res.status === 409 && res.j.existing_job_id) {
                    window.showDhToast("This operation is already running - you do not need to start it again.");
                    window._dhTrackAlignJob(dom, res.j.existing_job_id, "align-only");
                } else if (res.status === 429) {
                    window.showDhToast("The server is busy. Please try again shortly.", true);
                } else {
                    window.showDhToast((res.j && res.j.message) || (res.j && res.j.error) || "The alignment could not be started.", true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error while starting the alignment.", true);
            });
    };

    window._dhRetryFailedAlign = function (dom, failedMps) {
        window._dhStartAlignOnly(dom, failedMps);
    };

    // The Save & Align button: ONE server-orchestrated request (save + job
    // registration), immediate button protection, and tracking from the 202.
    window.saveDomainCalibrationAndAlign5 = function () {
        var dom0 = document.getElementById("inspect-domain-hidden");
        var domName = dom0 ? dom0.value : "";
        if (window._dhAlignSubmitting) {
            window.showDhToast("Your alignment is already in progress - you do not need to click again.");
            return;
        }
        var built = window._buildCalibrationSubmission();
        if (!built.ok) {
            window.showDhToast(built.error, true);
            return;
        }
        var dom = built.dom;
        // Sold domains are NEVER re-listed: degrade to the plain save (which
        // records the sale + the delisting cascade) and explain it.
        if (built.isVendu) {
            window.saveDomainCalibrationToDb(false);
            window.showDhToast("The domain is marked sold - the marketplaces are delisted and no alignment is run for sold domains.");
            return;
        }
        window._dhAlignSubmitting = true;
        _dhSetAlignButton("Saving your prices\u2026");
        // BATCH-4: IMMEDIATE feedback on click - before the HTTP 202 arrives,
        // the Operation Center pill already shows the operation is starting.
        window._dhOpStarting = { label: "Save & Align 6 Marketplaces", domain: dom };
        window._dhRenderOpPill();

        var payload = built.payload;
        payload.marketplaces = window._dhAlignCanonicalMps.slice();
        fetch("/api/domains/" + encodeURIComponent(dom) + "/save-and-align", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.text().then(function (t) {
                var j = {};
                try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                return { status: r.status, j: j };
            }); })
            .then(function (res) {
                window._dhOpStarting = null;  // the real job (or an error) now owns the pill
                if (res.status === 202 && res.j.job_id) {
                    window.showDhToast("Your changes have been saved. Marketplace alignment started - it continues on the server even if you refresh or leave this page.");
                    window._dhTrackAlignJob(dom, res.j.job_id, "save-align");
                } else if (res.status === 409 && res.j.existing_job_id) {
                    window.showDhToast("Your changes have been saved. This alignment is already running - you do not need to start it again.");
                    window._dhTrackAlignJob(dom, res.j.existing_job_id, "save-align");
                } else if (res.ok && res.j.saved && res.j.alignment === "not_started") {
                    window._dhAlignSubmitting = false;
                    _dhSetAlignButton("Start alignment");
                    window.showDhToast("Your changes have been saved. The alignment could not start because the server is busy - you can start it again.", true);
                } else if (res.ok && res.j.saved) {
                    window._dhAlignSubmitting = false;
                    _dhSetAlignButton(null);
                    window.applyPortfolioFilters();
                    window.showDhToast("Your changes have been saved.");
                    window.closeDhModal("modal-domain-inspect");
                } else {
                    _dhRollbackCalibrationState(built);
                    window._dhAlignSubmitting = false;
                    _dhSetAlignButton(null);
                    window.applyPortfolioFilters();
                    window.showDhToast((res.j && res.j.error) || ("Save failed: " + window._dhPlainHttp(res.status) + " The form was not saved."), true);
                }
            })
            .catch(function () {
                // No server answer at all: the request may have reached the
                // server (prices saved, job started) or not. Be honest and
                // recover from the server's view instead of guessing.
                window._dhOpStarting = null;
                window._dhAlignSubmitting = false;
                _dhSetAlignButton(null);
                window.showDhToast("No server answer received - checking whether the alignment started anyway\u2026", true);
                window._dhRecoverAlignJobs(dom);
            });
    };

    /**
     * Delete the inspected domain from portfolio.db with the Universal Cascade
     * Delist (Afternic, SellerHub, Atom, Sedo, Dynadot + PurelyMail + mirrors).
     * Backed by POST /api/delete_domain (explicit confirmation required).
     */
    window.deleteDomainFromInspectModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        if (!dom) return;
        var d = findDomainInState(dom);
        if (!d || d.id == null) {
            window.showDhToast("Domain not found in the current portfolio state - reload and retry.", true);
            return;
        }
        var confirmed = window.confirm("Delete " + dom + " from portfolio.db AND automatically delist it from Afternic, SellerHub, Atom, Sedo, Dynadot and PurelyMail? This cannot be undone.");
        if (!confirmed) return;

        var btn = document.getElementById("inspect-delete-domain-btn");
        _runAct("deleteDomain:" + d.id, function () {
            return fetch("/api/delete_domain", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ domain_id: d.id })
            })
                .then(function (r) {
                    return r.text().then(function (t) {
                        var j = {};
                        try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                        return { ok: r.ok, status: r.status, j: j };
                    });
                })
                .then(function (res) {
                    if (res.ok && res.j && res.j.success !== false) {
                        window.showDhToast((res.j && res.j.message) || (dom + " deleted from portfolio.db."));
                        window.closeDhModal("modal-domain-inspect");
                        window.loadPortfolioFromDb();
                    } else {
                        window.showDhToast((res.j && res.j.error) || ("Delete failed: " + window._dhPlainHttp(res.status)), true);
                    }
                })
                .catch(function () {
                    window.showDhToast("Network error while deleting the domain - it was NOT deleted.", true);
                });
        }, { btn: btn, label: "Delete Domain", domain: dom });
    };

    /**
     * Block B: live redirect test of the Sales Page (internal HTTP probe, follows the redirects).
     * Verifies that the domain correctly redirects to the marketplace selected in the popup,
     * and displays the complete redirect chain + the compliance verdict.
     */
    window.testSalesLanderFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var box = document.getElementById("inspect-lander-test-result");
        var btn = document.getElementById("inspect-lander-test-btn");
        if (!dom) return;
        // Read-only: the test verifies the ACTIVE Sales Page stored in
        // portfolio.db (configuration is done in the Actions modal, tab 3).
        var dState = findDomainInState(dom);
        var lander = dState ? String(dState.sales_lander || "none").toLowerCase() : "none";
        box.innerHTML = '<span style="color:var(--dh-text-muted);">Test in progress (HTTP probe of the domain)...</span>';
        _runAct("testLander:" + dom, function () {
            return fetch("/api/domain/" + encodeURIComponent(dom) + "/test_sales_lander", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ lander: lander })
            })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                if (!res || !res.success) {
                    box.innerHTML = '<div style="background:#fef2f2; border:1px solid #fca5a5; border-radius:8px; padding:10px 12px; color:#991b1b; font-size:12px;">' +
                        '<strong>Test failed:</strong> ' + escapeHtml((res && res.error) || "unknown error") + "</div>";
                    return;
                }
                if (res.verdict === "ok") _landerWatchStop(dom);
                box.innerHTML = window._renderLanderDiagnosticCard(res);
                })
                .catch(function () {
                    box.innerHTML = '<span style="color:#dc2626;">Network error during the test.</span>';
                });
        }, { btn: btn, label: "Test Sales Lander", domain: dom });
    };

    /**
     * Block B2: Lifecycle decision (RENEW / REVIEW / DROP) applied immediately
     * via POST /api/typesafe/apply_decision/<domain_id>.
     */
    window.applyDecisionFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var decision = document.getElementById("inspect-decision-select").value;
        _runAct("applyDecision:" + d.id, function () {
            return fetch("/api/typesafe/apply_decision/" + d.id, {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ decision: decision, confidence: Number(d.jev_confidence) || 0.5 })
            })
                .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
                .then(function (res) {
                    if (res.ok && res.j.success) {
                        d.jev_decision = decision;
                        if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                        window.showDhToast(res.j.message || ("Decision " + decision + " recorded for " + dom + "."));
                    } else {
                        window.showDhToast((res.j && res.j.error) || "Unable to apply the decision.", true);
                        document.getElementById("inspect-decision-select").value = (d.jev_decision || "REVIEW");
                    }
                })
                .catch(function () {
                    window.showDhToast("Network error while applying the decision.", true);
                });
        }, { label: "Apply Decision", domain: dom });
    };

    /**
     * DNRater BIN Estimator (on-click only, zero automatic calls):
     * POST /api/domains/<domain>/bin-estimate (the CSRF token is injected
     * automatically by the base.html fetch wrapper). On success the
     * in-memory domain is updated and the table refreshed; on failure
     * (400/401/402/403/404/422/429/502) the previously stored estimate is
     * left untouched and the error is shown in the banner + toast.
     */
    window.runDnraterBinEstimateFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var btn = document.getElementById("btn-inspect-bin-estimate");
        var errEl = document.getElementById("inspect-dnrater-bin-error");
        if ((btn && (btn.disabled || (btn.getAttribute && btn.getAttribute("aria-busy") === "true")))
                || (window._dhInFlight && window._dhInFlight["dnrater:" + dom])) {
            return;
        }
        if (errEl) errEl.textContent = "";
        var runEstimate = function () {
            if (btn) {
                btn.disabled = true;
                if (btn.setAttribute) btn.setAttribute("aria-busy", "true");
                if (btn.classList) btn.classList.add("dh-btn-loading");
                btn.textContent = "Estimating BIN...";
            }
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/bin-estimate", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({})
            })
            .then(function (r) {
                return r.json()
                    .then(function (j) { return { status: r.status, j: j }; })
                    .catch(function () {
                        return { status: r.status, j: { success: false, error: window._dhPlainHttp(r.status) } };
                    });
            })
            .then(function (res) {
                var j = res.j || {};
                if (res.status === 200 && j.success) {
                    d.dnrater_bin_usd = j.dnrater_bin_usd;
                    d.dnrater_estimated_at = j.dnrater_estimated_at;
                    d.dnrater_note = j.dnrater_note;
                    var valEl = document.getElementById("inspect-dnrater-bin-value");
                    var metaEl = document.getElementById("inspect-dnrater-bin-meta");
                    var applyBtn = document.getElementById("btn-inspect-apply-dnrater");
                    if (valEl) valEl.textContent = formatUsd(j.dnrater_bin_usd);
                    if (metaEl) metaEl.textContent = " \u2014 estimated on " + (j.dnrater_estimated_at || "") + (j.dnrater_note ? " \u00b7 " + j.dnrater_note : "");
                    if (applyBtn) applyBtn.style.display = "";
                    var manualIn = document.getElementById("inspect-dnrater-manual-input");
                    if (manualIn) manualIn.value = j.dnrater_bin_usd;
                    if (btn) btn.title = "Live DNRater valuation (costs 30 DNRater coins per lookup)";
                    if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                    if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
                    window.showDhToast("DNRater BIN estimated for " + dom + ": " + formatUsd(j.dnrater_bin_usd) + ".", false);
                } else {
                    var msg = j.error || ("Estimate failed: " + window._dhPlainHttp(res.status));
                    if (j.error_code) msg = "[" + j.error_code + "] " + msg;
                    if (j.x402) {
                        msg += " \u2014 x402 payment: $" + (j.x402.amount_usd != null ? j.x402.amount_usd : "?")
                            + " on " + ((j.x402.accepted_networks || []).join("/") || "supported networks");
                    }
                    if (errEl) errEl.textContent = msg;
                    window.showDhToast("DNRater estimate failed: " + msg, true);
                }
            })
            .catch(function () {
                if (errEl) errEl.textContent = "Network error during the DNRater estimate.";
                window.showDhToast("Network error during the DNRater estimate.", true);
            })
            .finally(function () {
                if (btn) {
                    btn.disabled = false;
                    if (btn.removeAttribute) btn.removeAttribute("aria-busy");
                    if (btn.classList) btn.classList.remove("dh-btn-loading");
                    btn.textContent = (isFinite(Number(d.dnrater_bin_usd)) && Number(d.dnrater_bin_usd) > 0)
                        ? "Re-estimate BIN" : "BIN Estimator";
                }
            });
        };
        if (typeof window._dhRunAction === "function") {
            return window._dhRunAction("dnrater:" + dom, runEstimate, { btn: btn, label: "Estimating BIN...", domain: dom });
        }
        return runEstimate();
    };

    /**
     * BATCH-2: "Save Manual Estimate" - saves the typed value to
     * portfolio.db IMMEDIATELY (POST /bin-estimate {manual_bin}): 0 coins,
     * all TLDs. Updates the in-memory domain + the estimator card.
     */
    window.saveManualBinEstimateFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var inp = document.getElementById("inspect-dnrater-manual-input");
        var errEl = document.getElementById("inspect-dnrater-bin-error");
        var btn = document.getElementById("btn-inspect-manual-dnrater");
        var val = inp ? parseFloat(inp.value) : NaN;
        if (!isFinite(val) || val <= 0 || val > 10000000) {
            if (errEl) errEl.textContent = "Enter a manual estimate between $1 and $10,000,000.";
            window.showDhToast("Manual BIN estimate must be between $1 and $10,000,000.", true);
            return;
        }
        _runAct("manualBin:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/bin-estimate", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ manual_bin: val })
            })
            .then(function (r) {
                return r.json()
                    .then(function (j) { return { status: r.status, j: j }; })
                    .catch(function () {
                        return { status: r.status, j: { success: false, error: window._dhPlainHttp(r.status) } };
                    });
            })
            .then(function (res) {
                var j = res.j || {};
                if (res.status === 200 && j.success) {
                    d.dnrater_bin_usd = j.dnrater_bin_usd;
                    d.dnrater_estimated_at = j.dnrater_estimated_at;
                    d.dnrater_note = j.dnrater_note;
                    var valEl = document.getElementById("inspect-dnrater-bin-value");
                    var metaEl = document.getElementById("inspect-dnrater-bin-meta");
                    var applyBtn = document.getElementById("btn-inspect-apply-dnrater");
                    if (valEl) valEl.textContent = formatUsd(j.dnrater_bin_usd);
                    if (metaEl) metaEl.textContent = " \u2014 estimated on " + (j.dnrater_estimated_at || "") + (j.dnrater_note ? " \u00b7 " + j.dnrater_note : "");
                    if (applyBtn) applyBtn.style.display = "";
                    if (errEl) errEl.textContent = "";
                    window.showDhToast("Manual BIN estimate saved for " + dom + ": " + formatUsd(j.dnrater_bin_usd) + ".", false);
                } else {
                    var msg = j.error || ("Save failed: " + window._dhPlainHttp(res.status));
                    if (j.error_code) msg = "[" + j.error_code + "] " + msg;
                    if (errEl) errEl.textContent = msg;
                    window.showDhToast("Manual BIN estimate failed: " + msg, true);
                }
                if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
            })
            .catch(function () {
                if (errEl) errEl.textContent = "Network error during the manual estimate save.";
                window.showDhToast("Network error during the manual estimate save.", true);
            });
        }, { btn: btn, label: "Save Manual BIN", domain: dom });
    };

    /**
     * BATCH-2: "Apply & Calibrate Matrix" - takes the estimate (manual field
     * first, then the stored DNRater value), fills Buy Now, recalibrates
     * Target (80%) / Floor (55%) / Min Offer (30%) so that
     * Min Offer <= Floor <= Target <= Buy Now, refreshes the marketplace
     * preview and saves IMMEDIATELY to portfolio.db
     * (POST /bin-estimate {manual_bin, apply_to_matrix: true}).
     */
    window.applyDnraterToBuyNow = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var inp = document.getElementById("inspect-dnrater-manual-input");
        var bin = inp ? parseFloat(inp.value) : NaN;
        if (!isFinite(bin) || bin <= 0) bin = Number(d.dnrater_bin_usd);
        if (!isFinite(bin) || bin <= 0) {
            window.showDhToast("No DNRater estimate stored for this domain yet.", true);
            return;
        }
        document.getElementById("inspect-buy-now").value = bin;
        // Client mirror of _calibrate_prices (the server re-computes and is
        // the source of truth - the response recalibrates the state below).
        var bi = bin < 20 ? (Math.round(bin * 100) / 100) : Math.round(bin);
        var floorV = bin >= 20 ? Math.min(bi, Math.max(20, Math.round(bin * 0.55))) : bi;
        var targetV = bin >= 20 ? Math.min(bi, Math.max(floorV, Math.round(bin * 0.80))) : bi;
        var minV = bin >= 20 ? Math.min(floorV, Math.max(20, Math.round(bin * 0.30))) : floorV;
        document.getElementById("inspect-floor-price").value = floorV;
        document.getElementById("inspect-target-price").value = targetV;
        document.getElementById("inspect-min-offer").value = minV;
        if (window._dhRenderMpPricePreview) window._dhRenderMpPricePreview();
        var bodyObj = { manual_bin: bin, apply_to_matrix: true };
        if (d.dnrater_bin_usd != null && Math.abs(Number(d.dnrater_bin_usd) - Number(bin)) < 0.005) {
            bodyObj.preserve_note = true;
        }
        _runAct("applyDnrater:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/bin-estimate", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify(bodyObj)
            })
            .then(function (r) {
                return r.json()
                    .then(function (j) { return { status: r.status, j: j }; })
                    .catch(function () {
                        return { status: r.status, j: { success: false, error: window._dhPlainHttp(r.status) } };
                    });
            })
            .then(function (res) {
                var j = res.j || {};
                if (res.status === 200 && j.success) {
                    d.dnrater_bin_usd = j.dnrater_bin_usd;
                    d.dnrater_estimated_at = j.dnrater_estimated_at;
                    d.dnrater_note = j.dnrater_note;
                    var cp = j.calibrated_prices || {};
                    if (cp.buy_now_price != null) d.buy_now_price = cp.buy_now_price;
                    if (cp.target_price != null) d.target_price = cp.target_price;
                    if (cp.floor_price != null) d.floor_price = cp.floor_price;
                    if (cp.min_offer != null) d.min_offer = cp.min_offer;
                    if (inp) inp.value = j.dnrater_bin_usd;
                    if (window._dhRenderMpPricePreview) window._dhRenderMpPricePreview();
                    window.showDhToast("Matrix calibrated & saved for " + dom + " (BIN " + formatUsd(bin) + ").", false);
                } else {
                    var msg = j.error || ("Calibration failed: " + window._dhPlainHttp(res.status));
                    if (j.error_code) msg = "[" + j.error_code + "] " + msg;
                    window.showDhToast("Matrix calibration failed: " + msg, true);
                }
                if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                if (typeof window.loadPortfolioFromDb === "function") window.loadPortfolioFromDb();
            })
            .catch(function () {
                window.showDhToast("Network error during the matrix calibration.", true);
            });
        }, { label: "Calibrate Price Matrix", domain: dom });
    };

    /**
     * Bloc B5: toggles the "Domain Sale" panel according to the selected status.
     */
    window.onInspectStatusChange = function () {
        var v = document.getElementById("inspect-status-select").value;
        document.getElementById("inspect-sale-panel").style.display = (v === "Vendu") ? "block" : "none";
    };

    /**
     * Bloc B3: renders the list of received offers (portfolio.db data, escapeHtml required).
     */
    /**
     * Keeps the main portfolio table in sync after an offer change:
     * recomputes offers_count / max_offer from offers_list and re-applies
     * the current filters/sort (no full reload).
     */
    function _syncDomainOfferStats(d) {
        if (!d) return;
        var offers = d.offers_list || [];
        d.offers_count = offers.length;
        var mx = 0;
        offers.forEach(function (o) {
            var amt = Number(o.amount || 0);
            if (amt > mx) mx = amt;
        });
        d.max_offer = offers.length ? mx : null;
        if (window.applyPortfolioFilters) window.applyPortfolioFilters();
    }

    window.renderInspectOffersList = function (d) {
        var box = document.getElementById("inspect-offers-list");
        if (!box) return;
        var offers = (d && d.offers_list) || [];
        if (!offers.length) {
            box.innerHTML = '<span style="font-size:12px; color:var(--dh-text-muted);">No offers recorded.</span>';
            return;
        }
        box.innerHTML = offers.map(function (o) {
            var amount = Number(o.amount || 0).toLocaleString("en-US", { maximumFractionDigits: 2 });
            var date = String(o.created_at || "").slice(0, 16).replace("T", " ");
            var line = "US$ " + amount;
            if (o.source) line += " - " + o.source;
            if (o.note) line += " - " + o.note;
            if (date) line += " - " + date;
            return (
                '<div style="display:flex; align-items:center; justify-content:space-between; gap:8px; padding:6px 8px; border:1px solid var(--dh-border); border-radius:8px; margin-bottom:6px; font-size:12px;">' +
                '<span style="color:var(--dh-text-secondary);">' + escapeHtml(line) + "</span>" +
                '<button type="button" class="dh-row-btn" data-offer-id="' + escapeHtml(String(o.id || 0)) + '" onclick="deleteOfferFromModal(this.getAttribute(\'data-offer-id\'))" title="Delete">X</button>' +
                "</div>"
            );
        }).join("");
    };

    /**
     * Bloc B3: add an offer via POST /api/domain/<domain_id>/offers.
     */
    window.addOfferFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var amount = Number(document.getElementById("inspect-offer-amount").value);
        var source = document.getElementById("inspect-offer-source").value.trim();
        var note = document.getElementById("inspect-offer-note").value.trim();
        if (!amount || amount <= 0) {
            window.showDhToast("Offer amount required (> 0).", true);
            return;
        }
        if (!source) {
            window.showDhToast("Source required - where did you receive this offer?", true);
            return;
        }
        fetch("/api/domain/" + d.id + "/offers", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ amount: amount, source: source, note: note })
        })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (res.ok && res.j.success) {
                    window.showDhToast("Offer added: " + source + " - $" + amount);
                    if (res.j.offers && res.j.offers.length) {
                        d.offers_list = res.j.offers;
                    } else {
                        d.offers_list = d.offers_list || [];
                        d.offers_list.unshift({ id: null, amount: amount, source: source, note: note, created_at: new Date().toISOString() });
                    }
                    renderInspectOffersList(d);
                    _syncDomainOfferStats(d);
                    document.getElementById("inspect-offer-amount").value = "";
                    document.getElementById("inspect-offer-source").value = "";
                    document.getElementById("inspect-offer-note").value = "";
                } else {
                    window.showDhToast((res.j && res.j.error) || "Unable to add the offer.", true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error while adding the offer.", true);
            });
    };

    /**
     * Bloc B3: delete an offer via DELETE /api/offer/<oid>.
     */
    window.deleteOfferFromModal = function (oid) {
        oid = Number(oid);
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        if (!window.confirm("Delete this offer?")) return;
        fetch("/api/offer/" + oid, {
            method: "DELETE",
            headers: { "Accept": "application/json" }
        })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (res.ok && res.j.success !== false) {
                    d.offers_list = (d.offers_list || []).filter(function (o) { return o.id !== oid; });
                    renderInspectOffersList(d);
                    _syncDomainOfferStats(d);
                    window.showDhToast("Offer deleted.");
                } else {
                    window.showDhToast((res.j && res.j.error) || "Unable to delete the offer.", true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error while deleting.", true);
            });
    };

    /**
     * Bloc B4: renders the renewal costs by year (portfolio.db data).
     */
    window.renderInspectRenewalYears = function (d) {
        var box = document.getElementById("inspect-renewal-years");
        var totalBox = document.getElementById("inspect-renewal-total");
        if (!box || !totalBox) return;
        var years = (d && d.renewal_cost_years) || [];
        if (!years.length) {
            box.innerHTML = '<span style="color:var(--dh-text-muted);">No costs recorded.</span>';
        } else {
            box.innerHTML = years.map(function (y) {
                var line = "Year " + y.year_number + ": US$ " + Number(y.cost || 0).toLocaleString("en-US", { maximumFractionDigits: 2 });
                if (y.note) line += " - " + y.note;
                return (
                    '<div style="display:flex; align-items:center; gap:8px; padding:2px 0;">' +
                    '<span style="flex:1;">' + escapeHtml(line) + "</span>" +
                    '<button type="button" class="dh-row-btn" style="font-size:11px; padding:2px 8px;" data-year="' + escapeHtml(String(y.year_number || 0)) + '" onclick="editRenewalYearFromModal(this.getAttribute(\'data-year\'))" title="Edit the price or the note">Edit</button>' +
                    '<button type="button" class="dh-row-btn" data-year="' + escapeHtml(String(y.year_number || 0)) + '" onclick="deleteRenewalYearFromModal(this.getAttribute(\'data-year\'))" title="Delete this year">X</button>' +
                    "</div>"
                );
            }).join("");
        }
        var total = 0;
        for (var i = 0; i < years.length; i++) {
            total += Number(years[i].cost || 0);
        }
        totalBox.textContent = total > 0 ? ("Sum of the years (" + years.length + "): US$ " + total.toLocaleString("en-US", { maximumFractionDigits: 2 })) : "";
    };

    /**
     * Block B4: add a renewal year via POST /api/domain/<domain_id>/renewal_costs
     * (upsert by year, then the sum of the displayed years is refreshed automatically).
     */
    window.addRenewalYearFromModal = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var year = Number(document.getElementById("inspect-renewal-year").value);
        var cost = Number(document.getElementById("inspect-renewal-cost").value);
        var note = document.getElementById("inspect-renewal-note").value.trim();
        if (!year || year < 1 || Math.floor(year) !== year) {
            window.showDhToast("Year required (integer >= 1).", true);
            return;
        }
        if (!cost || cost <= 0) {
            window.showDhToast("Cost required (> 0).", true);
            return;
        }
        fetch("/api/domain/" + d.id + "/renewal_costs", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ year_number: year, cost: cost, note: note })
        })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (res.ok && res.j.success) {
                    if (res.j.renewal_costs) d.renewal_cost_years = res.j.renewal_costs;
                    if (res.j.total_renewal_cost != null) d.total_renewal_cost = res.j.total_renewal_cost;
                    renderInspectRenewalYears(d);
                    if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                    document.getElementById("inspect-renewal-year").value = "";
                    document.getElementById("inspect-renewal-cost").value = "";
                    document.getElementById("inspect-renewal-note").value = "";
                    document.getElementById("inspect-renewal-edit-year").value = "";
                    document.getElementById("inspect-renewal-submit-btn").textContent = "Add";
                    window.showDhToast("Year " + year + " recorded: US$ " + cost);
                } else {
                    window.showDhToast((res.j && res.j.error) || "Unable to add the year.", true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error while adding the year.", true);
            });
    };

    /**
     * Block B4: pre-fills the form with an existing year (to correct a price or a note).
     * Submission goes through the same upsert POST /api/domain/<domain_id>/renewal_costs:
     * the existing year is UPDATED in portfolio.db (no duplicate).
     */
    window.editRenewalYearFromModal = function (year) {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var y = null;
        var years = d.renewal_cost_years || [];
        for (var i = 0; i < years.length; i++) {
            if (Number(years[i].year_number) === Number(year)) { y = years[i]; break; }
        }
        if (!y) return;
        document.getElementById("inspect-renewal-year").value = y.year_number;
        document.getElementById("inspect-renewal-cost").value = y.cost;
        document.getElementById("inspect-renewal-note").value = y.note || "";
        document.getElementById("inspect-renewal-edit-year").value = String(year);
        document.getElementById("inspect-renewal-submit-btn").textContent = "Update";
    };

    /**
     * Block B4: delete a year (DELETE /api/renewal_cost/<cid>), direct in portfolio.db.
     */
    window.deleteRenewalYearFromModal = function (year) {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d) return;
        var y = null;
        var years = d.renewal_cost_years || [];
        for (var i = 0; i < years.length; i++) {
            if (Number(years[i].year_number) === Number(year)) { y = years[i]; break; }
        }
        if (!y || y.id == null) {
            window.showDhToast("Year not found - refresh the page and try again.", true);
            return;
        }
        if (!window.confirm("Delete year " + year + " (US$ " + Number(y.cost || 0).toLocaleString("en-US", { maximumFractionDigits: 2 }) + ") ?")) return;
        fetch("/api/renewal_cost/" + Number(y.id), { method: "DELETE", headers: { "Accept": "application/json" } })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (res.ok && res.j.success) {
                    d.renewal_cost_years = res.j.renewal_costs || [];
                    if (res.j.total_renewal_cost != null) d.total_renewal_cost = res.j.total_renewal_cost;
                    renderInspectRenewalYears(d);
                    if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                    window.showDhToast("Year " + year + " deleted from portfolio.db.");
                } else {
                    window.showDhToast((res.j && res.j.error) || "Unable to delete the year.", true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error while deleting the year.", true);
            });
    };

    /**
     * Modal 2: Quick Actions & Adding Records on the Active NS
     */
    window.openDomainActionsModal = function (domainName) {
        var d = findDomainInState(domainName);
        if (!d) return;

        document.getElementById("actions-domain-hidden").value = d.domain_name;
        document.getElementById("actions-modal-domain-title").textContent = d.domain_name;

        var dnsTarget = window.resolveActiveDnsTarget(d);
        var locked = window.isDomainNsLocked(d);
        document.getElementById("actions-modal-ns-target").textContent =
            (locked ? "NS Locked | " : "NS Open | ") + dnsTarget.provider;

        document.getElementById("act-dns-routing-banner").innerHTML =
            "<strong>Active DNS target detected: " + escapeHtml(dnsTarget.provider) + "</strong> (" +
            escapeHtml(d.current_nameservers || "Default NS") + "). " +
            "Every record added here is injected directly onto these nameservers without ever replacing them.";

        document.getElementById("act-checkout-links-box").style.display = "none";
        var lockCb = document.getElementById("adv-transfer-locked-cb");
        if (lockCb) lockCb.checked = d.transfer_locked === undefined || d.transfer_locked === null ? true : Boolean(Number(d.transfer_locked));
        var arCb = document.getElementById("adv-auto-renew-cb");
        if (arCb) arCb.checked = d.auto_renew === undefined || d.auto_renew === null ? true : Boolean(Number(d.auto_renew));
        var kwInput = document.getElementById("adv-sedo-keyword");
        if (kwInput) kwInput.value = d.category || "";
        var catInput = document.getElementById("adv-atom-category");
        if (catInput) catInput.value = d.category || "";
        // Sync with the Inspection popup: the Sales Lander select displays
        // the Sales Page actually stored in portfolio.db (single source
        // of sales_lander, updated by both popups on every application).
        var landerSel = document.getElementById("act-lander-select");
        if (landerSel) {
            var curLander = String(d.sales_lander || "none").toLowerCase() || "none";
            var hasOpt = Array.prototype.some.call(landerSel.options, function (o) { return o.value === curLander; });
            if (hasOpt) landerSel.value = curLander;
        }
        if (window._updateSpaceshipRedirectHint) window._updateSpaceshipRedirectHint(d.domain_name);
        var lnrResBox = document.getElementById("act-lander-result");
        if (lnrResBox) lnrResBox.innerHTML = "";
        // Tab 3 state reset + strict rules: an active Cloudflare website
        // disables the whole Sales Lander switcher (Fail Loud, zero writes),
        // NS Takeover is only offered when NOT Cloudflare AND ns_locked == 0.
        var lnrV2Box = document.getElementById("act-lander-v2-feedback");
        if (lnrV2Box) lnrV2Box.innerHTML = "";
        if (window._applyLanderTabState) window._applyLanderTabState(d.domain_name);
        var eppBox = document.getElementById("adv-epp-code-box");
        if (eppBox) eppBox.style.display = "none";
        var advRes = document.getElementById("adv-marketplace-result");
        if (advRes) advRes.textContent = "";

        if (window.renderActionsCatchallControl) window.renderActionsCatchallControl(d);

        document.getElementById("modal-domain-actions").classList.add("open");
        window.loadLiveDnsZoneForModal();
    };

    window.switchActionModalTab = function (paneId, btnEl) {
        document.querySelectorAll(".dh-action-modal-pane").forEach(function (p) {
            p.style.display = "none";
        });
        var target = document.getElementById(paneId);
        if (target) target.style.display = "block";

        var bar = btnEl ? btnEl.parentNode : null;
        if (bar) {
            bar.querySelectorAll(".dh-subtab-btn").forEach(function (b) {
                b.classList.remove("active");
            });
            btnEl.classList.add("active");
        }
    };

    window.loadLiveDnsZoneForModal = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var tbody = document.getElementById("act-dns-records-tbody");
        var banner = document.getElementById("act-dns-truth-banner");
        if (!dom || !tbody) return;
        if (banner) banner.innerHTML = "";

        tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding:16px; color:var(--dh-text-muted);">Reading the active DNS zone...</td></tr>';

        fetch("/api/domains/" + encodeURIComponent(dom) + "/dns", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (banner) {
                    var parts = [];
                    // Explicit upstream warning (data.warning / data.error)
                    // when the backend reports a problem while reading the zone.
                    if (data && (data.warning || data.error)) {
                        parts.push(
                            '<div style="border:1px solid #fbbf24; background:#fffbeb; border-radius:8px; padding:8px 10px; margin-bottom:6px; font-size:12px; color:#92400e;">' +
                            "<strong>Upstream warning:</strong> " + escapeHtml(String(data.warning || data.error)) +
                            "</div>"
                        );
                    }
                    if (data && data.ns_desync && data.live_nameservers) {
                        parts.push(
                            '<div style="border:1px solid #dc2626; background:#fef2f2; border-radius:8px; padding:8px 10px; margin-bottom:6px; font-size:12px;">' +
                            "<strong style='color:#dc2626;'>NS DESYNC detected:</strong> real NS (live API) = <code>" + escapeHtml(data.live_nameservers) + "</code> / DB = <code>" + escapeHtml(data.db_nameservers || "") + "</code>. The DB is lagging - the real state of the domain has changed.</div>" +
                            '<div style="margin-bottom:6px;"><button type="button" class="dh-btn dh-btn-sm dh-btn-dark" onclick="verifyDomainTruthFromActions()">Sync the DB to the real state + verify</button></div>'
                        );
                    }
                    if (data && data.message) {
                        parts.push(
                            '<div style="border:1px solid #f59e0b; background:#fffbeb; border-radius:8px; padding:8px 10px; margin-bottom:6px; font-size:12px; color:#92400e;">' +
                            "<strong>External zone:</strong> " + escapeHtml(String(data.message)) +
                            " Records are no longer managed via " + escapeHtml(data.provider || "the registrar") + " - they live at the current DNS provider (the one holding the real NS)." +
                            "</div>"
                        );
                    }
                    if (data && data.checked_at) {
                        parts.push('<div style="font-size:11px; color:var(--dh-text-muted); margin-bottom:2px;">Zone + NS verified on ' + escapeHtml(data.checked_at) + " via " + escapeHtml(data.provider || "API") + '. <a href="#!" style="color:var(--dh-emerald-600); font-weight:600;" onclick="verifyDomainTruthFromActions(); return false;">Re-verify</a></div>');
                    }
                    banner.innerHTML = parts.join("");
                }
                var recs = (data && (data.records || data.items)) || [];
                if (!recs.length) {
                    // If an upstream warning is present, the message
                    // points to the banner instead of claiming all is OK.
                    var upstreamWarn = data && (data.warning || data.error);
                    tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding:16px; color:var(--dh-text-muted);">' +
                        ((data && data.message) ? "No records readable via this API - see the banner explanation above (external zone)."
                            : (upstreamWarn ? "No records returned - see the upstream warning in the banner above." : "No records returned or read pending.")) +
                        "</td></tr>";
                    return;
                }
                tbody.innerHTML = recs.map(function (r) {
                    var rtype = r.type || "TXT";
                    var rhost = r.host || r.name || r.subName || "@";
                    var rval = r.value || r.content || r.address || "";
                    return (
                        "<tr>" +
                        "<td><strong>" + escapeHtml(rtype) + "</strong></td>" +
                        "<td><code>" + escapeHtml(rhost) + "</code></td>" +
                        '<td style="word-break:break-all; font-size:12px;">' + escapeHtml(rval) + "</td>" +
                        '<td style="text-align:right;">' +
                        '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-dns-type="' + escapeHtml(rtype) + '" data-dns-host="' + escapeHtml(rhost) + '" data-dns-value="' + escapeHtml(rval) + '" onclick="removeDnsRecordFromBtn(this)">Delete</button>' +
                        "</td>" +
                        "</tr>"
                    );
                }).join("");
            })
            .catch(function () {
                tbody.innerHTML = '<tr><td colspan="4" style="text-align:center; padding:16px; color:var(--dh-text-muted);">DNS zone ready to receive records.</td></tr>';
            });
    };

    /**
     * TRUTH-OF-TIME REPORT RENDERING (real NS + Catch-All DNS + Sales Page).
     */
    function renderTruthReport(el, rep) {
        if (!el) return;
        var b = [];

        // --- NS ---
        var nsLine = "";
        if (rep.ns && rep.ns.live) {
            nsLine = '<div style="font-size:12px;"><strong>Real NS (live):</strong> <code>' + escapeHtml(rep.ns.live) + "</code>" +
                '<span style="color:var(--dh-text-muted); font-size:11px;"> (' + escapeHtml(rep.ns.source || "API") + ")</span></div>";
            if (rep.ns.desync_detected) {
                nsLine += '<div style="font-size:11.5px; font-weight:600; color:' + (rep.ns.synced_now ? "#d97706" : "#dc2626") + ';">' +
                    (rep.ns.synced_now
                        ? "DESYNC detected - DB synced to the real state (it showed: " + escapeHtml(rep.ns.db_before || "?") + "). Trace in dns_audit_logs."
                        : "DESYNC: DB = " + escapeHtml(rep.ns.db_before || "?") + " (not corrected).") +
                    "</div>";
            } else {
                nsLine += '<div style="font-size:11.5px; color:#059669; font-weight:600;">DB up to date - the recorded NS match the real state.</div>';
            }
        } else if (rep.ns && rep.ns.db_before) {
            nsLine = '<div style="font-size:12px;"><strong>NS (DB):</strong> <code>' + escapeHtml(rep.ns.db_before) + "</code>" +
                '<span style="color:var(--dh-text-muted); font-size:11px;"> (' + escapeHtml(rep.ns.source || "not verified live") + ")</span></div>";
        }
        b.push('<div style="border:1px solid var(--dh-border); border-radius:8px; padding:10px 12px; background:#fff; margin-bottom:8px;">' + nsLine + "</div>");

        // --- Catch-All ---
        var caLine;
        if (rep.catchall) {
            var c = rep.catchall;
            var chip = function (name, ok) {
                return '<span style="display:inline-block; margin:0 6px 4px 0; padding:2px 8px; border-radius:10px; font-size:11px; font-weight:700; background:' +
                    (ok ? "#d1fae5" : "#fee2e2") + '; color:' + (ok ? "#059669" : "#dc2626") + ';">' + name + (ok ? " OK" : " KO") + "</span>";
            };
            caLine = '<div style="font-size:12px; font-weight:700;">Catch-All PurelyMail: ' +
                (c.in_purelymail ? "rule present in the account" : "domain ABSENT from the account") + "</div>" +
                '<div style="margin:6px 0 4px;">' + chip("MX", c.passes.mx) + chip("SPF", c.passes.spf) + chip("DKIM", c.passes.dkim) + chip("DMARC", c.passes.dmarc) + "</div>";
            caLine += c.fully_healthy
                ? '<div style="font-size:11.5px; color:#059669; font-weight:600;">Catch-All functional - emails are being delivered. Verified on ' + escapeHtml(c.verified_at || "") + ".</div>"
                : '<div style="font-size:11.5px; color:#dc2626; font-weight:600;">Catch-All NOT functional - the current zone DNS does not point to PurelyMail (emails not delivered). Verified on ' + escapeHtml(c.verified_at || "") + ".</div>";
            if (c.missing && c.missing.length) {
                caLine += '<div style="font-size:11px; color:var(--dh-text-muted); margin-top:4px;">Records to (re)push on the current zone: ' + escapeHtml(c.missing.join(", ")) + "</div>";
            }
        } else {
            caLine = '<div style="font-size:12px; color:var(--dh-text-muted);">Catch-All PurelyMail: not verified (PurelyMail API unavailable or error).</div>';
        }
        b.push('<div style="border:1px solid var(--dh-border); border-radius:8px; padding:10px 12px; background:#fff; margin-bottom:8px;">' + caLine + "</div>");

        // --- Sales Page + alerts ---
        var lp = rep.landing || {};
        var sp = '<div style="font-size:12px;"><strong>Sales Page:</strong> ' +
            (lp.parking_mp ? 'parking page <strong>' + escapeHtml(lp.parking_mp) + "</strong> served via NS delegation" : "no parking NS delegation detected") +
            (lp.atom_premium ? ' | <strong>Listing Atom Premium</strong>' + (lp.atom_premium.ns_ok === true ? " (NS compliant)" : (lp.atom_premium.ns_ok === false ? " (NS NOT compliant)" : " (NS not verifiable)")) : "") +
            "</div>";
        b.push('<div style="border:1px solid var(--dh-border); border-radius:8px; padding:10px 12px; background:#fff; margin-bottom:8px;">' + sp + "</div>");
        if (lp.alerts && lp.alerts.length) {
            b.push('<div style="border:1px solid #f59e0b; background:#fffbeb; border-radius:8px; padding:10px 12px; margin-bottom:8px;">' +
                lp.alerts.map(function (a) {
                    return '<div style="font-size:11.5px; color:#92400e; font-weight:600; margin-bottom:4px;">! ' + escapeHtml(a) + "</div>";
                }).join("") + "</div>");
        }
        if (rep.errors && rep.errors.length) {
            b.push('<div style="font-size:11px; color:var(--dh-text-muted);">Errors during verification: ' + escapeHtml(rep.errors.join(" | ")) + "</div>");
        }
        b.push('<div style="font-size:10.5px; color:var(--dh-text-muted); margin-top:2px;">Verified on ' + escapeHtml(rep.checked_at || "") + " - this verification corrects portfolio.db if the real state has changed.</div>");
        el.innerHTML = b.join("");
    }

    /**
     * TRUTH OF TIME: live verification of a domain (real NS, Catch-All DNS,
     * Sales Page). Corrects portfolio.db server-side in case of drift.
     */
    window.verifyDomainTruth = function (opts) {
        var dom = opts && opts.domainName;
        var el = opts && opts.el;
        if (!dom) return;
        if (el) el.innerHTML = '<span style="font-size:11.5px; color:var(--dh-text-muted);">Live truth verification (real NS + Catch-All DNS + Sales Page)...</span>';
        _runAct("verifyTruth:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/verify_truth", {
            method: "POST",
            headers: { "Accept": "application/json", "Content-Type": "application/json" },
            body: "{}"
        })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                if (!res.ok || !res.j || !res.j.success || !res.j.report) {
                    if (el) el.innerHTML = '<span style="font-size:11.5px; color:#dc2626;">Verification failed: ' + escapeHtml((res.j && res.j.error) || "unknown error") + "</span>";
                    return;
                }
                var rep = res.j.report;
                renderTruthReport(el, rep);
                // If the DB was corrected, update the in-memory state + the displays.
                var d = findDomainInState(dom);
                if (d && rep.ns && rep.ns.live && rep.ns.synced_now) {
                    d.current_nameservers = rep.ns.live;
                    var sum = document.getElementById("inspect-active-ns-summary");
                    if (sum) {
                        sum.textContent = "Registrar: " + (d.registrar || "-") + " | Current NS: " + d.current_nameservers + " (synced to the real state)";
                    }
                }
                if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
            })
            .catch(function () {
                if (el) el.innerHTML = '<span style="font-size:11.5px; color:#dc2626;">Network error during verification.</span>';
            });
        }, { label: "Verify Truth of Time", domain: dom });
    };

    window.verifyDomainTruthFromInspect = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var el = document.getElementById("inspect-truth-report");
        if (!dom || !el) return;
        window.verifyDomainTruth({ domainName: dom, el: el, auto: false });
    };

    window.verifyDomainTruthFromActions = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var el = document.getElementById("act-dns-truth-banner");
        if (!dom || !el) return;
        window.verifyDomainTruth({ domainName: dom, el: el, auto: false });
    };

    window.pushDnsRecordOnActiveNs = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        if (!window._dhSingleFlight("dnsPush", "A DNS push is already in progress. Wait for it to finish.")) return;
        var d = findDomainInState(dom);
        var rtype = document.getElementById("dns-add-type").value;
        var host = document.getElementById("dns-add-host").value.trim() || "@";
        var val = document.getElementById("dns-add-value").value.trim();
        var ttl = parseInt(document.getElementById("dns-add-ttl").value, 10) || 300;

        if (!val) {
            window.showDhToast("Please enter a value for the DNS record.", true);
            return;
        }

        if (d && rtype !== "TXT" && !window.canPushRecordsOnActiveNs(d)) {
            window.showDhToast(
                "This domain has its A/CNAME/MX records protected in portfolio.db. Unlock it first ('Unlock') to add a " + rtype + " record.",
                true
            );
            return;
        }

        var dnsTarget = window.resolveActiveDnsTarget(d);
        _runAct("dnsPush:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/dns", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    domain_name: dom,
                    type: rtype,
                    host: host,
                    value: val,
                    ttl: ttl,
                    route_mode: dnsTarget.mode,
                    keep_nameservers: true
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, status: r.status, j: j || {} };
                    });
                })
                .then(function (out) {
                    window._dhSingleFlightDone("dnsPush");
                    var res = out.j || {};
                    if (!out.ok || res.error || res.success === false) {
                        window.showDhToast("DNS error: " + (res.error || "record not confirmed by the server."), true);
                    } else {
                        window.showDhToast("Record " + rtype + " (" + host + ") added on " + (res.provider || dnsTarget.provider) + " without changing the NS.");
                        document.getElementById("dns-add-value").value = "";
                        window.loadLiveDnsZoneForModal();
                    }
                })
                .catch(function (e) {
                    window._dhSingleFlightDone("dnsPush");
                    window.showDhToast("DNS add request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Push DNS Record", domain: dom });
    };

    window.removeDnsRecordFromActiveNs = function (rtype, host, val) {
        var dom = document.getElementById("actions-domain-hidden").value;
        if (!window._dhSingleFlight("dnsDelete", "A DNS operation is already in progress. Wait for it to finish.")) return;
        _runAct("dnsDelete:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/dns", {
                method: "DELETE",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ type: rtype, host: host, value: val })
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                window._dhSingleFlightDone("dnsDelete");
                if (out.ok && out.data.success !== false) {
                    if (out.data.removed === false) {
                        window.showDhToast("No matching " + rtype + " record found on the zone (already absent?).", true);
                    } else {
                        window.showDhToast("Deleted " + rtype + " record" + (out.data.provider ? " on " + out.data.provider : "") + ".");
                    }
                    window.loadLiveDnsZoneForModal();
                } else {
                    window.showDhToast((out.data && out.data.error) || ("DNS delete failed: " + window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window._dhSingleFlightDone("dnsDelete");
                window.showDhToast("DNS delete request failed: " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Delete DNS Record", domain: dom });
    };

    /**
     * Anti-XSS bridge for the live DNS zone table: the button carries the
     * record fields in data-* attributes (HTML-escaped at render time), so
     * the handler reads them back with getAttribute - no value ever flows
     * through an inline JS string.
     */
    window.removeDnsRecordFromBtn = function (btn) {
        if (!btn) return;
        window.removeDnsRecordFromActiveNs(
            btn.getAttribute("data-dns-type") || "TXT",
            btn.getAttribute("data-dns-host") || "@",
            btn.getAttribute("data-dns-value") || ""
        );
    };

    window.push5MarketplaceTxtOnActiveNs = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        if (!window._dhSingleFlight("txtPush", "A TXT push is already in progress. Wait for it to finish.")) return;
        _runAct("txtPush:" + dom, function () {
            window.showDhToast("Injecting the verification TXTs (.env) onto the active nameservers of " + dom + "...");
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/push-verify-txt", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ keep_nameservers: true })
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                window._dhSingleFlightDone("txtPush");
                if (out.ok && out.data.success !== false) {
                    window.showDhToast("The marketplace TXTs (.env) have been pushed to the active NS of " + dom + ".");
                    window.loadLiveDnsZoneForModal();
                } else {
                    window.showDhToast((out.data && out.data.error) || ("TXT push failed: " + window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window._dhSingleFlightDone("txtPush");
                window.showDhToast("TXT push request failed: " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Push Verification TXTs", domain: dom });
    };

    window.pushPurelymailRecordsOnActiveNs = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var d = findDomainInState(dom);
        if (d && !window.canPushRecordsOnActiveNs(d)) {
            window.showDhToast("Unlock the domain first ('Unlock') if you want to push the 7 PurelyMail records to its current nameservers.", true);
            return;
        }
        if (!window._dhSingleFlight("pmPush", "A PurelyMail push is already in progress. Wait for it to finish.")) return;
        _runAct("pmPush:" + dom, function () {
            window.showDhToast("Pushing the 7 PurelyMail records (.env) onto the active nameservers of " + dom + "...");
            return fetch("/api/purelymail/setup", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ domain_name: dom, keep_nameservers: true })
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d2) {
                    return { ok: r.ok, code: r.status, data: d2 || {} };
                });
            })
            .then(function (out) {
                window._dhSingleFlightDone("pmPush");
                if (out.ok && out.data.success !== false) {
                    window.showDhToast("PurelyMail configured on " + dom + ".");
                    window.loadLiveDnsZoneForModal();
                } else {
                    window.showDhToast((out.data && out.data.error) || ("PurelyMail setup failed: " + window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window._dhSingleFlightDone("pmPush");
                window.showDhToast("PurelyMail setup request failed: " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Push PurelyMail DNS", domain: dom });
    };

    /**
     * Renders the PurelyMail Catch-All on/off selector in the Actions popup.
     * Reflects the reality (configured rule + verified DNS health) and blocks on Cloudflare.
     */
    window.renderActionsCatchallControl = function (d) {
        var toggle = document.getElementById("act-catchall-toggle");
        var stateEl = document.getElementById("act-catchall-state");
        if (!toggle || !stateEl || !d) return;
        var dnsTarget = window.resolveActiveDnsTarget(d);
        var isCf = window.hasCloudflareNameservers(d) || dnsTarget.mode === "cloudflare";
        toggle.disabled = isCf;
        if (isCf) {
            toggle.checked = false;
            stateEl.innerHTML = '<span style="color:#f87171;">Managed by Cloudflare - Catch-All blocked (your Cloudflare zone manages its own emails).</span>';
            return;
        }
        var st = String(d.catchall_status || "").trim();
        var configured = st === "Active" || st === "Pending DNS" || st === "Manual DNS" ||
            !!d.pm_synced || !!(d.pm_dns && d.pm_dns.in_purelymail);
        toggle.checked = configured;
        var html = configured
            ? '<span style="color:#059669;">Active</span>'
            : '<span style="color:var(--dh-text-muted);">Disabled / not configured</span>';
        var pm = d.pm_dns || null;
        if (configured && pm && pm.last_synced_at) {
            html += pm.fully_healthy
                ? ' <span style="color:#059669; font-size:10.5px;">| DNS OK</span>'
                : ' <span style="color:#d97706; font-size:10.5px;">| DNS KO (emails not delivered)</span>';
        }
        if (dnsTarget.mode === "atom") {
            html += ' <span style="color:#f59e0b; font-size:10.5px;">| Atom zone: push the 7 records manually in the Atom console</span>';
        }
        stateEl.innerHTML = html;
    };

    window.toggleCatchallFromActions = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var d = findDomainInState(dom);
        if (!d || d.id == null) {
            window.showDhToast("Domain not found in the local state.", true);
            return;
        }
        var toggle = document.getElementById("act-catchall-toggle");
        if (!toggle) return;
        var wantOn = toggle.checked;
        _runAct("catchall:" + dom, function () {
            toggle.disabled = true;
            window.showDhToast((wantOn ? "Activation" : "Deactivation") + " of the PurelyMail Catch-All on " + dom + "...");
            return fetch("/api/purelymail/" + (wantOn ? "enable" : "disable") + "/" + d.id, {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(wantOn ? {} : { remove_dns: true })
        })
            .then(function (r) { return r.json().then(function (j) { return { ok: r.ok, j: j }; }); })
            .then(function (res) {
                toggle.disabled = false;
                if (res.j && res.j.success) {
                    window.showDhToast("Catch-All PurelyMail " + (wantOn ? "activated" : "deactivated") + " on " + dom + ".");
                    // Immediate local update (no race): the toggle and the
                    // portfolio table reflect the new state before the
                    // background refresh comes back.
                    d.catchall_status = wantOn ? "Active" : "Disabled";
                    d.pm_synced = wantOn;
                    toggle.checked = wantOn;
                    if (window.renderActionsCatchallControl) window.renderActionsCatchallControl(d);
                    if (window.applyPortfolioFilters) window.applyPortfolioFilters();
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                } else {
                    toggle.checked = !wantOn;
                    window.showDhToast("Failed: " + ((res.j && res.j.error) || "unknown error"), true);
                }
            })
            .catch(function (e) {
                toggle.disabled = false;
                toggle.checked = !wantOn;
                window.showDhToast("Network error: " + e, true);
            });
        }, { label: "PurelyMail Catch-All", domain: dom });
    };

    window.executeOmniListFromModal = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var mps = [];
        document.querySelectorAll(".omni-mp-cb:checked").forEach(function (cb) {
            mps.push(cb.value);
        });
        if (!mps.length) {
            window.showDhToast("Select at least one marketplace.", true);
            return;
        }
        window.alignSingleDomain6Marketplaces(dom, mps);
    };

    /**
     * 6/6 Omni-List orchestrator: Afternic, SellerHub (Spaceship), Atom, Sedo,
     * Dynadot AND Unstoppable Domains. `targetMps` is an optional array of
     * marketplace keys; when omitted, all 6 marketplaces are targeted
     * (Unstoppable is included by default in the orchestration payload).
     * window.alignSingleDomain5Marketplaces stays a strict alias of this
     * function for backward compatibility with legacy call sites.
     */
    window.alignSingleDomain6Marketplaces = function (domainName, targetMps) {
        var d = findDomainInState(domainName) || { domain_name: domainName };
        var resBox = document.getElementById("act-omnilist-result");
        _runAct("omniStart:" + domainName, function () {
            if (resBox) resBox.textContent = "Omni-List starting for " + domainName + " (current NS preserved)...";
            window.showDhToast("Omni-List starting for " + domainName + " (current NS preserved)...");

            return fetch("/api/omni-list", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                domain_name: domainName,
                marketplaces: Array.isArray(targetMps) ? targetMps : ["afternic", "spaceship", "atom", "sedo", "dynadot", "unstoppable"],
                buy_now_price: d.buy_now_price,
                floor_price: d.floor_price,
                min_offer: d.min_offer,
                keep_nameservers: true
            })
        })
            .then(function (r) { return r.text().then(function (t) {
                var j = {};
                try { j = t ? JSON.parse(t) : {}; } catch (e) { j = {}; }
                return { status: r.status, j: j };
            }); })
            .then(function (res) {
                if (res.status === 202 && res.j.job_id) {
                    window.showDhToast(domainName + " - the alignment has started. It continues on the server even if you refresh or leave this page.");
                    if (resBox) resBox.textContent = "Omni-List started - live progress: see the operation indicator (bottom right) or re-open this tab.";
                    window._dhTrackAlignJob(domainName, res.j.job_id, "omni-list");
                } else if (res.status === 409 && res.j.existing_job_id) {
                    window.showDhToast("This operation is already running for " + domainName + " - you do not need to start it again.");
                    if (resBox) resBox.textContent = "An identical alignment is already running - its live progress is in the operation indicator.";
                    window._dhTrackAlignJob(domainName, res.j.existing_job_id, "omni-list");
                } else if (res.status === 429) {
                    window.showDhToast("The server is busy. Please try again shortly.", true);
                    if (resBox) resBox.textContent = "Server busy - please try again shortly.";
                } else if (res.j && (res.j.error || res.j.success === false)) {
                    window.showDhToast("Omni-List: " + (res.j.message || res.j.error), true);
                    if (resBox) resBox.textContent = "Error: " + (res.j.message || res.j.error);
                } else {
                    window.showDhToast("Omni-List: " + window._dhPlainHttp(res.status), true);
                    if (resBox) resBox.textContent = window._dhPlainHttp(res.status) + " The Omni-List was NOT started.";
                }
            })
            .catch(function (e) {
                window.showDhToast("Omni-List request failed: " + (e && e.message ? e.message : e), true);
                if (resBox) resBox.textContent = "Network error - checking whether the Omni-List started anyway...";
                window._dhRecoverAlignJobs(domainName);
            });
        }, { showPill: false, label: "Omni-List", domain: domainName });
    };
    // Strict backward-compatibility alias (the 6/6 orchestrator above).
    window.alignSingleDomain5Marketplaces = window.alignSingleDomain6Marketplaces;

    /**
     * Phase 7: preview of the domain sovereign sales page
     * (authenticated route /lander/<domain>, served by the Redirect Engine in production)
     */
    window.previewSovereignLanderFromModal = function () {
        var hidden = document.getElementById("actions-domain-hidden");
        var dom = hidden ? hidden.value : "";
        if (!dom) {
            window.showDhToast("No domain selected for the lander preview", true);
            return;
        }
        window.open("/lander/" + encodeURIComponent(dom), "_blank");
    };

    window.executeSwitchLanderFromModal = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var d = findDomainInState(dom);
        var lander = document.getElementById("act-lander-select").value;

        // Strict Cloudflare guard (frontend mirror of the backend 403
        // blocked_cloudflare): an active Cloudflare website never accepts a
        // Sales Lander - Fail Loud, zero writes.
        if (d && window.hasCloudflareNameservers(d)) {
            if (window._applyLanderTabState) window._applyLanderTabState(dom);
            window.showDhToast("Active Cloudflare website - Sales Landers are disabled to protect your site. Use Save & Align 6 Marketplaces for TXT verification or Tab 1 for manual DNS records.", true);
            return;
        }

        // NS Takeover: only sent when the explicit opt-in checkbox is checked
        // (dns_safe stays the default; the backend remains the single decider).
        var takeoverCb = document.getElementById("act-lander-ns-takeover");
        var landerStrategy = (takeoverCb && takeoverCb.checked) ? "ns_takeover" : "dns_safe";
        if (landerStrategy === "ns_takeover" && d) {
            var caActive = (typeof window.isCatchallActive === "function")
                ? window.isCatchallActive(d)
                : (String(d.catchall_status || "").toLowerCase() === "active");
            if (caActive) {
                var okCa = window.confirm(
                    "PurelyMail Catch-All is currently ACTIVE on " + dom + ". " +
                    "Switching to marketplace nameservers (" + lander + ") will disable Catch-All and suspend registrar TXT verification records until you restore original NS. Continue?"
                );
                if (!okCa) return;
            }
        }

        // No other pre-blocking on the frontend: the backend is the single
        // decider (logic per registrar: native 301 without writing records,
        // or sales records). Any errors surface in the toast.
        if (!window._dhSingleFlight("landerSwitch", "A Sales Page change is already in progress. Wait for it to finish.")) return;

        function handleLanderApplied(res) {
            // Structured contract render (lander_status / https_mode /
            // commission_note / steps[] + Fail Loud red alert on
            // blocked_forwarding_lock with blocking_lock.reason + manual_action).
            if (window._renderLanderV2Result) window._renderLanderV2Result(res || {});
            if (res && res.success === false) {
                window.showDhToast("Sales Page : " + (res.error || "update failed"), true);
                if (res.lander_status === "blocked_forwarding_lock") {
                    var bl = res.blocking_lock || {};
                    window.showDhToast("FAIL LOUD: registrar lock detected (blocking_lock.reason = " + (bl.reason || "unknown") + "). The red alert in Tab 3 contains the exact manual action.", true);
                }
                return;
            }
            if (d) {
                d.sales_lander = (lander === "none" ? "" : lander);
                if (res && res.current_nameservers !== undefined) d.current_nameservers = res.current_nameservers;
                if (res && res.base_nameservers !== undefined) d.base_nameservers = res.base_nameservers;
                if (res && res.catchall_status !== undefined) d.catchall_status = res.catchall_status;
                if (res && res.lander_delivery_mode) d.lander_delivery_mode = res.lander_delivery_mode;
                if (res && res.lander_ns_provider !== undefined) d.lander_ns_provider = res.lander_ns_provider;
                if (res && res.lander_active_label) d.lander_active_label = res.lander_active_label;
                if (res && res.catchall_impacted_by_ns !== undefined) d.catchall_impacted_by_ns = Boolean(res.catchall_impacted_by_ns);
            }
            if (window._applyLanderTabState) window._applyLanderTabState(dom);
            if (window.renderActionsCatchallControl && d) window.renderActionsCatchallControl(d);
            if (window.applyPortfolioFilters) window.applyPortfolioFilters();
            if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
            if (res && res.catchall_disabled_warning) {
                window.showDhToast(res.catchall_disabled_warning, false, { tone: "partial", durationMs: 6500 });
            }
            var manualSteps = ((res && res.steps) || []).filter(function (st) { return st && st.status === "manual"; });
            var lnrBox = document.getElementById("act-lander-result");
            if (lnrBox) {
                if (manualSteps.length) {
                    lnrBox.innerHTML = manualSteps.map(function (st) {
                        return '<div style="background:rgba(217,119,6,.10); border:1px solid rgba(217,119,6,.45); border-radius:8px; padding:10px 12px; margin-bottom:10px; line-height:1.65;"><b style="color:#d97706;">Manual step required:</b><br>' + escapeHtml(st.detail || "") + '</div>';
                    }).join("");
                } else {
                    lnrBox.innerHTML = "";
                }
            }
            if (lander === "none") {
                _landerWatchStop(dom);
                window.showDhToast((res && res.message) || ("Sales Page cleared on " + dom + "."));
            } else {
                window.showDhToast((res && res.message) || ("Sales Page '" + lander + "' applied on " + dom + " - automatic verification in progress..."));
                _landerWatch(dom, lander, "act-lander-result");
            }
            if (window._updateSpaceshipRedirectHint) window._updateSpaceshipRedirectHint(dom);
        }

        _runAct("landerSwitch:" + dom, function () {
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/lander", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ domain_name: dom, lander: lander, keep_nameservers: landerStrategy === "dns_safe", async_job: true, strategy: landerStrategy, allow_ns_change: landerStrategy === "ns_takeover" })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, status: r.status, j: j || {} };
                    });
                })
                .then(function (out) {
                    window._dhSingleFlightDone("landerSwitch");
                    var res = out.j || {};
                    if (out.status === 202 && res.job_id) {
                        window.showDhToast("Sales Page '" + lander + "' started for " + dom + "...");
                        if (typeof window.pollJob === "function") {
                            window.pollJob(res.job_id, function (result) {
                                handleLanderApplied(result || { lander: lander, steps: [] });
                            }, function (err) {
                                window.showDhToast("Sales Page : " + err, true);
                            }, { label: "Switch Sales Lander", domain: dom });
                        }
                        return;
                    }
                    if (out.status === 409 && res.existing_job_id) {
                        window.showDhToast("A Sales Page update is already running for " + dom + ".");
                        if (typeof window.pollJob === "function") {
                            window.pollJob(res.existing_job_id, function (result) {
                                handleLanderApplied(result || { lander: lander, steps: [] });
                            }, function (err) {
                                window.showDhToast("Sales Page : " + err, true);
                            }, { label: "Switch Sales Lander", domain: dom });
                        }
                        return;
                    }
                    if (!out.ok || res.error || res.success === false) {
                        window.showDhToast("Sales Page : " + (res.error || window._dhPlainHttp(out.status)), true);
                    } else {
                        handleLanderApplied(res);
                    }
                })
                .catch(function (e) {
                    window._dhSingleFlightDone("landerSwitch");
                    window.showDhToast("Sales Page request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { showPill: false, label: "Switch Sales Lander", domain: dom });
    };

    /**
     * Generates the direct payment links via the backend (SEDO_PARTNER_ID read from .env / app_settings)
     */
    window.generateDomainCheckoutLink = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var d = findDomainInState(dom) || {};
        var box = document.getElementById("act-checkout-links-box");
        var shInput = document.getElementById("checkout-sellerhub-url");
        var sedoInput = document.getElementById("checkout-sedo-url");

        var cid = String(window.CRM_RUNTIME_CONFIG.sedoPartnerId || "").trim();
        var fallbackSedoUrl =
            "https://www.sedo.com/commerce/offer?domain=" + encodeURIComponent(dom) +
            (cid ? "&campaignId=" + encodeURIComponent(cid) : "");

        if (sedoInput) sedoInput.value = fallbackSedoUrl;
        if (shInput) {
            shInput.value = "Generating the SellerHub link...";
            shInput.placeholder = "";
        }
        if (box) box.style.display = "block";

        fetch("/api/sellerhub/checkout-link", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ domain_name: dom, base_price: d.buy_now_price })
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (j) {
                    return { ok: r.ok, status: r.status, j: j || {} };
                });
            })
            .then(function (out) {
                var res = out.j || {};
                if (res.sedo_partner_link && sedoInput) {
                    sedoInput.value = res.sedo_partner_link;
                }
                if (out.ok && res.success !== false && res.url) {
                    if (shInput) shInput.value = res.url;
                } else {
                    var errMsg = res.error || "SellerHub checkout link unavailable (" + window._dhPlainHttp(out.status) + ")";
                    if (shInput) {
                        shInput.value = "";
                        shInput.placeholder = "Error: " + errMsg;
                    }
                    window.showDhToast("Checkout Link: " + errMsg, true);
                }
            })
            .catch(function (e) {
                var errMsg = "Network error while generating SellerHub checkout link: " + (e && e.message ? e.message : e);
                if (shInput) {
                    shInput.value = "";
                    shInput.placeholder = "Error: " + errMsg;
                }
                window.showDhToast(errMsg, true);
            });
    };

    window.copyInputToClipboard = function (inputId) {
        var el = document.getElementById(inputId);
        if (!el) return;
        navigator.clipboard.writeText(el.value).then(function () {
            window.showDhToast("Link copied to the clipboard.");
        });
    };

    // ==================== ADD DOMAIN ASSISTANT (3 steps) ====================
    var _addDetected = null; // result of the detection (step 1)

    function _addStep(n) {
        for (var i = 1; i <= 3; i++) {
            var p = document.getElementById('add-step-' + i);
            var f = document.getElementById('add-footer-step' + i);
            var b = document.getElementById('add-step-badge-' + i);
            if (p) p.style.display = (i === n) ? '' : 'none';
            if (f) f.style.display = (i === n) ? 'flex' : 'none';
            if (b) {
                b.style.background = (i === n) ? 'var(--dh-emerald-600)' : 'var(--dh-border, #e2e8f0)';
                b.style.color = (i === n) ? '#fff' : 'var(--dh-text-muted)';
            }
        }
    }

    window.openAddDomainModal = function (initialMode) {
        var cfg = window.CRM_RUNTIME_CONFIG || {};
        document.getElementById('add-domain-name').value = '';
        document.getElementById('add-domain-registrar').value = '';
        document.getElementById('add-domain-expiry').value = '';
        document.getElementById('add-domain-ns').value = '';
        document.getElementById('add-domain-min').value = '';
        document.getElementById('add-domain-floor').value = '';
        document.getElementById('add-domain-bin').value = cfg.defaultBuyNowUsd || '';
        document.getElementById('add-domain-target').value = '';
        document.getElementById('add-domain-detected').style.display = 'none';
        document.getElementById('add-cf-warning').style.display = 'none';
        document.getElementById('add-domain-ns-locked').checked = false;
        document.getElementById('add-domain-catchall').checked = true;
        var checks = document.querySelectorAll('.add-mp-check');
        for (var i = 0; i < checks.length; i++) checks[i].checked = true;
        var keep = document.querySelector('input[name="add-ns-strategy"][value="keep"]');
        if (keep) keep.checked = true;
        document.getElementById('add-result-steps').innerHTML = '';
        document.getElementById('add-result-manual').style.display = 'none';
        document.getElementById('add-watch-box').innerHTML = '';
        document.getElementById('add-result-actions').innerHTML = '';
        document.getElementById('add-result-domain').textContent = '';
        _addDetected = null;
        if (window._landerWatchStopAll) window._landerWatchStopAll();
        _addStep(1);
        // ---- Phase 3B-1 : Import Center reset (paste / csv / discover) ----
        window._IMPORT_PREVIEW = { paste: null, csv: null };
        _IMPORT_DISCOVER_ITEMS = [];
        var ipt = document.getElementById('import-paste-text');
        if (ipt) ipt.value = '';
        var ipu = document.getElementById('import-paste-update-cb');
        if (ipu) ipu.checked = false;
        var ipc = document.getElementById('import-paste-commit-btn');
        if (ipc) ipc.disabled = true;
        var ips = document.getElementById('import-paste-summary');
        if (ips) ips.innerHTML = '';
        var iptb = document.getElementById('import-paste-preview-tbody');
        if (iptb) iptb.innerHTML = '';
        var icf = document.getElementById('import-csv-file');
        if (icf) icf.value = '';
        var icu = document.getElementById('import-csv-update-cb');
        if (icu) icu.checked = false;
        var ics = document.getElementById('import-csv-summary');
        if (ics) ics.innerHTML = '';
        var ictb = document.getElementById('import-csv-preview-tbody');
        if (ictb) ictb.innerHTML = '';
        var icc = document.getElementById('import-csv-commit-btn');
        if (icc) icc.disabled = true;
        var ids = document.getElementById('import-discover-summary');
        if (ids) ids.innerHTML = 'No scan yet.';
        var idtb = document.getElementById('import-discover-tbody');
        if (idtb) idtb.innerHTML = '';
        var idsa = document.getElementById('import-discover-select-all');
        if (idsa) idsa.checked = false;
        var idcb = document.getElementById('import-discover-commit-btn');
        if (idcb) idcb.disabled = true;
        window.switchAddModalMode(initialMode || 'single');
        document.getElementById('modal-add-domain').classList.add('open');
    };

    // ============ ADD MODAL : 4 IMPORT CENTER TABS (Phase 3B-1) ============
    var _IMPORT_DISCOVER_ITEMS = [];

    window.switchAddModalMode = function (mode) {
        if (mode !== 'paste' && mode !== 'csv' && mode !== 'discover') mode = 'single';
        var tabs = document.querySelectorAll('#add-mode-tabs [data-add-mode]');
        for (var i = 0; i < tabs.length; i++) {
            var on = tabs[i].getAttribute('data-add-mode') === mode;
            if (on) tabs[i].classList.add('active');
            else tabs[i].classList.remove('active');
        }
        var panels = document.querySelectorAll('#add-mode-single, #add-mode-paste, #add-mode-csv, #add-mode-discover');
        for (var j = 0; j < panels.length; j++) {
            panels[j].style.display = (panels[j].id === 'add-mode-' + mode) ? '' : 'none';
        }
        var fs = document.getElementById('add-footer-single');
        if (fs) fs.style.display = (mode === 'single') ? 'contents' : 'none';
        var fc = document.getElementById('add-close-common-btn');
        if (fc) fc.style.display = (mode === 'single') ? 'none' : '';
    };

    window.detectNewDomainRdap = function () {
        var dom = document.getElementById('add-domain-name').value.trim().toLowerCase();
        if (!dom) {
            window.showDhToast('Enter a domain name to detect.', true);
            return;
        }
        window.showDhToast('Live detection for ' + dom + ' (RDAP + connected API accounts)...');
        fetch('/api/registrar/lookup_new_domain?domain=' + encodeURIComponent(dom), { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (info) {
                if (!info || !info.success || (!info.registrar && !(info.nameservers || []).length)) {
                    document.getElementById('add-domain-detected').style.display = 'none';
                    document.getElementById('add-cf-warning').style.display = 'none';
                    window.showDhToast('Unknown or unregistered domain - fill in the fields manually.');
                    return;
                }
                _addDetected = info;
                if (info.registrar) document.getElementById('add-domain-registrar').value = info.registrar;
                if (info.expiration_date) document.getElementById('add-domain-expiry').value = String(info.expiration_date).slice(0, 10);
                if (Array.isArray(info.nameservers) && info.nameservers.length)
                    document.getElementById('add-domain-ns').value = info.nameservers.join(', ');
                document.getElementById('add-det-registrar').textContent = info.registrar || '?';
                document.getElementById('add-det-api-badge').textContent = info.has_api
                    ? '(API connected: the CRM can push everything automatically)'
                    : (info.registrar_in_account ? '(found in an API account)' : '(no API connected for this registrar)');
                document.getElementById('add-det-expiry').textContent = info.expiration_date || 'unknown';
                document.getElementById('add-det-renewal').textContent = (info.renewal_cost != null) ? info.renewal_cost : '?';
                document.getElementById('add-det-ns').textContent = (info.nameservers || []).join(', ') || 'unknown';
                document.getElementById('add-domain-detected').style.display = 'block';
                if (info.is_cloudflare) {
                    document.getElementById('add-det-cf-badge').innerHTML = '<span style="color:#f87171; font-weight:700;">[CLOUDFLARE - locked]</span>';
                    document.getElementById('add-cf-warning').style.display = 'block';
                    document.getElementById('add-domain-ns-locked').checked = true;
                    document.getElementById('add-domain-catchall').checked = false;
                } else {
                    document.getElementById('add-det-cf-badge').innerHTML = '';
                }
                window.showDhToast('Data retrieved for ' + dom + '.');
            })
            .catch(function () {
                window.showDhToast('Detection failed - fill in the fields manually.', true);
            });
    };

    window.addDomainGoStep2 = function () {
        var dom = document.getElementById('add-domain-name').value.trim().toLowerCase();
        var bin = Number(document.getElementById('add-domain-bin').value);
        if (!dom || dom.indexOf('.') === -1) {
            window.showDhToast('Invalid domain name (letter/digit + TLD).', true);
            _addStep(1);
            return;
        }
        if (!(bin > 0)) {
            window.showDhToast('The Buy Now price is required (used to list on the marketplaces).', true);
            _addStep(1);
            return;
        }
        var reg = (document.getElementById('add-domain-registrar').value.trim() || ((_addDetected || {}).registrar) || '').toLowerCase();
        var isCf = !!((_addDetected || {}).is_cloudflare) ||
            (document.getElementById('add-domain-ns').value.toLowerCase().indexOf('ns.cloudflare.com') !== -1);
        var hasApi = !!((_addDetected || {}).has_api);

        // Lander sub-options according to the detected registrar
        var landerSel = document.getElementById('add-lander-select');
        landerSel.innerHTML =
            '<option value="sovereign">Sovereign Lander (VPS, 0% commission)</option>' +
            '<option value="spaceship">Spaceship SellerHub (Live SSL A-Records)</option>' +
            '<option value="afternic">Afternic (GoDaddy)</option>' +
            '<option value="atom">Atom</option>' +
            '<option value="sedo">Sedo</option>' +
            '<option value="unstoppable">Unstoppable Marketplace (Listing Page / 301 SSL)</option>' +
            '<option value="dynadot">Dynadot (Native / 301)</option>';
        if (reg.indexOf('spaceship') !== -1) {
            landerSel.value = 'spaceship';
        } else if (reg.indexOf('dynadot') !== -1) {
            landerSel.value = 'sovereign';
        } else {
            landerSel.value = 'afternic';
        }

        function _setRadio(val) {
            var r = document.querySelector('input[name="add-ns-strategy"][value="' + val + '"]');
            if (r) r.checked = true;
        }
        var rec;
        if (isCf) {
            _setRadio('keep');
            document.getElementById('add-lander-row').style.display = 'none';
            rec = 'Cloudflare domain: Sales Page and nameservers locked (strict protection) - only the marketplace listing will be performed.';
        } else if (!hasApi) {
            _setRadio('manual');
            document.getElementById('add-lander-row').style.display = 'block';
            rec = 'Registrar API not connected: the CRM cannot push anything automatically - the manual mode (values to paste) is selected.';
        } else {
            _setRadio('keep');
            document.getElementById('add-lander-row').style.display = 'block';
            rec = (reg.indexOf('spaceship') !== -1)
                ? 'Recommended: Spaceship live page served on the domain (Spaceship registrar). The Afternic NS (15% Basic / 20% Boost commission) remain available if you prefer the Afternic page.'
                : 'Recommended: native 301 - the DNS zone stays intact (PurelyMail catch-all + the 5 marketplaces TXT). The Afternic NS (15% Basic / 20% Boost commission) remain available if you prefer the Afternic page.';
        }
        document.getElementById('add-strategy-rec').textContent = rec;
        _addStep(2);
    };

    window.addDomainGoStep1 = function () { _addStep(1); };

    window.submitNewDomainToDb = function () {
        var dom = document.getElementById('add-domain-name').value.trim().toLowerCase();
        var cfg = window.CRM_RUNTIME_CONFIG || {};
        function _numOrNull(id) {
            var v = document.getElementById(id).value;
            var n = Number(v);
            return (v !== '' && isFinite(n) && n > 0) ? n : null;
        }
        var bin = Number(document.getElementById('add-domain-bin').value) || 0;
        var floorV = _numOrNull('add-domain-floor');
        var minV = _numOrNull('add-domain-min');
        var targetV = _numOrNull('add-domain-target');
        // Minimal consistency guard (the backend guarantees the invariant anyway)
        // Canonical order: min_offer <= floor_price <= target_price <= buy_now_price
        if (floorV != null && bin && floorV > bin) floorV = bin;
        if (minV != null && floorV != null && minV > floorV) minV = floorV;
        if (targetV != null) {
            if (floorV != null && targetV < floorV) targetV = floorV;
            if (bin && targetV > bin) targetV = bin;
        }

        var strategy = 'keep';
        var sr = document.querySelector('input[name="add-ns-strategy"]:checked');
        if (sr) strategy = sr.value;
        var lander = document.getElementById('add-lander-select').value;
        var catchallOn = document.getElementById('add-domain-catchall').checked;

        var mps = [];
        var checks = document.querySelectorAll('.add-mp-check');
        for (var i = 0; i < checks.length; i++) if (checks[i].checked) mps.push(checks[i].value);

        var spec = {
            domain_name: dom,
            registrar: document.getElementById('add-domain-registrar').value.trim() || 'Unknown',
            buy_now_price: bin,
            floor_price: floorV,
            min_offer: minV,
            target_price: targetV,
            expiration_date: document.getElementById('add-domain-expiry').value.trim(),
            current_nameservers: document.getElementById('add-domain-ns').value.trim(),
            ns_locked: document.getElementById('add-domain-ns-locked').checked ? 1 : 0,
            sales_lander: lander,
            notes: 'Added via 3-step assistant'
        };
        var onb = {
            sync_registrar: true,
            list_on_marketplaces: mps.length > 0,
            push_txt_verifications: mps.length > 0,
            enable_catchall: catchallOn,
            apply_https_lander: strategy === 'keep',
            ns_strategy: strategy,
            marketplaces: mps
        };
        window.showDhToast('Onboarding for ' + dom + ': insertion + listing + Sales Page...');
        // Perceptible feedback for a long operation (verification TXT + listing on 6 marketplaces)
        // -> "The CRM is working" banner + elapsed-time counter, buttons locked during the request.
        var _wb = document.getElementById('onboarding-working');
        var _wt = null;
        var _ws = Date.now();
        var _wBtns = document.querySelectorAll('#add-footer-step2 .dh-btn');
        var _wMain = document.querySelector('#add-footer-step2 .dh-btn-dark');
        var _wDone = function () {
            if (_wt) { window.clearInterval(_wt); _wt = null; }
            if (_wb) _wb.style.display = 'none';
            _wBtns.forEach(function (b) { b.disabled = false; b.style.opacity = ''; b.style.cursor = ''; });
            if (_wMain) _wMain.innerHTML = 'Confirm + 1-Click Onboarding';
        };
        if (_wb) {
            var _wd = document.getElementById('onboarding-working-detail');
            if (_wd) {
                _wd.textContent = 'Adding ' + dom + (onb.push_txt_verifications ? ' + pushing verification TXTs + ' : ' without verification TXTs, ') +
                    'listing on ' + mps.length + ' marketplace(s)' + (onb.enable_catchall ? ' + Catch-All e-mail' : '') +
                    ' + Sales Page. This can take 1 to 3 minutes depending on the APIs.';
            }
            var _we = document.getElementById('onboarding-working-elapsed');
            if (_we) _we.textContent = '0s';
            _wb.style.display = 'flex';
            _wt = window.setInterval(function () {
                if (_we) _we.textContent = Math.floor((Date.now() - _ws) / 1000) + 's';
            }, 1000);
        }
        _wBtns.forEach(function (b) {
            b.disabled = true;
            b.style.opacity = '0.65';
            b.style.cursor = 'wait';
        });
        if (_wMain) _wMain.innerHTML = '&#9881;&#65039; The CRM is working&hellip;';
        fetch('/api/add_domains_batch', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify({ domains: [spec], onboarding: onb })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                _wDone();
                var rep = (res.results && res.results[0]) || {};
                if (rep.status !== 'added' && rep.status !== 'dry_run') {
                    window.showDhToast('Add failed: ' + (rep.error || (res.error || 'unknown error')), true);
                    return;
                }
                _addRenderResult(rep);
                if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
            })
            .catch(function (e) {
                _wDone();
                window.showDhToast('Network error: ' + e, true);
            });
    };

    function _addRenderResult(rep) {
        _addStep(3);
        var colors = { ok: '#059669', warning: '#d97706', failed: '#dc2626', manual: '#d97706', skipped: '#6b7280', pending: '#d97706' };
        var html = '';
        (rep.steps || []).forEach(function (s) {
            var c = colors[s.status] || '#6b7280';
            html += '<div style="margin-bottom:4px;"><span style="color:' + c + '; font-weight:700;">[' + escapeHtml(String(s.status).toUpperCase()) + ']</span> ' +
                escapeHtml(s.step || '') + ' : ' + escapeHtml(s.detail || '') + '</div>';
        });
        document.getElementById('add-result-domain').textContent =
            (rep.domain_name || '') + (rep.id ? ' (id ' + rep.id + ')' : '') + ' - ' + (rep.status === 'added' ? 'ADDED TO PORTFOLIO' : String(rep.status).toUpperCase());
        document.getElementById('add-result-steps').innerHTML = html || '<span style="color:var(--dh-text-muted);">Simple insertion, no external action performed.</span>';

        var actions = document.getElementById('add-result-actions');
        actions.innerHTML = '';
        var manualBox = document.getElementById('add-result-manual');
        manualBox.style.display = 'none';
        manualBox.innerHTML = '';

        var lander = (rep.plan && rep.plan.sales_lander) || 'afternic';
        if (rep.manual) {
            var m = rep.manual;
            var mh = '<b style="color:#f59e0b;">Manual action required in your registrar console (only once):</b><br><br>';
            var verifyLander = m.target_mp || m.forward_lander || lander;
            if (m.forward_url) {
                mh += 'Option A - 301 (zone intact): 301 redirect to<br>';
                mh += '<code style="word-break:break-all; font-size:11px;">' + escapeHtml(m.forward_url) + '</code><br>';
                mh += '<button type="button" class="dh-btn dh-btn-outline" style="margin:6px 0 12px; padding:3px 10px; font-size:11px;" data-copy-value="' + escapeHtml(m.forward_url) + '" onclick="_addCopyValue(this.getAttribute(\'data-copy-value\'))">Copy the 301 URL</button><br>';
            }
            if (m.target_ns) {
                mh += 'Selected option - Nameservers: switch the NS to<br>';
                mh += '<code style="word-break:break-all; font-size:11px;">' + escapeHtml(m.target_ns.join(' / ')) + '</code><br>';
                mh += '<button type="button" class="dh-btn dh-btn-outline" style="margin:6px 0 12px; padding:3px 10px; font-size:11px;" data-copy-value="' + escapeHtml(m.target_ns.join(' / ')) + '" onclick="_addCopyValue(this.getAttribute(\'data-copy-value\'))">Copy the NS</button><br>';
            } else if (m.ns_afternic) {
                mh += 'Option B - Afternic nameservers (15% Basic / 20% Boost commission):<br>';
                mh += '<code style="font-size:11px;">' + escapeHtml(m.ns_afternic.join(' / ')) + '</code> ';
                mh += '<button type="button" class="dh-btn dh-btn-outline" style="margin:6px 0 8px; padding:3px 10px; font-size:11px;" data-copy-value="' + escapeHtml(m.ns_afternic.join(' / ')) + '" onclick="_addCopyValue(this.getAttribute(\'data-copy-value\'))">Copy</button><br>';
                mh += 'Option C - Sedo parking nameservers:<br>';
                mh += '<code style="font-size:11px;">' + escapeHtml(m.ns_sedo.join(' / ')) + '</code> ';
                mh += '<button type="button" class="dh-btn dh-btn-outline" style="margin:6px 0 12px; padding:3px 10px; font-size:11px;" data-copy-value="' + escapeHtml(m.ns_sedo.join(' / ')) + '" onclick="_addCopyValue(this.getAttribute(\'data-copy-value\'))">Copy</button><br>';
            }
            if (m.deep_link) {
                mh += '<a href="' + escapeHtml(m.deep_link) + '" target="_blank" rel="noopener" style="font-size:11.5px;">Open the registrar console</a>';
            }
            manualBox.innerHTML = mh;
            manualBox.style.display = 'block';
            actions.innerHTML = '<button type="button" class="dh-btn dh-btn-dark" data-add-domain="' + escapeHtml(rep.domain_name) + '" data-add-lander="' + escapeHtml(verifyLander) + '" onclick="addDomainVerifyAfterManual(this.getAttribute(\'data-add-domain\'), this.getAttribute(\'data-add-lander\'))">I\'ve made the change - Verify</button>';
        } else if (rep.parked_via_ns) {
            _landerWatch(rep.domain_name, lander, 'add-watch-box', {
                max: 30, delay: 60000,
                watchNote: 'a nameserver change generally takes 1 hour, up to 48 hours depending on the registrar',
                timeoutMsg: 'Nameserver propagation can take up to 48 hours depending on the registrar and GoDaddy. The domain is already added and listed: re-check later with "Test the Redirect" in the domain popup. You can close this window.'
            });
        } else if (lander && lander !== 'none' && !(_addDetected && _addDetected.is_cloudflare)) {
            _landerWatch(rep.domain_name, lander, 'add-watch-box');
        }
        if (rep.id) {
            actions.insertAdjacentHTML('beforeend', '<button type="button" class="dh-btn dh-btn-outline" data-restore-id="' + escapeHtml(String(rep.id)) + '" data-restore-domain="' + escapeHtml(rep.domain_name) + '" onclick="addDomainRestoreNs(this.getAttribute(\'data-restore-id\'), this.getAttribute(\'data-restore-domain\'))">Restore the previous NS</button>');
        }
    }

    window._addCopyValue = function (v) {
        _dhCopyToClipboard(v).then(function (okc) {
            window.showDhToast(okc ? 'Copied to the clipboard.' : 'Copy failed - select the text manually.', !okc);
        });
    };

    window.addDomainVerifyAfterManual = function (dom, lander) {
        _landerWatch(dom, lander, 'add-watch-box', {
            max: 30, delay: 60000,
            watchNote: 'the manual change (301 or NS) generally takes 1 hour, up to 48 hours',
            timeoutMsg: 'Not yet compliant: propagation of the manual change can take up to 48 hours. Re-check later with "Test the Redirect". You can close this window - nothing is blocked.'
        });
    };

    window.addDomainRestoreNs = function (id, dom) {
        if (!window.confirm('Restore the previous nameservers of ' + dom + ' (de-parking)?')) return;
        fetch('/api/domains/' + id + '/restore_ns', { method: 'POST', headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res.success) {
                    window.showDhToast(dom + ' : Nameservers restored (' + (res.nameservers || []).join(', ') + ').');
                    if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
                } else {
                    var st = (res.steps || []).map(function (s) { return s.detail; }).join(' | ');
                    window.showDhToast('Restoration: ' + (res.error || st || 'to verify in the DNS Manager'), true);
                }
            })
            .catch(function (e) {
                window.showDhToast('Error: ' + e, true);
            });
    };

    window.addDomainFinish = function () {
        if (window._landerWatchStopAll) window._landerWatchStopAll();
        window.closeDhModal('modal-add-domain');
        if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
    };

    /**
     * Compares each domain in portfolio.db with its real values in the 6 *_sync tables
     * (afternic_sync, sellerhub_sync, atom_sync, sedo_sync, dynadot_sync, ud_sync) without ever masking an absence.
     */
    function hasDomainPriceDriftOrMissing(d) {
        var ask = Math.round(Number(d.buy_now_price || d.target_price || 0));
        // 6-marketplace parity with domainhub-core.js (Unstoppable included).
        var prices = [d.afternic_price, d.sellerhub_price, d.atom_price, d.sedo_price, d.dynadot_price, d.unstoppable_price];
        for (var i = 0; i < prices.length; i++) {
            var p = prices[i];
            if (p === null || p === undefined || Number(p) <= 0) {
                return true;
            }
            if (ask > 0 && Math.round(Number(p)) !== ask) {
                return true;
            }
        }
        return false;
    }

    window.renderMarketplaceMirrorTable = function () {
        var tbody = document.getElementById("dh-mp-mirror-tbody");
        if (!tbody) return;

        var modeEl = document.getElementById("mp-drift-filter");
        var filterMode = modeEl ? modeEl.value : "all";

        var list = (window.DH_STATE.domains || []).filter(function (d) {
            if ((d.status || "Actif") !== "Actif") return false;
            if (filterMode === "nslocked") return window.isDomainNsLocked(d);
            if (filterMode === "drift") return hasDomainPriceDriftOrMissing(d);
            return true;
        });

        if (!list.length) {
            tbody.innerHTML = '<tr><td colspan="9" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No domain for this filter in portfolio.db.</td></tr>';
            return;
        }

        tbody.innerHTML = list.map(function (d) {
            var dom = d.domain_name || "";
            var ask = Number(d.buy_now_price || d.target_price || 0);
            var dnsTarget = window.resolveActiveDnsTarget(d);

            var presence = d.mp_sync_presence || {};
            var cellPrice = function (mpPrice, present) {
                if (mpPrice === null || mpPrice === undefined || Number(mpPrice) <= 0) {
                    if (present) {
                        return '<span class="dh-badge dh-badge-amber" title="Present in the *_sync table but without an active price (listing approved, price missing)">Listed - No Price</span>';
                    }
                    return '<span class="dh-badge dh-badge-amber" title="Absent from the *_sync table in portfolio.db">Not Listed</span>';
                }
                var p = Number(mpPrice);
                if (ask > 0 && Math.round(p) !== Math.round(ask)) {
                    return '<span class="dh-badge dh-badge-cf" title="Discrepancy between the *_sync table and domains.buy_now_price">' + formatUsd(p) + " (Drift)</span>";
                }
                return '<span class="dh-badge dh-badge-listed">' + formatUsd(p) + "</span>";
            };

            return (
                "<tr>" +
                "<td>" +
                '<div style="font-weight:700;">' + escapeHtml(dom) + "</div>" +
                '<div style="font-size:11px; color:var(--dh-text-muted);">Active DNS: ' + escapeHtml(dnsTarget.provider) + "</div>" +
                "</td>" +
                "<td><strong>" + formatUsd(ask) + '</strong><div style="font-size:11px; color:var(--dh-text-muted);">Floor: ' + formatUsd(d.floor_price) + "</div></td>" +
                "<td>" + cellPrice(d.afternic_price, presence.afternic) + "</td>" +
                "<td>" + cellPrice(d.sellerhub_price, presence.sellerhub) + "</td>" +
                "<td>" + cellPrice(d.atom_price, presence.atom) + "</td>" +
                "<td>" + cellPrice(d.sedo_price, presence.sedo) + "</td>" +
                "<td>" + cellPrice(d.dynadot_price, presence.dynadot) + "</td>" +
                // 6/6 parity: the explicit unstoppable_listed flag also marks
                // the Unstoppable cell as listed (green with the price, or
                // "Listed - No Price" while portfolio.db has no active price).
                "<td>" + cellPrice(d.unstoppable_price, presence.unstoppable || d.unstoppable_listed) + "</td>" +
                '<td style="text-align:right;">' +
                '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" data-domain="' + escapeHtml(dom) + '" onclick="alignSingleDomain6Marketplaces(this.getAttribute(\'data-domain\'))">Align 6/6</button>' +
                "</td>" +
                "</tr>"
            );
        }).join("");
    };

    /**
     * Group Omni-List (bulk bar): ONE server-side job for the whole
     * selection (AUDIT-UX fix 2026-11-28). The old implementation fired
     * N parallel POST /api/omni-list requests - beyond the server's 5-job
     * cap the extras were refused (queue_full) and those domains silently
     * stayed unlisted. Now: a single request to the dedicated bulk
     * endpoint (fingerprint dedup, 409 attach, 429 plain-English),
     * server-side sequential processing, Operation Center tracking.
     * Prices come from portfolio.db (the saved state), never from unsaved
     * in-memory edits.
     */
    window.bulkOmniListSelected = function () {
        var names = Array.from(window.DH_STATE.selectedDomains || []);
        if (!names.length) return;
        var ids = [];
        (window.DH_STATE.domains || []).forEach(function (d) {
            if (d.id != null && names.indexOf(d.domain_name) !== -1) ids.push(d.id);
        });
        if (!ids.length) {
            window.showDhToast("No valid domain IDs found for the current selection.", true);
            return;
        }
        _runAct("bulkOmniList", function () {
            return new Promise(function (resolve) {
                window.showDhToast("Group Omni-List started for " + ids.length + " domain(s) - one server-side operation...");
                fetch("/api/omni/bulk_list", {
                    method: "POST",
                    headers: { "Content-Type": "application/json", Accept: "application/json" },
                    body: JSON.stringify({
                        domain_ids: ids,
                        marketplaces: window._dhAlignCanonicalMps,
                        enable_catchall: false
                    })
                })
                    .then(function (r) {
                        return r.json().catch(function () { return {}; }).then(function (d) {
                            if (d && typeof d === "object") d._httpStatus = r.status;
                            return d;
                        });
                    })
                    .then(function (res) {
                        var doneCb = function (r2) { finish(r2); resolve(r2); };
                        var errCb = function (err) { window.showDhToast(err, true); resolve({ error: err }); };
                        if (window.handleJobRejected(res, function (existingId) {
                            window.pollJob(existingId, doneCb, errCb, { label: "Bulk Marketplace Listing", timeoutMs: 3600000 });
                        })) {
                            if (!(res && res.existing_job_id)) resolve(res);
                            return;
                        }
                        if (res && res.async && res.job_id) {
                            window.pollJob(res.job_id, doneCb, errCb, { label: "Bulk Marketplace Listing", timeoutMs: 3600000 });
                            return;
                        }
                        doneCb(res);
                    })
                    .catch(function () {
                        window.showDhToast("The Group Omni-List could not be started. Check your connection and try again.", true);
                        resolve({ error: "network" });
                    });
            });
        }, { label: "Bulk Marketplace Listing" });
        function finish(res) {
            if (!res || !res.success) {
                window.showDhToast((res && res.error) || "Group Omni-List failed.", true);
                return;
            }
            var errs = (res.errors || []).length;
            if (errs) {
                window.showDhToast("Group Omni-List finished: " + (res.processed_count || 0) + " listed, " + errs + " issue(s).", true);
            } else {
                window.showDhToast(res.message || ("Group Omni-List finished: " + (res.processed_count || 0) + " domain(s) listed."));
            }
            window.loadPortfolioFromDb();
        }
    };

    /**
     * Tab 5 of the Actions Modal: Registrar Security (Lock / Auto-Renew), EPP Code & Marketplace Options (LTO / Sedo / Atom)
     */
    window.saveDomainRegistrarSecurity = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var d = findDomainInState(dom);
        var lockCb = document.getElementById("adv-transfer-locked-cb");
        var arCb = document.getElementById("adv-auto-renew-cb");
        var isLocked = lockCb ? lockCb.checked : false;
        var autoRenew = arCb ? arCb.checked : false;
        if (!window._dhSingleFlight("regSec", "A registrar update is already in progress. Wait for it to finish.")) return;

        _runAct("regSec:" + dom, function () {
            window.showDhToast("Updating Transfer Lock & Auto-Renew at the registrar for " + dom + "...");
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/registrar-security", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    transfer_locked: isLocked ? 1 : 0,
                    auto_renew: autoRenew ? 1 : 0
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, status: r.status, j: j || {} };
                    });
                })
                .then(function (out) {
                    window._dhSingleFlightDone("regSec");
                    var res = out.j || {};
                    if (!out.ok || !res.success) {
                        if (d) {
                            if (lockCb) lockCb.checked = d.transfer_locked === undefined || d.transfer_locked === null ? true : Boolean(Number(d.transfer_locked));
                            if (arCb) arCb.checked = d.auto_renew === undefined || d.auto_renew === null ? true : Boolean(Number(d.auto_renew));
                        }
                        window.showDhToast("Registrar Security : " + (res.error || "Not supported by this registrar"), true);
                        return;
                    }
                    if (d) {
                        if (typeof res.transfer_locked === "boolean") d.transfer_locked = res.transfer_locked ? 1 : 0;
                        if (typeof res.auto_renew === "boolean") d.auto_renew = res.auto_renew ? 1 : 0;
                        if (lockCb) lockCb.checked = d.transfer_locked === undefined || d.transfer_locked === null ? true : Boolean(Number(d.transfer_locked));
                        if (arCb) arCb.checked = d.auto_renew === undefined || d.auto_renew === null ? true : Boolean(Number(d.auto_renew));
                    }
                    window.applyPortfolioFilters();
                    if (res.partial || (Array.isArray(res.errors) && res.errors.length)) {
                        var partErr = res.warning || (res.errors || []).join("; ") || "Partial registrar update failure";
                        window.showDhToast("Registrar Security partial: " + partErr, true);
                    } else {
                        window.showDhToast(dom + " : Transfer Lock=" + (isLocked ? "ON" : "OFF") + ", Auto-Renew=" + (autoRenew ? "ON" : "OFF") + " synced.");
                    }
                })
                .catch(function (err) {
                    window._dhSingleFlightDone("regSec");
                    window.showDhToast("Registrar Security network error: " + err, true);
                });
        }, { label: "Registrar Security", domain: dom });
    };

    window.fetchDomainEppAuthCode = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var unlockFirst = document.getElementById("adv-epp-unlock-cb") ? document.getElementById("adv-epp-unlock-cb").checked : true;
        var afTx = document.getElementById("adv-afternic-tx-id") ? document.getElementById("adv-afternic-tx-id").value.trim() : "";
        var box = document.getElementById("adv-epp-code-box");
        var input = document.getElementById("adv-epp-code-input");
        if (!window._dhSingleFlight("epp", "An EPP code request is already in progress. Wait for it to finish.")) return;

        _runAct("epp:" + dom, function () {
            window.showDhToast("Fetching the EPP / Auth Code at the registrar for " + dom + "...");
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/auth-code", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    unlock_first: unlockFirst,
                    afternic_transaction_id: afTx
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, status: r.status, j: j || {} };
                    });
                })
                .then(function (out) {
                    window._dhSingleFlightDone("epp");
                    var res = out.j || {};
                    if (!out.ok || !res.success) {
                        window.showDhToast("EPP Auth Code : " + (res.error || "Unavailable"), true);
                        return;
                    }
                    if (box) box.style.display = "block";
                    if (input) input.value = res.auth_code || "";
                    if (res.partial || (Array.isArray(res.warnings) && res.warnings.length)) {
                        var warnTxt = (res.warnings || []).join("; ") || "Partial warning during EPP retrieval";
                        window.showDhToast("EPP retrieved with warning: " + warnTxt, true);
                    } else {
                        var fwdMsg = (afTx && res.afternic_forwarded === true) ? " and forwarded to Afternic." : ".";
                        window.showDhToast("EPP code successfully retrieved from " + (res.registrar || "the registrar") + fwdMsg);
                    }
                })
                .catch(function (err) {
                    window._dhSingleFlightDone("epp");
                    window.showDhToast("EPP fetch error: " + err, true);
                });
        }, { label: "Fetch EPP Auth Code", domain: dom });
    };

    window.applyAdvancedMarketplaceOptions = function () {
        var dom = document.getElementById("actions-domain-hidden").value;
        var ltoOn = document.getElementById("adv-lto-enabled-cb") ? document.getElementById("adv-lto-enabled-cb").checked : true;
        var ltoMonths = document.getElementById("adv-lto-months") ? parseInt(document.getElementById("adv-lto-months").value, 10) || 24 : 24;
        var sedoKw = document.getElementById("adv-sedo-keyword") ? document.getElementById("adv-sedo-keyword").value.trim() : "";
        var atomCat = document.getElementById("adv-atom-category") ? document.getElementById("adv-atom-category").value.trim() : "";
        var atomDisc = document.getElementById("adv-atom-discount") ? document.getElementById("adv-atom-discount").value.trim() : "";
        var resBox = document.getElementById("adv-marketplace-result");
        if (!window._dhSingleFlight("advMkt", "An options update is already in progress. Wait for it to finish.")) return;

        _runAct("advMkt:" + dom, function () {
            if (resBox) resBox.textContent = "Applying LTO / Sedo / Atom options in progress...";
            return fetch("/api/domains/" + encodeURIComponent(dom) + "/advanced-marketplace", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    lto_enabled: ltoOn,
                    lto_months: ltoMonths,
                    sedo_keyword: sedoKw,
                    atom_category: atomCat,
                    atom_discount_pct: atomDisc !== "" ? Number(atomDisc) : null
                })
            })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (j) {
                        return { ok: r.ok, status: r.status, j: j || {} };
                    });
                })
                .then(function (out) {
                    window._dhSingleFlightDone("advMkt");
                    var res = out.j || {};
                    var details = (res.steps || []).map(function (s) {
                        var prefix = (s.status && s.status !== "ok") ? "[" + String(s.status).toUpperCase() + "] " : "";
                        return prefix + (s.detail || s.step || "");
                    }).join(" | ");
                    if (!out.ok || !res.success) {
                        var errMsg = res.error || details || "Update failed";
                        if (resBox) resBox.textContent = "Error: " + errMsg;
                        window.showDhToast(errMsg, true);
                        return;
                    }
                    if (resBox) resBox.textContent = details || "LTO / Keywords / Promotions options applied.";
                    if (res.partial || (Array.isArray(res.errors) && res.errors.length)) {
                        window.showDhToast("Advanced options partial: " + (res.warning || (res.errors || []).join("; ")), true);
                    } else {
                        window.showDhToast("Advanced options applied on " + dom + ".");
                    }
                    window.loadPortfolioFromDb();
                })
                .catch(function (err) {
                    window._dhSingleFlightDone("advMkt");
                    if (resBox) resBox.textContent = "Network error: " + err;
                    window.showDhToast("Advanced options network error: " + err, true);
                });
        }, { label: "Marketplace Options", domain: dom });
    };

    window.probeSalesLandersHealth = function () {
        _runAct("probeLanders", function () {
            window.showDhToast("Live HTTP verification of the active Sales Pages...");
            return fetch("/api/system/verify_sales_landers", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ limit: 30 })
            })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    if (!res || !res.success) {
                        window.showDhToast("Unable to verify the Sales Pages.", true);
                        return;
                    }
                    window.showDhToast("Sales Pages audit: " + res.healthy_count + " / " + res.checked_count + " domains respond over HTTPS (200/301/302).");
                })
                .catch(function (e) {
                    window.showDhToast("Sales Pages audit request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Probe Sales Landers" });
    };

    // ============ PRICE HISTORY (domain_price_history, Phase 3B-1) ============
    window.loadDomainPriceHistory = function () {
        var dom = document.getElementById("inspect-domain-hidden").value;
        var box = document.getElementById("inspect-price-history-box");
        if (!box) return;
        if (!dom) {
            box.textContent = "No domain selected.";
            return;
        }
        box.innerHTML = "Loading price history...";
        fetch("/api/domains/" + encodeURIComponent(dom) + "/price-history", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    box.textContent = (d && d.error) || "Unable to load price history.";
                    return;
                }
                var rows = (d.history || []).slice().sort(function (a, b) { return (a.id || 0) - (b.id || 0); });
                if (!rows.length) {
                    box.textContent = "No price changes recorded for " + d.domain + " yet.";
                    return;
                }
                var html = '<table style="width:100%; border-collapse:collapse; font-size:12px;">' +
                    '<thead><tr style="text-align:left; color:var(--dh-text-muted);">' +
                    '<th style="padding:4px 8px;">Field</th>' +
                    '<th style="padding:4px 8px;">Old</th>' +
                    '<th style="padding:4px 8px;">New</th>' +
                    '<th style="padding:4px 8px;">Source</th>' +
                    '<th style="padding:4px 8px;">Date</th>' +
                    '</tr></thead><tbody>';
                rows.forEach(function (h) {
                    html += '<tr style="border-top:1px solid var(--dh-border);">' +
                        '<td style="padding:4px 8px; font-weight:600;">' + escapeHtml(h.field_name) + '</td>' +
                        '<td style="padding:4px 8px;">' + escapeHtml(h.old_value != null ? String(h.old_value) : "-") + '</td>' +
                        '<td style="padding:4px 8px; font-weight:700;">' + escapeHtml(h.new_value != null ? String(h.new_value) : "-") + '</td>' +
                        '<td style="padding:4px 8px;">' + escapeHtml(h.source || "manual") + '</td>' +
                        '<td style="padding:4px 8px;">' + escapeHtml(String(h.changed_at || "").replace("T", " ").slice(0, 19)) + '</td>' +
                        '</tr>';
                });
                html += '</tbody></table>';
                box.innerHTML = html;
            })
            .catch(function (e) {
                box.textContent = "Error: " + e;
            });
    };

    // ============ IMPORT CENTER : DIRECT PASTE + CSV (Phase 3B-1) ============
    window._IMPORT_PREVIEW = { paste: null, csv: null };

    function _importRenderPreview(kind, data) {
        var isPaste = (kind === 'paste');
        var tbody = document.getElementById(isPaste ? 'import-paste-preview-tbody' : 'import-csv-preview-tbody');
        var summary = document.getElementById(isPaste ? 'import-paste-summary' : 'import-csv-summary');
        var commitBtn = document.getElementById(isPaste ? 'import-paste-commit-btn' : 'import-csv-commit-btn');
        if (!tbody || !summary || !commitBtn) return;
        var items = (data && data.items) || [];
        var html = '';
        items.slice(0, 50).forEach(function (it) {
            var state = it.exists
                ? '<span style="color:#b45309; font-weight:700;">existing</span>'
                : '<span style="color:#047857; font-weight:700;">new</span>';
            html += '<tr style="border-top:1px solid var(--dh-border);">' +
                '<td style="padding:5px 10px;">' + escapeHtml(it.domain_name) + '</td>' +
                '<td style="padding:5px 10px;">' + escapeHtml(it.buy_now_price != null ? String(it.buy_now_price) : "-") + '</td>' +
                '<td style="padding:5px 10px;">' + escapeHtml(it.min_offer != null ? String(it.min_offer) : "-") + '</td>' +
                '<td style="padding:5px 10px;">' + escapeHtml(it.purchase_cost != null ? String(it.purchase_cost) : "-") + '</td>' +
                '<td style="padding:5px 10px;">' + state + '</td>' +
                '</tr>';
        });
        tbody.innerHTML = html;
        var invalid = (data && data.invalid_lines) || [];
        var invHtml = invalid.length
            ? '<div style="color:#b91c1c; margin-top:6px;">Invalid lines: ' + invalid.length +
              ' - first: ' + escapeHtml(invalid[0].raw || '') + ' (' + escapeHtml(invalid[0].reason || '') + ')</div>'
            : '';
        summary.innerHTML =
            'Detected source: <b>' + escapeHtml((data && data.detected_source) || 'generic') + '</b> | ' +
            'Total: <b>' + ((data && data.total) || 0) + '</b> | ' +
            'New: <b>' + ((data && data.new_count) || 0) + '</b> | ' +
            'Existing: <b>' + ((data && data.existing_count) || 0) + '</b> | ' +
            'Invalid: <b>' + invalid.length + '</b>' +
            (items.length > 50
                ? '<div style="color:var(--dh-text-muted); margin-top:4px;">First 50 of ' + items.length +
                  ' lines shown in preview (all ' + items.length + ' will be committed).</div>'
                : '') + invHtml;
        commitBtn.disabled = items.length === 0;
    }

    window.previewDirectPasteImport = function () {
        var ta = document.getElementById('import-paste-text');
        var text = ta ? ta.value : '';
        if (!text.trim()) {
            window.showDhToast('Paste at least one domain first.', true);
            return;
        }
        window._IMPORT_PREVIEW.paste = null;
        var summary = document.getElementById('import-paste-summary');
        if (summary) summary.innerHTML = 'Parsing...';
        _runAct('importPreview:paste', function () {
            return fetch('/api/import/parse-csv', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({ text: text, source: 'generic' })
            })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    if (summary) summary.innerHTML = '<span style="color:#b91c1c;">' +
                        escapeHtml((res.d && res.d.error) || ('HTTP ' + res.code)) + '</span>';
                    return;
                }
                window._IMPORT_PREVIEW.paste = res.d;
                _importRenderPreview('paste', res.d);
            })
            .catch(function (e) {
                if (summary) summary.innerHTML = '<span style="color:#b91c1c;">Error: ' + escapeHtml(String(e)) + '</span>';
            });
        }, { label: 'Preview Import' });
    };

    window.previewCsvFileImport = function () {
        var fi = document.getElementById('import-csv-file');
        var f = (fi && fi.files && fi.files[0]) ? fi.files[0] : null;
        if (!f) {
            window.showDhToast('Choose a .csv, .tsv or .txt file first.', true);
            return;
        }
        var sel = document.getElementById('import-csv-source');
        var fd = new FormData();
        fd.append('file', f);
        fd.append('source', sel ? sel.value : 'auto');
        window._IMPORT_PREVIEW.csv = null;
        var summary = document.getElementById('import-csv-summary');
        if (summary) summary.innerHTML = 'Parsing...';
        _runAct('importPreview:csv', function () {
            return fetch('/api/import/parse-csv', { method: 'POST', body: fd })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    if (summary) summary.innerHTML = '<span style="color:#b91c1c;">' +
                        escapeHtml((res.d && res.d.error) || ('HTTP ' + res.code)) + '</span>';
                    return;
                }
                window._IMPORT_PREVIEW.csv = res.d;
                _importRenderPreview('csv', res.d);
            })
            .catch(function (e) {
                if (summary) summary.innerHTML = '<span style="color:#b91c1c;">Error: ' + escapeHtml(String(e)) + '</span>';
            });
        }, { label: 'Preview CSV Import' });
    };

    window.commitParsedImport = function (mode) {
        if (mode !== 'paste' && mode !== 'csv') mode = 'paste';
        var data = window._IMPORT_PREVIEW ? window._IMPORT_PREVIEW[mode] : null;
        if (!data || !data.items || !data.items.length) {
            window.showDhToast('Run a preview first (nothing parsed to commit).', true);
            return;
        }
        var cb = document.getElementById(mode === 'paste' ? 'import-paste-update-cb' : 'import-csv-update-cb');
        var commitBtn = document.getElementById(mode === 'paste' ? 'import-paste-commit-btn' : 'import-csv-commit-btn');
        _runAct('importCommit:' + mode, function () {
            return fetch('/api/import/commit', {
                method: 'POST',
            headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
            body: JSON.stringify({
                items: data.items,
                update_existing_prices: !!(cb && cb.checked),
                onboarding: { sync_registrar: false, list_on_marketplaces: false }
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast('Commit failed: ' + ((res.d && res.d.error) || ('HTTP ' + res.code)), true);
                    if (commitBtn) commitBtn.disabled = false;
                    return;
                }
                var d = res.d;
                var nErr = (d.errors || []).length;
                window.showDhToast('Import committed: ' + d.added + ' added, ' + d.updated + ' updated, ' +
                    d.skipped + ' skipped' + (nErr ? ', ' + nErr + ' error(s)' : '.'));
                var summary = document.getElementById(mode === 'paste' ? 'import-paste-summary' : 'import-csv-summary');
                if (summary) {
                    var errHtml = '';
                    (d.errors || []).slice(0, 5).forEach(function (er) {
                        errHtml += '<div style="color:#b91c1c; margin-top:4px;">- ' +
                            escapeHtml(er.domain_name || '?') + ': ' + escapeHtml(er.error || '') + '</div>';
                    });
                    summary.innerHTML = '<b>Committed:</b> added=' + d.added + ' | updated=' + d.updated +
                        ' | skipped=' + d.skipped + ' | errors=' + nErr + errHtml;
                }
                window._IMPORT_PREVIEW[mode] = null;
                if (commitBtn) commitBtn.disabled = true;
                if (mode === 'paste') {
                    var ta = document.getElementById('import-paste-text');
                    if (ta) ta.value = '';
                }
                if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
            })
            .catch(function (e) {
                window.showDhToast('Commit failed: ' + e, true);
            });
        }, { btn: commitBtn, label: 'Commit Domain Import' });
    };

    // ============ IMPORT CENTER : DISCOVER UNTRACKED (Phase 3B-1) ============
    function _importDiscoverRenderTable() {
        var tbody = document.getElementById('import-discover-tbody');
        if (!tbody) return;
        if (!_IMPORT_DISCOVER_ITEMS.length) {
            tbody.innerHTML = '<tr><td colspan="6" style="padding:10px; color:var(--dh-text-muted);">Nothing untracked found.</td></tr>';
        } else {
            var html = '';
            _IMPORT_DISCOVER_ITEMS.forEach(function (it, idx) {
                var isReg = it.kind === 'registrar';
                var src = isReg
                    ? escapeHtml(it.registrar || '?')
                    : escapeHtml((it.marketplaces || []).join(', ') || '?') +
                      ' <span style="color:var(--dh-text-muted);">[' + escapeHtml((it.sources || []).join('+') || '?') + ']</span>';
                var exp = isReg ? escapeHtml(it.expiration_date || 'unknown') : '-';
                var price = (it.price != null) ? ('$' + escapeHtml(String(it.price))) : '-';
                var renew = (isReg && it.renewal_cost != null)
                    ? ' <span style="color:var(--dh-text-muted);">(renew ~$' + escapeHtml(String(it.renewal_cost)) + ')</span>'
                    : '';
                var note = '';
                if (isReg && it.is_cloudflare) {
                    note = '<span style="color:#f59e0b; font-weight:700;">Cloudflare NS</span>';
                } else if (isReg && (it.nameservers || []).length) {
                    note = '<span style="color:var(--dh-text-muted);">' + escapeHtml(it.nameservers.slice(0, 2).join(', ')) + '</span>';
                }
                html += '<tr style="border-top:1px solid var(--dh-border);">' +
                    '<td style="padding:5px 10px;"><input type="checkbox" data-discover-idx="' + idx + '" checked onchange="_importDiscoverCommitEnabled()"></td>' +
                    '<td style="padding:5px 10px; font-weight:600;">' + escapeHtml(it.domain_name) + '</td>' +
                    '<td style="padding:5px 10px;">' + src + '</td>' +
                    '<td style="padding:5px 10px;">' + exp + '</td>' +
                    '<td style="padding:5px 10px;">' + price + renew + '</td>' +
                    '<td style="padding:5px 10px;">' + note + '</td>' +
                    '</tr>';
            });
            tbody.innerHTML = html;
        }
        var selAll = document.getElementById('import-discover-select-all');
        if (selAll) selAll.checked = _IMPORT_DISCOVER_ITEMS.length > 0;
        _importDiscoverCommitEnabled();
    }

    function _importDiscoverCommitEnabled() {
        var btn = document.getElementById('import-discover-commit-btn');
        if (!btn) return;
        var boxes = document.querySelectorAll('#import-discover-tbody input[type="checkbox"]');
        var n = 0;
        for (var i = 0; i < boxes.length; i++) if (boxes[i].checked) n++;
        btn.disabled = (n === 0);
    }
    window._importDiscoverCommitEnabled = _importDiscoverCommitEnabled;

    window.scanUntrackedRegistrars = function () {
        var summary = document.getElementById('import-discover-summary');
        if (summary) summary.innerHTML = 'Scanning configured registrars (live APIs)... this can take a few seconds.';
        _runAct('scanRegistrars', function () {
            return fetch('/api/registrar/discover_untracked', { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    if (summary) summary.innerHTML = '<span style="color:#b91c1c;">' + escapeHtml((d && d.error) || 'Scan failed') + '</span>';
                    return;
                }
                _IMPORT_DISCOVER_ITEMS = (d.found || []).map(function (it) {
                    return {
                        kind: 'registrar', domain_name: it.domain_name, tld: it.tld,
                        registrar: it.registrar, expiration_date: it.expiration_date,
                        is_cloudflare: it.is_cloudflare, nameservers: it.nameservers || [],
                        renewal_cost: it.renewal_cost, price: null,
                        marketplaces: [], sources: []
                    };
                });
                _importDiscoverRenderTable();
                var scanned = Object.keys(d.scanned || {}).map(function (k) { return k + '=' + d.scanned[k]; }).join(', ');
                if (summary) summary.innerHTML = '<b>' + (d.total || 0) + '</b> untracked domain(s) found' +
                    (scanned ? ' (scanned: ' + escapeHtml(scanned) + ')' : '') +
                    ((d.errors || []).length ? ' | ' + (d.errors || []).length + ' registrar error(s)' : '');
            })
            .catch(function (e) {
                if (summary) summary.innerHTML = '<span style="color:#b91c1c;">Error: ' + escapeHtml(String(e)) + '</span>';
            });
        }, { label: 'Scan Registrars' });
    };

    window.scanUntrackedMarketplaces = function (liveOverride) {
        // The checkbox #import-discover-live-mp-cb is the source of truth when no
        // explicit boolean override is passed (button passes false = mirrors only).
        var cb = document.getElementById('import-discover-live-mp-cb');
        var live = (typeof liveOverride === 'boolean') ? liveOverride : !!(cb && cb.checked);
        var summary = document.getElementById('import-discover-summary');
        if (summary) summary.innerHTML = live
            ? 'Querying live marketplace APIs + local mirrors... this can take a few seconds.'
            : 'Scanning local marketplace mirrors (afternic / sellerhub / atom / sedo / dynadot)...';
        _runAct('scanMarketplaces', function () {
            return fetch('/api/marketplace/discover_untracked' + (live ? '?live=1' : ''), { headers: { Accept: 'application/json' } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    if (summary) summary.innerHTML = '<span style="color:#b91c1c;">' + escapeHtml((d && d.error) || 'Scan failed') + '</span>';
                    return;
                }
                _IMPORT_DISCOVER_ITEMS = (d.found || []).map(function (it) {
                    return {
                        kind: 'marketplace', domain_name: it.domain_name, tld: it.tld,
                        registrar: null, expiration_date: null, is_cloudflare: false,
                        nameservers: [], renewal_cost: null, price: it.price,
                        marketplaces: it.marketplaces || [], sources: it.sources || []
                    };
                });
                _importDiscoverRenderTable();
                if (summary) summary.innerHTML = '<b>' + (d.total || 0) + '</b> untracked listed domain(s) found' +
                    ((d.errors || []).length ? ' | ' + (d.errors || []).length + ' marketplace API error(s)' : '');
            })
            .catch(function (e) {
                if (summary) summary.innerHTML = '<span style="color:#b91c1c;">Error: ' + escapeHtml(String(e)) + '</span>';
            });
        }, { label: 'Scan Marketplaces' });
    };

    window.toggleAllDiscoverRows = function (checked) {
        var boxes = document.querySelectorAll('#import-discover-tbody input[type="checkbox"]');
        for (var i = 0; i < boxes.length; i++) boxes[i].checked = !!checked;
        _importDiscoverCommitEnabled();
    };

    window.commitSelectedDiscoveredDomains = function () {
        var items = [];
        var boxes = document.querySelectorAll('#import-discover-tbody input[type="checkbox"]');
        for (var i = 0; i < boxes.length; i++) {
            if (!boxes[i].checked) continue;
            var idx = Number(boxes[i].getAttribute('data-discover-idx'));
            var it = _IMPORT_DISCOVER_ITEMS[idx];
            if (!it) continue;
            items.push({
                domain_name: it.domain_name,
                tld: it.tld,
                registrar: (it.kind === 'registrar') ? (it.registrar || null) : null,
                expiration_date: it.expiration_date || null,
                buy_now_price: (it.price != null) ? it.price : null
            });
        }
        if (!items.length) {
            window.showDhToast('Select at least one domain to import.', true);
            return;
        }
        var btn = document.getElementById('import-discover-commit-btn');
        _runAct('commitDiscovered', function () {
            return fetch('/api/import/commit', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
                body: JSON.stringify({
                    items: items,
                    update_existing_prices: false,
                    onboarding: { sync_registrar: false, list_on_marketplaces: false }
                })
            })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                var summary = document.getElementById('import-discover-summary');
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast('Import failed: ' + ((res.d && res.d.error) || ('HTTP ' + res.code)), true);
                    if (btn) btn.disabled = false;
                    return;
                }
                var d = res.d;
                window.showDhToast('Imported: ' + d.added + ' added, ' + d.updated + ' updated, ' +
                    d.skipped + ' skipped' + ((d.errors || []).length ? ', ' + d.errors.length + ' error(s)' : '.'));
                if (summary) summary.innerHTML = '<b>Committed:</b> added=' + d.added + ' | updated=' + d.updated +
                    ' | skipped=' + d.skipped + ' | errors=' + (d.errors || []).length;
                if (window.loadPortfolioFromDb) window.loadPortfolioFromDb();
            })
            .catch(function (e) {
                window.showDhToast('Import failed: ' + e, true);
            });
        }, { btn: btn, label: 'Import Discovered Domains' });
    };

    document.addEventListener("DOMContentLoaded", function () {
        loadRuntimeConfigFromServer();
    });

    /* ==================================================================
       UX-F03 (BATCH-R5): UNIVERSAL DIALOG A11Y CONTROLLER
       Works for every .dh-modal-backdrop (class 'open' = visible):
       initial focus, Tab/Shift+Tab focus trap, Escape closes the modal,
       focus restored to the trigger element on close. Driven by a
       MutationObserver - zero per-modal JS changes required.
       ================================================================== */
    var _dhA11yState = new WeakMap();
    var _dhA11yLastOutsideFocus = null;

    function _dhA11yIsOpen(backdrop) {
        if (backdrop.classList.contains("open")) return true;
        var d = window.getComputedStyle(backdrop).display;
        return d !== "none" && backdrop.offsetWidth > 0;
    }

    function _dhA11yFocusables(root) {
        var nodes = root.querySelectorAll(
            'a[href], button:not([disabled]), input:not([disabled]):not([type="hidden"]), ' +
            'select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
        );
        var out = [];
        for (var i = 0; i < nodes.length; i++) {
            var el = nodes[i];
            if (el.offsetWidth > 0 || el.offsetHeight > 0 || el === document.activeElement) {
                out.push(el);
            }
        }
        return out;
    }

    function _dhA11yActivate(backdrop) {
        if (_dhA11yState.has(backdrop)) return;
        var ae = document.activeElement;
        var trigger = null;
        if (ae && ae !== document.body && !backdrop.contains(ae)) {
            trigger = ae;
        } else if (_dhA11yLastOutsideFocus) {
            trigger = _dhA11yLastOutsideFocus;
        }
        _dhA11yState.set(backdrop, { trigger: trigger });
        var modal = backdrop.querySelector(".dh-modal") || backdrop;
        // Belt & braces for dynamically injected modals (the static
        // templates already carry the attributes).
        if (modal.getAttribute("role") !== "dialog") modal.setAttribute("role", "dialog");
        if (!modal.hasAttribute("aria-modal")) modal.setAttribute("aria-modal", "true");
        var f = _dhA11yFocusables(modal);
        var target = f.length ? f[0] : modal;
        if (!target.hasAttribute("tabindex")) target.setAttribute("tabindex", "-1");
        setTimeout(function () {
            try { target.focus({ preventScroll: true }); } catch (err) { target.focus(); }
        }, 0);
    }

    function _dhA11yDeactivate(backdrop) {
        var st = _dhA11yState.get(backdrop);
        _dhA11yState.delete(backdrop);
        if (st && st.trigger && st.trigger.isConnected) {
            setTimeout(function () {
                try { st.trigger.focus({ preventScroll: true }); } catch (err) {}
            }, 0);
        }
    }

    function _dhA11yClose(backdrop) {
        if (window.closeDhModal && backdrop.id) {
            window.closeDhModal(backdrop.id);
        } else {
            backdrop.classList.remove("open");
        }
        backdrop.style.display = "";
    }

    document.addEventListener("focusin", function (e) {
        var t = e.target;
        if (t && t.closest && t.closest(".dh-modal-backdrop")) return;
        _dhA11yLastOutsideFocus = t;
    }, true);

    document.addEventListener("keydown", function (e) {
        if (e.key !== 'Escape' && e.key !== 'Tab') return;
        var ae = document.activeElement;
        if (!ae || !ae.closest) return;
        var backdrop = ae.closest(".dh-modal-backdrop");
        if (!backdrop || !_dhA11yIsOpen(backdrop)) return;
        if (e.key === 'Escape') {
            e.preventDefault();
            e.stopPropagation();
            _dhA11yClose(backdrop);
            return;
        }
        if (e.key === 'Tab') {
            var f = _dhA11yFocusables(backdrop);
            if (!f.length) { e.preventDefault(); return; }
            var first = f[0];
            var last = f[f.length - 1];
            if (e.shiftKey) {
                if (ae === first || !backdrop.contains(ae)) {
                    e.preventDefault();
                    last.focus();
                }
            } else if (ae === last || !backdrop.contains(ae)) {
                e.preventDefault();
                first.focus();
            }
        }
    }, true);

    function _dhA11yScan(backdrop) {
        if (_dhA11yIsOpen(backdrop)) {
            _dhA11yActivate(backdrop);
        } else {
            _dhA11yDeactivate(backdrop);
        }
    }

    function _dhA11yStartObserver() {
        if (typeof MutationObserver === "undefined") return;
        var obs = new MutationObserver(function (muts) {
            for (var i = 0; i < muts.length; i++) {
                var t = muts[i].target;
                if (t && t.classList && t.classList.contains("dh-modal-backdrop")) {
                    _dhA11yScan(t);
                }
            }
        });
        obs.observe(document.body, {
            subtree: true,
            attributes: true,
            attributeFilter: ["class", "style"],
            childList: true
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", _dhA11yStartObserver);
    } else {
        _dhA11yStartObserver();
    }
})();
