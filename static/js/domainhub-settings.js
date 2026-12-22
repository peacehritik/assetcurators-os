(function () {
    "use strict";

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    function escapeHtml(str) {
        return String(str == null ? "" : str)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    /**
     * Business role labels of the known application tables of portfolio.db.
     * P3-2: this list is a ROLE LABEL REFERENCE ONLY - the actual table
     * inventory (names + counts + total) always comes from the backend
     * (/api/settings/overview, dynamic via sqlite_master). New tables added
     * by future migrations are displayed with an empty role label.
     * (Legacy note: 35 known objects incl. the internal sqlite_sequence.)
     */
    var PORTFOLIO_DB_TABLES_META = [
        { name: "domains", role: "Master table for domains, prices, NS and locks" },
        { name: "marketplace_listings", role: "Consolidated index of multi-marketplace listings" },
        { name: "afternic_sync", role: "Afternic v3 mirror (microunit prices, Fast Transfer, 30-day views)" },
        { name: "atom_sync", role: "Atom Seller API mirror (standard / premium / prices)" },
        { name: "dynadot_sync", role: "Dynadot Aftermarket v2 mirror (Other Registrar)" },
        { name: "sedo_sync", role: "Sedo Basic API v1 mirror (SedoMLS)" },
        { name: "sellerhub_sync", role: "Spaceship SellerHub mirror (BIN / Min price)" },
        { name: "purelymail_sync", role: "PurelyMail Catch-All sync state" },
        { name: "dns_audit_logs", role: "Timestamped audit log of DNS & API operations" },
        { name: "dns_presets", role: "Reusable DNS record templates" },
        { name: "expiry_alerts", role: "Tracking of sent expiration alerts" },
        { name: "notifications_state", role: "Dynamic Alerts Center watermark state (last seen timestamp)" },
        { name: "renewal_costs", role: "Renewal costs by extension / domain" },
        { name: "domain_sales", role: "Consolidated history of completed sales" },
        { name: "offers", role: "Recorded incoming purchase offers" },
        { name: "afternic_sales_seen", role: "Deduplication of sales detected on Afternic" },
        { name: "atom_sales_seen", role: "Deduplication of sales detected on Atom" },
        { name: "sellerhub_sales_seen", role: "Deduplication of sales detected on SellerHub" },
        { name: "market_sales", role: "Complementary tracking of aftermarket sales" },
        { name: "assistant_actions", role: "Write proposals from the AI Assistant (Phase B)" },
        { name: "assistant_messages", role: "Conversation history of the AI Assistant" },
        { name: "app_settings", role: "Persistent CRM settings (admin hash, keys, defaults)" },
        { name: "sqlite_sequence", role: "Internal SQLite auto-increment sequences" },
        { name: "ai_domain_evaluations", role: "History of TypeSafe Jev System One decision evaluations" },
        { name: "ud_sync", role: "Unstoppable Domains User API mirror (NFT domains, listings, prices)" },
        { name: "leads", role: "Deal Desk leads (incoming buyer pipeline and status)" },
        { name: "installment_plans", role: "LTO installment plans (monthly payment tracking)" },
        { name: "expenses", role: "Finance module operating expense records" },
        { name: "domain_price_history", role: "Per-field price change audit trail (CRM / assistant sources)" },
        { name: "deleted_domains_archive", role: "Archive of removed domains (soft-delete history)" },
        { name: "domain_watchlist", role: "Watchlist of external domains tracked for drops / releases" },
        { name: "portfolio_snapshots", role: "Daily / weekly / manual portfolio KPI snapshots (Phase 8B)" },
        { name: "assistant_conversations", role: "AI Assistant conversation sessions (thread metadata)" },
        { name: "sent_emails", role: "Sent emails inventory (CRM / assistant sources - Sent folder authority)" },
        { name: "wino_custom_news", role: "Custom News APIs for Wino (encrypted keys, JSON/RSS feeds, rotation cursors in app_settings)" },
        { name: "db_restore_history", role: "Restore audit history (durable journal of restore operations)" }
    ];

    /**
     * Navigation to the Settings tab and opening of a specific subtab
     */
    window.openSettingsSubtab = function (paneId, btnEl) {
        if (paneId === "settings-cloudflare") {
            paneId = "settings-nslock";
        }
        window.switchCrmView("view-settings");

        document.querySelectorAll(".dh-settings-pane").forEach(function (p) {
            p.style.display = "none";
        });
        var target = document.getElementById(paneId);
        if (target) target.style.display = "block";

        document.querySelectorAll("[data-settings-tab]").forEach(function (b) {
            b.classList.toggle("active", b.getAttribute("data-settings-tab") === paneId);
        });
        if (btnEl && btnEl.classList) {
            btnEl.classList.add("active");
        }

        if (paneId === "settings-nslock") {
            window.renderSettingsNsLockTable();
        } else if (paneId === "settings-purelymail") {
            renderPurelymailPendingList();
        } else if (paneId === "settings-pricing") {
            window.loadRenewalArbitrageTable();
        } else if (paneId === "settings-dns") {
            window.loadTxtCenterData();
        } else if (paneId === "settings-whitelabel") {
            window.loadWhiteLabelSettings();
        } else if (paneId === "settings-maintenance") {
            // Refresh the restore panel (history + backups)
            window.loadRestorePanel();
        }
    };

    /**
     * "SMTP / IMAP Settings" button on the Inbox view - opens the Settings
     * connectors pane, then the custom mail transport configuration modal
     * (14 custom_mail keys, MAIL_PROVIDER / SMTP/IMAP security selects).
     */
    window.openMailTransportSettings = function () {
        window.openSettingsSubtab("settings-apis", null);
        if (typeof window.refreshAllSettingsData === "function") {
            window.refreshAllSettingsData();
        }
        if (typeof window.openConnectorConfigModal === "function") {
            window.openConnectorConfigModal("custom_mail");
        }
    };

    /**
     * Loads the Settings overview view from the backend (/api/settings/overview)
     */
    window.refreshAllSettingsData = function () {
        renderSettingsNsLockTable();
        renderPurelymailPendingList();

        // Fetch config overview for hybrid UI config
        fetch("/api/settings/config", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (cfg) {
                window.DH_CONFIG_OVERVIEW = cfg || {};
            })
            .catch(function () {
                window.DH_CONFIG_OVERVIEW = {};
            });

        fetch("/api/settings/overview", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) {
                    renderDefault16ApiCards({});
                    renderDbTablesInspector({});
                    return;
                }
                if (data.server_ip) {
                    var ipEl = document.getElementById("settings-detected-server-ip");
                    if (ipEl) ipEl.textContent = "Server public IP: " + data.server_ip;
                }
                // Active mail transport stored in memory BEFORE the cards render -
                // the custom_mail card source badge depends on it.
                window.DH_ACTIVE_MAIL_TRANSPORT = data.active_mail_transport || {};
                renderDefault16ApiCards(data.apis || {});
                // The TXT table is rendered ONLY by renderInteractiveTxtTable
                // (5 columns, aligned with the thead) via loadTxtCenterData -
                // the legacy 4-column renderTxtEnvTable was removed
                // (Tab 3 column shift).
                renderDnsPresetsList(data.dns_presets || []);
                renderDbTablesInspector(data.table_counts || {}, data.tables || []);
                populatePricingSettingsInputs(data.pricing_defaults || {});
                populatePurelymailConfigSummary(data.purelymail_config || {});
                // Banners: VPS security posture + active mail transport
                renderSecurityPostureBanner(data.security_posture);
                renderMailTransportBanner(data.active_mail_transport);
                // Dynamic count of the 34 tables in the inspector title
                updateDbTablesTitle(data.tables);
                // Local/VPS indicator of the restore target
                renderRestoreTarget(data.restore_target);
            })
            .catch(function () {
                renderDefault16ApiCards({});
                renderDbTablesInspector({});
            });
    };

    /**
     * Complete definition of the connectors with a distinction between Test (diagnostic) and Sync (DB update).
     * Each card carries a `category` (registrars | marketplaces | infra | ai | news)
     * used to render 5 clear visual sections in renderDefault16ApiCards.
     */
    var ALL_CONNECTORS_CONFIG = [
        { key: "spaceship", name: "1. Spaceship Registrar", env: "SPACESHIP_API_KEY / SECRET", canSync: true, syncType: "registrar", category: "registrars" },
        { key: "namecheap", name: "2. Namecheap XML-RPC", env: "NAMECHEAP_API_USER / KEY", canSync: true, syncType: "registrar", category: "registrars" },
        { key: "dynadot", name: "3. Dynadot API3", env: "DYNADOT_API_KEY", canSync: true, syncType: "registrar", category: "registrars" },
        { key: "porkbun", name: "4. Porkbun REST v3", env: "PORKBUN_API_KEY / SECRET", canSync: true, syncType: "registrar", category: "registrars" },
        { key: "godaddy", name: "5. GoDaddy REST v1", env: "GODADDY_API_KEY / SECRET", canSync: true, syncType: "registrar", category: "registrars" },
        { key: "afternic", name: "6. Afternic Portfolio v3", env: "AFTERNIC_API_KEY / AFTERNIC_API_SECRET", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "sellerhub", name: "7. Spaceship SellerHub", env: "SPACESHIP_API_KEY (sellerhub)", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "atom", name: "8. Atom Seller API", env: "ATOM_API_KEY / ATOM_USER_ID", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "sedo", name: "9. Sedo Basic v1", env: "SEDO_PARTNER_ID / SEDO_SIGN_KEY", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "dynadot_v2", name: "10. Dynadot Aftermarket v2", env: "DYNADOT_API_KEY / Secret_Key_dynadot", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "unstoppable", name: "11. Unstoppable Domains Marketplace", env: "UNSTOPPABLE_API_KEY", canSync: true, syncType: "marketplace", category: "marketplaces" },
        { key: "cloudflare", name: "12. Cloudflare REST v4", env: "CF_API_TOKEN / CF_ACCOUNT_ID", canSync: true, syncType: "service", category: "infra" },
        { key: "purelymail", name: "13. PurelyMail API v0", env: "PURELYMAIL_API_KEY", canSync: true, syncType: "service", category: "infra" },
        { key: "custom_mail", name: "14. Custom SMTP/IMAP Mail (Zoho, Gmail, OVH...)", env: "CUSTOM_SMTP_* / CUSTOM_IMAP_* / MAIL_PROVIDER", canSync: false, category: "infra" },
        { key: "telegram", name: "15. Telegram Alert Bot", env: "TELEGRAM_BOT_TOKEN / CHAT_ID", canSync: false, category: "infra" },
        { key: "caprover", name: "16. CapRover v2 (Sovereign SSL)", env: "CAPROVER_URL / PASSWORD / LANDER_APP", canSync: false, category: "infra" },
        { key: "ai_gemini", name: "17. Google Gemini AI", env: "GEMINI_API_KEY / GEMINI_MODEL", canSync: false, category: "ai" },
        { key: "ai_openai", name: "18. OpenAI", env: "OPENAI_API_KEY / OPENAI_MODEL", canSync: false, category: "ai" },
        { key: "ai_claude", name: "19. Anthropic Claude", env: "ANTHROPIC_API_KEY / ANTHROPIC_MODEL", canSync: false, category: "ai" },
        { key: "ai_deepseek", name: "20. DeepSeek AI", env: "DEEPSEEK_API_KEY / DEEPSEEK_MODEL", canSync: false, category: "ai" },
        { key: "ai_custom", name: "21. Custom AI (OpenAI-compatible)", env: "CUSTOM_AI_BASE_URL / API_KEY / MODEL", canSync: false, category: "ai" },
        { key: "typesafe", name: "22. TypeSafe Jev System One", env: "TYPESAFE_API_KEY / TYPESAFE_MODEL", canSync: false, category: "ai" },
        { key: "dnrater", name: "23. DNRater BIN Estimator", env: "DNRATER_API_KEY (30 coins/lookup)", canSync: false, category: "ai" },
        { key: "wino_news", name: "24. Wino News Providers (5)", env: "MEDIASTACK / GNEWS / NEWSAPI / CURRENTS / NEWSDATA", canSync: false, category: "news" }
    ];

    /**
     * 5 visual sections of the connector matrix (display order).
     */
    var CONNECTOR_CATEGORIES = [
        { id: "registrars", title: "1. Domain Registrars", desc: "Account access & domain data (registration, renewal, NS)." },
        { id: "marketplaces", title: "2. Marketplaces & Sales Networks", desc: "Listing, pricing and sale detection across the networks." },
        { id: "infra", title: "3. DNS, CapRover, Catch-All Email & Alerts", desc: "Nameserver APIs, CapRover v2 Sovereign SSL, catch-all routing and Telegram notifications." },
        { id: "ai", title: "4. AI Models & Decision Engine", desc: "LLM providers, Custom AI (OpenAI-compatible) and TypeSafe Jev System One." },
        { id: "news", title: "5. World News APIs (Wino Hunter)", desc: "World news sources feeding the Wino domain trend hunter." }
    ];

    /**
     * STRICT connector -> exact CONFIG_SCHEMA keys mapping
     * (services/config_store.py). Zero heuristics, zero fuzzy fallback:
     * each key is verified against the schema, no other field is displayed.
     */
    var CONNECTOR_KEYS_MAP = {
        spaceship: ["SPACESHIP_API_KEY", "SPACESHIP_API_SECRET"],
        unstoppable: ["UNSTOPPABLE_API_KEY"],
        namecheap: ["NAMECHEAP_API_USER", "NAMECHEAP_API_KEY", "NAMECHEAP_USERNAME", "NAMECHEAP_CLIENT_IP"],
        dynadot: ["DYNADOT_API_KEY", "Secret_Key_dynadot"],
        porkbun: ["PORKBUN_API_KEY", "PORKBUN_SECRET_API_KEY"],
        godaddy: ["GODADDY_API_KEY", "GODADDY_API_SECRET"],
        afternic: ["AFTERNIC_API_KEY", "AFTERNIC_API_SECRET", "AFTERNIC_NS_WAIT"],
        sellerhub: ["SELLERHUB_NS_WAIT"],
        atom: ["ATOM_API_KEY", "ATOM_USER_ID", "ATOM_PREMIUM_THRESHOLD_USD"],
        sedo: ["SEDO_USERNAME", "SEDO_PASSWORD", "SEDO_SIGN_KEY", "SEDO_PARTNER_ID", "SEDO_CAMPAIGN_ID"],
        dynadot_v2: ["DYNADOT_API_KEY", "Secret_Key_dynadot"],
        cloudflare: ["CF_API_TOKEN", "CF_ACCOUNT_ID"],
        caprover: ["CAPROVER_URL", "CAPROVER_PASSWORD", "CAPROVER_LANDER_APP"],
        purelymail: ["PURELYMAIL_API_KEY", "PURELYMAIL_TARGET_EMAIL", "PURELYMAIL_OWNERSHIP_PROOF", "PURELYMAIL_MX_SERVER", "PURELYMAIL_SPF_VALUE", "PURELYMAIL_PUSH_DKIM_DMARC"],
        custom_mail: [
            "MAIL_PROVIDER",
            "CUSTOM_SMTP_HOST", "CUSTOM_SMTP_PORT", "CUSTOM_SMTP_SECURITY",
            "CUSTOM_SMTP_USER", "CUSTOM_SMTP_PASSWORD", "CUSTOM_SMTP_FROM_EMAIL",
            "CUSTOM_IMAP_HOST", "CUSTOM_IMAP_PORT", "CUSTOM_IMAP_SECURITY",
            "CUSTOM_IMAP_USER", "CUSTOM_IMAP_PASSWORD", "CUSTOM_IMAP_SENT_FOLDER",
            "CUSTOM_MAIL_ALLOW_LOCAL"
        ],
        ai_gemini: ["GEMINI_API_KEY", "GEMINI_MODEL", "AI_DEFAULT_PROVIDER"],
        ai_openai: ["OPENAI_API_KEY", "OPENAI_MODEL", "AI_DEFAULT_PROVIDER"],
        ai_claude: ["ANTHROPIC_API_KEY", "ANTHROPIC_MODEL", "AI_DEFAULT_PROVIDER"],
        ai_deepseek: ["DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "AI_DEFAULT_PROVIDER"],
        ai_custom: [
            "CUSTOM_AI_LABEL",
            "CUSTOM_AI_BASE_URL",
            "CUSTOM_AI_API_KEY",
            "CUSTOM_AI_MODEL",
            "CUSTOM_AI_TIMEOUT_SECONDS",
            "CUSTOM_AI_TOOLS",
            "CUSTOM_AI_VISION",
            "AI_DEFAULT_PROVIDER"
        ],
        typesafe: ["TYPESAFE_API_KEY", "TYPESAFE_MODEL", "TYPESAFE_TIMEOUT_SECONDS"],
        dnrater: ["DNRATER_API_KEY"],
        wino_news: ["MEDIASTACK_API_KEY", "GNEWS_API_KEY", "NEWSAPI_KEY", "CURRENTS_API_KEY", "NEWSDATA_API_KEY"],
        telegram: ["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"]
    };

    /**
     * Modal fields configured as SELECT (closed values) instead of
     * free text input - no invalid value possible (mail routing, TLS).
     */
    var CONNECTOR_SELECT_OPTIONS = {
        MAIL_PROVIDER: ["purelymail", "custom"],
        CUSTOM_SMTP_SECURITY: ["ssl", "starttls", "none"],
        CUSTOM_IMAP_SECURITY: ["ssl", "starttls"]
    };

    /**
     * Render helpers - CONFIG_OVERVIEW entry lookup + source badge meta.
     */
    function _cfgItemByKey(key) {
        var ov = window.DH_CONFIG_OVERVIEW || {};
        if (ov.items && ov.items[key]) return ov.items[key];
        var g = ov.groups || {};
        for (var gk in g) {
            if (!g.hasOwnProperty(gk)) continue;
            var list = g[gk];
            for (var i = 0; i < list.length; i++) {
                if (list[i] && list[i].key === key) return list[i];
            }
        }
        return null;
    }

    function _sourceBadgeMeta(source) {
        if (source === "ui") return { cls: "dh-badge-listed", text: "Configured via CRM UI" };
        if (source === "env") return { cls: "dh-badge-amber", text: "Configured via .env" };
        if (source === "default") return { cls: "", text: "Default" };
        return { cls: "", text: "Not configured" };
    }

    /** Real source of the 1st key of the strict mapping (never raw key text).
     *  custom_mail is special - the badge reflects the ACTIVE transport
     *  (PurelyMail vs Custom SMTP/IMAP) and the configuration state, instead of
     *  relying only on MAIL_PROVIDER (false positive "configured"). */
    function _connectorSourceMeta(c) {
        if (c.key === "custom_mail") {
            var tr = window.DH_ACTIVE_MAIL_TRANSPORT;
            if (tr && tr.provider) {
                if (tr.provider === "custom") {
                    if (tr.smtp_configured || tr.imap_configured) {
                        return { cls: "dh-badge-listed", text: "Custom SMTP/IMAP active" };
                    }
                    return { cls: "dh-badge-cf", text: "Custom selected, incomplete" };
                }
                return { cls: "dh-badge-amber", text: "PurelyMail is the active transport" };
            }
        }
        var meta = { cls: "", text: "Not configured" };
        var keys = CONNECTOR_KEYS_MAP[c.key];
        if (keys && keys.length) {
            var item = _cfgItemByKey(keys[0]);
            if (item && item.source) {
                meta = _sourceBadgeMeta(item.source);
            }
        }
        return meta;
    }

    function _connectorCardHtml(c, st, stObj) {
        var badgeClass = "dh-badge-amber";
        var badgeLabel = "Not configured (.env)";
        if (st === "ok" || st === "configured") {
            badgeClass = "dh-badge-listed";
            badgeLabel = st === "ok" ? "Connected (Live)" : "Configured (.env)";
        } else if (st !== "not_configured") {
            badgeClass = "dh-badge-cf";
            badgeLabel = "Error / Key";
        }

        var detail = stObj.model ? ("Model: " + stObj.model) : (stObj.detail || stObj.message || ("Variables: " + c.env));
        var latencyHtml = stObj.latency_ms
            ? '<span class="dh-badge dh-badge-pending" id="latency-badge-' + escapeHtml(c.key) + '" style="font-size:10px; padding:2px 6px;">' + stObj.latency_ms + ' ms</span>'
            : '<span class="dh-badge dh-badge-pending" id="latency-badge-' + escapeHtml(c.key) + '" style="display:none; font-size:10px; padding:2px 6px;"></span>';

        var syncBtnHtml = c.canSync
            ? '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" id="btn-sync-' + escapeHtml(c.key) + '" onclick="syncSingleConnectorData(\'' + escapeHtml(c.key) + '\', \'' + escapeHtml(c.syncType) + '\')">Sync</button>'
            : '';

        var srcMeta = _connectorSourceMeta(c);
        var srcExtra = srcMeta.cls === "" ? " background:var(--dh-bg-subtle); color:var(--dh-text-muted);" : "";

        // data-search = filterable text (name + env + key) for the quick search
        var searchHay = ((c.name || "") + " " + (c.env || "") + " " + (c.key || "")).toLowerCase();
        return (
            '<div data-search="' + escapeHtml(searchHay) + '" style="border:1px solid var(--dh-border); border-radius:12px; padding:14px 16px; background:var(--dh-bg-subtle); display:flex; flex-direction:column; justify-content:space-between; gap:10px;">' +
            '<div>' +
            '<div style="display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:6px;">' +
            '<span style="font-weight:700; font-size:13.5px; color:var(--dh-text-main);">' + escapeHtml(c.name) + '</span>' +
            '<div style="display:flex; align-items:center; gap:6px;">' +
            latencyHtml +
            '<span class="dh-badge ' + badgeClass + '" id="status-badge-' + escapeHtml(c.key) + '" style="font-size:11px; padding:2px 8px;">' + escapeHtml(badgeLabel) + '</span>' +
            '</div>' +
            '</div>' +
            '<div style="font-size:11.5px; color:var(--dh-text-secondary); line-height:1.4;" id="detail-box-' + escapeHtml(c.key) + '">' + escapeHtml(detail) + '</div>' +
            '</div>' +
            '<div style="display:flex; justify-content:space-between; align-items:center; padding-top:8px; border-top:1px solid var(--dh-border); gap:8px;">' +
            '<div style="display:flex; align-items:center; gap:6px; min-width:0;">' +
            '<span class="dh-badge ' + srcMeta.cls + '" id="source-badge-' + escapeHtml(c.key) + '" style="font-size:10px; padding:2px 6px; flex-shrink:0;' + srcExtra + '">' + escapeHtml(srcMeta.text) + '</span>' +
            '<code style="font-size:10px; color:var(--dh-text-muted); overflow:hidden; text-overflow:ellipsis; white-space:nowrap; max-width:120px;">' + escapeHtml(c.env) + '</code>' +
            '</div>' +
            '<div style="display:inline-flex; gap:6px; flex-shrink:0;">' +
            '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" id="btn-probe-' + escapeHtml(c.key) + '" onclick="probeSingleConnectorLive(\'' + escapeHtml(c.key) + '\')">Test</button>' +
            '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-connector-key="' + escapeHtml(c.key) + '" onclick="openConnectorConfigModal(\'' + escapeHtml(c.key) + '\')">Configure</button>' +
            syncBtnHtml +
            '</div>' +
            '</div>' +
            '</div>'
        );
    }

    /**
     * Connector matrix rendered in 5 distinct visual sections
     * (Registrars / Marketplaces / DNS-CatchAll-Alerts / AI Models & Custom AI / News APIs).
     * DOM IDs per card are preserved: btn-probe-<key>, btn-sync-<key>,
     * status-badge-<key>, latency-badge-<key>, detail-box-<key>, source-badge-<key>.
     */
    function renderDefault16ApiCards(apiStatuses) {
        var grid = document.getElementById("settings-api-cards-grid");
        if (!grid) return;
        grid.style.cssText = "display:flex; flex-direction:column; gap:18px;";

        var okCount = 0;
        var statusMap = {};
        ALL_CONNECTORS_CONFIG.forEach(function (c) {
            var stObj = apiStatuses[c.key] || {};
            var st = stObj.status || "not_configured";
            if (st === "ok" || st === "configured") okCount++;
            statusMap[c.key] = { st: st, stObj: stObj };
        });

        grid.innerHTML = CONNECTOR_CATEGORIES.map(function (cat) {
            var cards = ALL_CONNECTORS_CONFIG.filter(function (c) { return c.category === cat.id; });
            var cardsHtml = cards.map(function (c) {
                var s = statusMap[c.key];
                return _connectorCardHtml(c, s.st, s.stObj);
            }).join("");
            return (
                '<div>' +
                '<div style="display:flex; align-items:baseline; gap:8px; flex-wrap:wrap; margin-bottom:10px;">' +
                '<h4 style="margin:0; font-size:13.5px; font-weight:700; color:var(--dh-text-main);">' + escapeHtml(cat.title) + '</h4>' +
                '<span style="font-size:11.5px; color:var(--dh-text-secondary);">' + escapeHtml(cat.desc) + '</span>' +
                '</div>' +
                '<div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(290px, 1fr)); gap:14px;">' + cardsHtml + '</div>' +
                '</div>'
            );
        }).join("");

        var counterEl = document.getElementById("settings-api-online-counter");
        if (counterEl) counterEl.textContent = okCount + " Active Connectors";
        var headerPill = document.getElementById("dh-system-status-text");
        if (headerPill) headerPill.textContent = okCount + " APIs Online";
        // Re-apply the current quick-search filter after a re-render
        var _searchEl = document.getElementById("settings-connector-search");
        if (_searchEl && _searchEl.value) window.filterConnectorCards(_searchEl.value);
    }

    /**
     * Quick search of the connector cards (name / .env variable / key).
     * Sections without visible cards are hidden.
     */
    window.filterConnectorCards = function (query) {
        var grid = document.getElementById("settings-api-cards-grid");
        if (!grid) return;
        var q = (query || "").trim().toLowerCase();
        var cards = grid.querySelectorAll("[data-search]");
        Array.prototype.forEach.call(cards, function (card) {
            var hay = (card.getAttribute("data-search") || "").toLowerCase();
            var match = !q || hay.indexOf(q) !== -1;
            card.style.display = match ? "" : "none";
        });
        var sections = grid.children;
        for (var i = 0; i < sections.length; i++) {
            var sec = sections[i];
            var secCards = sec.querySelectorAll("[data-search]");
            var anyVisible = false;
            Array.prototype.forEach.call(secCards, function (c) {
                if (c.style.display !== "none") anyVisible = true;
            });
            sec.style.display = anyVisible ? "" : "none";
        }
    };

    /**
     * Tests the connection of a single connector, measures latency and updates the card visually
     */
    window.probeSingleConnectorLive = function (connectorKey) {
        var btn = document.getElementById("btn-probe-" + connectorKey);
        var badge = document.getElementById("status-badge-" + connectorKey);
        var latBadge = document.getElementById("latency-badge-" + connectorKey);
        var detBox = document.getElementById("detail-box-" + connectorKey);

        if (btn) btn.textContent = "...";
        if (latBadge) {
            latBadge.style.display = "inline-flex";
            latBadge.textContent = "Ping...";
        }

        _runAct("probeConn:" + connectorKey, function () {
            return fetch("/api/settings/probe/" + encodeURIComponent(connectorKey), { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    if (btn) btn.textContent = "Test";
                var lat = res.latency_ms ? res.latency_ms + " ms" : "";
                if (latBadge) {
                    if (lat) {
                        latBadge.style.display = "inline-flex";
                        latBadge.textContent = lat;
                    } else {
                        latBadge.style.display = "none";
                    }
                }
                var ok = res.status === "ok" || res.success;
                if (badge) {
                    badge.className = "dh-badge " + (ok ? "dh-badge-listed" : (res.status === "not_configured" ? "dh-badge-amber" : "dh-badge-cf"));
                    badge.textContent = ok ? "Connected (" + lat + ")" : (res.status === "not_configured" ? "Not configured" : "Error");
                }
                if (detBox) {
                    detBox.textContent = res.detail || res.message || "Diagnostic complete.";
                }
                window.showDhToast(connectorKey + " : " + (res.message || "Test complete") + (lat ? " (" + lat + ")" : ""), !ok);
            })
                .catch(function (err) {
                    if (btn) btn.textContent = "Test";
                    if (latBadge) latBadge.style.display = "none";
                    if (badge) {
                        badge.className = "dh-badge dh-badge-cf";
                        badge.textContent = "Network error";
                    }
                    window.showDhToast(connectorKey + " : Network error (" + err + ")", true);
                });
        }, { btn: btn, label: "Probe " + connectorKey });
    };

    /**
     * Triggers the data sync of a single connector to portfolio.db
     */
    window.syncSingleConnectorData = function (connectorKey, syncType) {
        var btn = document.getElementById("btn-sync-" + connectorKey);
        if (btn) btn.textContent = "Sync...";
        window.showDhToast("Syncing " + connectorKey + " to portfolio.db in progress...");

        var url = "/api/sync/marketplace/" + encodeURIComponent(connectorKey);
        if (syncType === "registrar") {
            url = "/api/sync/registrar/" + encodeURIComponent(connectorKey);
        } else if (syncType === "service") {
            url = "/api/sync/services/" + encodeURIComponent(connectorKey);
        }

        _runAct("syncConn:" + connectorKey, function () {
            return fetch(url, { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    if (btn) btn.textContent = "Sync";
                var lat = res.latency_ms ? " (" + res.latency_ms + " ms)" : "";
                if (res && res.success) {
                    var summary = res.message || (connectorKey + " synced successfully.");
                    window.showDhToast(summary + lat);
                    window.loadPortfolioFromDb();
                    if (typeof window.renderMarketplaceMirrorTable === "function") {
                        window.renderMarketplaceMirrorTable();
                    }
                } else {
                    window.showDhToast("Sync failed " + connectorKey + ": " + ((res && res.error) || "Unknown error"), true);
                }
            })
                .catch(function (err) {
                    if (btn) btn.textContent = "Sync";
                    window.showDhToast("Sync network error " + connectorKey + ": " + err, true);
                });
        }, { btn: btn, label: "Sync " + connectorKey });
    };

    /**
     * Tests all configurable connectors simultaneously
     */
    window.probeAll16ApisLive = function () {
        if (window._probeAllRunning) {
            window.showDhToast("A full diagnostic is already running.", true);
            return;
        }
        _runAct("probeAll16", function () {
            window._probeAllRunning = true;
            window.showDhToast("Live latency and connection diagnostic across all APIs...");
            var keys = ALL_CONNECTORS_CONFIG.map(function (c) { return c.key; });
            var completed = 0;
            return new Promise(function (resolve) {
                keys.forEach(function (k) {
            fetch("/api/settings/probe/" + encodeURIComponent(k), { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    completed++;
                    var badge = document.getElementById("status-badge-" + k);
                    var latBadge = document.getElementById("latency-badge-" + k);
                    var detBox = document.getElementById("detail-box-" + k);
                    var lat = res.latency_ms ? res.latency_ms + " ms" : "";
                    if (latBadge) {
                        if (lat) {
                            latBadge.style.display = "inline-flex";
                            latBadge.textContent = lat;
                        } else {
                            latBadge.style.display = "none";
                        }
                    }
                    var ok = res.status === "ok" || res.success;
                    if (badge) {
                        badge.className = "dh-badge " + (ok ? "dh-badge-listed" : (res.status === "not_configured" ? "dh-badge-amber" : "dh-badge-cf"));
                        badge.textContent = ok ? "Connected (" + lat + ")" : (res.status === "not_configured" ? "Not configured" : "Error");
                    }
                    if (detBox && (res.detail || res.message)) {
                        detBox.textContent = res.detail || res.message;
                    }
                    if (completed === keys.length) {
                        window._probeAllRunning = false;
                        window.showDhToast("Full diagnostic complete: " + completed + " connectors audited.");
                        resolve({ completed: completed });
                    }
                })
                .catch(function (err) {
                    completed++;
                    var badge = document.getElementById("status-badge-" + k);
                    var latBadge = document.getElementById("latency-badge-" + k);
                    var detBox = document.getElementById("detail-box-" + k);
                    if (latBadge) latBadge.style.display = "none";
                    if (badge) {
                        badge.className = "dh-badge dh-badge-cf";
                        badge.textContent = "Network error";
                    }
                    if (detBox) detBox.textContent = "Network error: " + err;
                    if (completed === keys.length) {
                        window._probeAllRunning = false;
                        window.showDhToast("Full diagnostic complete: " + completed + " connectors audited (some unreachable).", true);
                        resolve({ completed: completed, partial: true });
                    }
                });
                });
            });
        }, { label: "Probe All APIs" });
    };

    /**
     * Subtab 2: dynamic table for managing NS Locking & Records per domain
     */
    window.renderSettingsNsLockTable = function () {
        var tbody = document.getElementById("settings-nslock-tbody");
        if (!tbody) return;

        var filterEl = document.getElementById("settings-nslock-filter");
        var mode = filterEl ? filterEl.value : "all";
        // Search by domain name (in addition to the lock state filter)
        var searchEl = document.getElementById("settings-nslock-search");
        var searchQ = searchEl ? (searchEl.value || "").trim().toLowerCase() : "";
        var domains = window.DH_STATE.domains || [];

        var list = domains.filter(function (d) {
            var dom = (d.domain_name || "").toLowerCase();
            if (searchQ && dom.indexOf(searchQ) === -1) return false;
            var locked = window.isDomainNsLocked(d);
            var isCf = window.hasCloudflareNameservers(d);
            if (mode === "locked") return locked;
            if (mode === "cloudflare") return isCf;
            if (mode === "unlocked") return !locked;
            return true;
        });

        if (!list.length) {
            tbody.innerHTML = '<tr><td colspan="7" style="text-align:center; padding:24px; color:var(--dh-text-muted);">No domain in portfolio.db for this filter.</td></tr>';
            return;
        }

        tbody.innerHTML = list.map(function (d) {
            var dom = d.domain_name || "";
            var locked = window.isDomainNsLocked(d);
            var recsOpen = window.canPushRecordsOnActiveNs(d);
            var dnsTarget = window.resolveActiveDnsTarget(d);

            var nsBadge = locked
                ? '<span class="dh-badge dh-badge-cf">NS Locked (Keep NS)</span>'
                : '<span class="dh-badge dh-badge-listed">NS Modifiable</span>';

            var recBadge = recsOpen
                ? '<span class="dh-badge dh-badge-listed">All Records Allowed (A/CNAME/MX/TXT)</span>'
                : '<span class="dh-badge dh-badge-pending">TXT Allowed | A/CNAME Protected</span>';

            return (
                "<tr>" +
                "<td><strong>" + escapeHtml(dom) + "</strong></td>" +
                "<td>" + escapeHtml(d.registrar || "-") + "</td>" +
                '<td style="font-size:12px; color:var(--dh-text-secondary);"><code>' + escapeHtml(d.current_nameservers || "Default") + "</code></td>" +
                "<td><strong>" + escapeHtml(dnsTarget.provider) + "</strong></td>" +
                "<td>" + nsBadge + "</td>" +
                "<td>" + recBadge + "</td>" +
                '<td style="text-align:right;">' +
                '<div style="display:inline-flex; gap:6px;">' +
                '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" data-domain="' + escapeHtml(dom) + '" onclick="toggleDomainNsLock(this.getAttribute(\'data-domain\')); renderSettingsNsLockTable();">' +
                (locked ? "Unlock" : "Lock NS") +
                "</button>" +
                '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" data-domain="' + escapeHtml(dom) + '" onclick="openDomainActionsModal(this.getAttribute(\'data-domain\'))">Manage Records</button>' +
                "</div>" +
                "</td>" +
                "</tr>"
            );
        }).join("");
    };

    // renderTxtEnvTable (legacy 4 columns: mp / env / host / value)
    // was removed - it caused a column shift with the 5-column thead
    // (Marketplace / Host / TXT Value / Source / Actions). The TXT table is now
    // rendered only by renderInteractiveTxtTable (5 columns, aligned with the thead).

    function renderDnsPresetsList(presets) {
        var box = document.getElementById("settings-dns-presets-list");
        if (!box) return;
        if (!Array.isArray(presets) || !presets.length) {
            box.innerHTML =
                '<div style="padding:12px; background:var(--dh-bg-subtle); border:1px solid var(--dh-border); border-radius:8px; font-size:12.5px; color:var(--dh-text-muted);">' +
                "No preset recorded in the <code>dns_presets</code> table (portfolio.db)." +
                "</div>";
            return;
        }
        box.innerHTML = presets.map(function (p) {
            var title = p.name || p.preset_name || "Preset DNS";
            // Real columns of the dns_presets table: nameserver_1..4
            var nsParts = ["nameserver_1", "nameserver_2", "nameserver_3", "nameserver_4"]
                .map(function (k) { return (p[k] != null ? String(p[k]) : "").trim(); })
                .filter(function (v) { return v !== ""; });
            var desc = String(p.description || "").trim();
            var sub;
            if (nsParts.length) {
                sub = nsParts.join(", ") + (desc ? " - " + desc : "");
            } else {
                // Fallback: older rows without nameserver_N columns
                sub = String(p.nameservers || desc || "");
            }
            return (
                '<div style="padding:10px 14px; background:var(--dh-bg-subtle); border:1px solid var(--dh-border); border-radius:8px; display:flex; justify-content:space-between; align-items:center;">' +
                "<div><strong>" + escapeHtml(title) + '</strong><div style="font-size:11.5px; color:var(--dh-text-muted);">' + escapeHtml(sub) + "</div></div>" +
                '<span class="dh-badge dh-badge-listed">portfolio.db</span>' +
                "</div>"
            );
        }).join("");
    }

    /**
     * Subtab 4: default financial settings (app_settings & .env)
     */
    function populatePricingSettingsInputs(defaults) {
        var cfg = Object.assign({}, window.CRM_RUNTIME_CONFIG || {}, defaults || {});
        var setVal = function (id, v) {
            var el = document.getElementById(id);
            if (el && v !== undefined && v !== null && v !== "") {
                el.value = v;
            }
        };
        setVal("set-sellerhub-min-floor", cfg.sellerhubMinOfferUsd);
        setVal("set-default-min-offer", cfg.defaultMinOfferUsd);
        setVal("set-default-floor", cfg.defaultFloorPriceUsd);
        setVal("set-default-bin", cfg.defaultBuyNowUsd);
        setVal("set-default-target", cfg.defaultTargetPriceUsd);
    }

    window.saveInvestorPricingDefaults = function () {
        var payload = {
            sellerhubMinOfferUsd: Number(document.getElementById("set-sellerhub-min-floor").value) || 100,
            defaultMinOfferUsd: Number(document.getElementById("set-default-min-offer").value) || 100,
            defaultFloorPriceUsd: Number(document.getElementById("set-default-floor").value) || 500,
            defaultBuyNowUsd: Number(document.getElementById("set-default-bin").value) || 1000,
            defaultTargetPriceUsd: Number(document.getElementById("set-default-target").value) || 800
        };

        var prevConfig = Object.assign({}, window.CRM_RUNTIME_CONFIG || {});
        window.CRM_RUNTIME_CONFIG = Object.assign(window.CRM_RUNTIME_CONFIG || {}, payload);

        _runAct("savePricingDefaults", function () {
            return fetch("/api/settings/pricing", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                if (out.ok && out.data.success !== false) {
                    window.showDhToast("Financial settings saved in app_settings (portfolio.db).");
                } else {
                    window.CRM_RUNTIME_CONFIG = prevConfig;
                    window.showDhToast("Financial settings save failed: " + ((out.data && out.data.error) || window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window.CRM_RUNTIME_CONFIG = prevConfig;
                window.showDhToast("Financial settings request failed (network error): " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Save Pricing Defaults" });
    };

    /**
     * Subtab 5: PurelyMail Catch-All
     */
    function populatePurelymailConfigSummary(pmCfg) {
        var setTxt = function (id, val) {
            var el = document.getElementById(id);
            if (el && val) el.textContent = val;
        };
        setTxt("pm-cfg-target", pmCfg.target_email_masked || "Not configured (.env)");
        if (pmCfg.mx_server) setTxt("pm-cfg-mx", pmCfg.mx_server);
        if (pmCfg.push_dkim !== undefined) setTxt("pm-cfg-dkim", pmCfg.push_dkim ? "DKIM + DMARC Active" : "MX + SPF only");
        if (pmCfg.account_credit) setTxt("pm-cfg-credit", "$" + pmCfg.account_credit + " USD");
    }

    /**
     * Loads the renewal cost arbitration comparator by TLD
     */
    window.loadRenewalArbitrageTable = function (opts) {
        var tbody = document.getElementById("settings-renewal-arbitrage-tbody");
        var badge = document.getElementById("settings-arbitrage-savings-badge");
        var diagBox = document.getElementById("settings-arbitrage-diagnostics");
        if (!tbody) return;
        if (window._ARBITRAGE_LOADING) return; // anti-duplication lock: never fire parallel duplicate requests
        window._ARBITRAGE_LOADING = true;

        var arbUrl = "/api/registrar/renewal_arbitrage" + (opts && opts.refresh ? "?refresh=1" : "");

        tbody.innerHTML = '<tr><td colspan="6" style="text-align:center; padding:18px; color:var(--dh-text-muted);">Querying the registrar rate cards (up to ~10 s)...</td></tr>';
        if (badge) { badge.className = "dh-badge dh-badge-pending"; badge.textContent = "Calculating..."; }
        if (diagBox) { diagBox.style.display = "none"; diagBox.innerHTML = ""; }

        // Client-side timeout (the backend is at 8 s strict) so that
        // the tab never appears "stuck" if the network hangs.
        var controller = (window.AbortController) ? new AbortController() : null;
        var timeoutId = controller ? setTimeout(function () { controller.abort(); }, 15000) : null;

        fetch(arbUrl, { headers: { Accept: "application/json" }, signal: controller ? controller.signal : undefined })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (timeoutId) clearTimeout(timeoutId);
                if (!data || !Array.isArray(data.arbitrage) || !data.arbitrage.length) {
                    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center; padding:18px; color:var(--dh-text-muted);">No arbitration data available.</td></tr>';
                    renderArbitrageDiagnostics(diagBox, data ? data.registrar_diagnostics : null);
                    return;
                }
                // Per-registrar diagnostics (WHY a TLD has no live offer)
                renderArbitrageDiagnostics(diagBox, data.registrar_diagnostics);
                // Evidence = total count of real offers across all TLDs
                var totalOffers = data.arbitrage.reduce(function (n, row) { return n + ((row.offers || []).length); }, 0);
                if (badge) {
                    var sav = Number(data.total_potential_annual_savings_usd || 0);
                    if (totalOffers === 0) {
                        badge.className = "dh-badge dh-badge-cf";
                        badge.textContent = "No live offers (see registrar diagnostics)";
                    } else if (sav > 0) {
                        badge.className = "dh-badge dh-badge-listed";
                        badge.textContent = "Potential savings: $" + sav.toFixed(2) + " / year";
                    } else {
                        badge.className = "dh-badge dh-badge-listed";
                        badge.textContent = "Optimal rates (" + totalOffers + " live offers)";
                    }
                }
                tbody.innerHTML = data.arbitrage.map(function (row) {
                    var offers = row.offers || [];
                    var offersStr = offers.map(function (o) {
                        return escapeHtml(o.registrar) + ": $" + Number(o.renewal_usd).toFixed(2);
                    }).join(" | ") || "-";
                    var savVal = Number(row.potential_annual_saving_usd || 0);
                    var savBadge;
                    if (offers.length === 0) {
                        savBadge = '<span class="dh-badge dh-badge-cf">No live offers</span>';
                    } else if (savVal > 0) {
                        savBadge = '<span class="dh-badge dh-badge-listed">-$' + savVal.toFixed(2) + "/yr</span>";
                    } else {
                        savBadge = '<span class="dh-badge dh-badge-pending">Already optimal</span>';
                    }
                    return (
                        "<tr>" +
                        "<td><strong><code>" + escapeHtml(row.tld) + "</code></strong></td>" +
                        "<td>" + escapeHtml(row.domains_count) + " domain(s)</td>" +
                        "<td>$" + Number(row.current_avg_renewal_usd || 0).toFixed(2) + "</td>" +
                        "<td><strong>" + escapeHtml(row.best_registrar || "-") + "</strong>" +
                        (row.best_renewal_usd ? " ($" + Number(row.best_renewal_usd).toFixed(2) + ")" : "") + "</td>" +
                        '<td style="font-size:11.5px; color:var(--dh-text-secondary);">' + offersStr + "</td>" +
                        '<td style="text-align:right;">' + savBadge + "</td>" +
                        "</tr>"
                    );
                }).join("");
            })
            .catch(function () {
                if (timeoutId) clearTimeout(timeoutId);
                tbody.innerHTML = '<tr><td colspan="6" style="text-align:center; padding:18px; color:var(--dh-text-muted);">Unable to load the renewal comparator (timeout or network error).</td></tr>';
                if (badge) { badge.className = "dh-badge dh-badge-cf"; badge.textContent = "Unavailable"; }
            })
            .then(function () { window._ARBITRAGE_LOADING = false; });
    };

    /**
     * Renders the per-registrar diagnostics (status/count/error) to explain
     * WHY a TLD has no live offer at all (invalid key, timeout, ...).
     */
    function renderArbitrageDiagnostics(box, diagnostics) {
        if (!box) return;
        if (!diagnostics || typeof diagnostics !== "object" || !Object.keys(diagnostics).length) {
            box.style.display = "none";
            box.innerHTML = "";
            return;
        }
        var entries = Object.keys(diagnostics).map(function (name) {
            var e = diagnostics[name] || {};
            var status = e.status || "unknown";
            var cls = status === "ok" ? "dh-badge-listed" : (status === "timeout" ? "dh-badge-pending" : "dh-badge-cf");
                var label = status === "ok" ? ("OK | " + (e.count || 0) + " TLD") : status;
            var err = e.error ? ('<div style="font-size:11px; color:var(--dh-text-muted); margin-top:3px;">' + escapeHtml(e.error) + '</div>') : "";
            return (
                '<div style="padding:8px 10px; border:1px solid var(--dh-border); border-radius:8px; background:var(--dh-bg-subtle);">' +
                '<div style="display:flex; align-items:center; gap:8px; font-size:12.5px; font-weight:600;">' +
                '<span>' + escapeHtml(name) + '</span>' +
                '<span class="dh-badge ' + cls + '" style="font-size:10px; padding:2px 6px;">' + escapeHtml(label) + '</span>' +
                '</div>' + err +
                '</div>'
            );
        }).join("");
        box.innerHTML = '<div style="display:grid; grid-template-columns:repeat(auto-fill, minmax(240px, 1fr)); gap:8px;">' + entries + '</div>';
        box.style.display = "block";
    }

    function renderPurelymailPendingList() {
        var box = document.getElementById("settings-purelymail-pending-list");
        if (!box) return;
        var pending = (window.DH_STATE.domains || []).filter(function (d) {
            return (d.status || "Actif") === "Actif" && String(d.catchall_status || "").indexOf("Pending") !== -1;
        });

        if (!pending.length) {
            box.innerHTML = '<span class="dh-badge dh-badge-listed">No domain in Pending status in portfolio.db.</span>';
            return;
        }

        box.innerHTML = pending.map(function (d) {
            return (
                '<div style="display:inline-flex; align-items:center; gap:8px; padding:6px 12px; margin:4px; border:1px solid var(--dh-border); border-radius:8px; background:#ffffff;">' +
                "<strong>" + escapeHtml(d.domain_name) + "</strong>" +
                '<span class="dh-badge dh-badge-pending">' + escapeHtml(d.catchall_status) + "</span>" +
                "</div>"
            );
        }).join("");
    }

    window.recheckAllPendingPurelymail = function () {
        _runAct("pmRecheckAll", function () {
            window.showDhToast("PurelyMail sync to portfolio.db started...");
            return fetch("/api/purelymail/recheck-all", { method: "POST" })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                if (out.ok && out.data.success !== false) {
                    window.loadPortfolioFromDb();
                    window.showDhToast("purelymail_sync table updated in portfolio.db.");
                } else {
                    window.showDhToast("PurelyMail recheck failed: " + ((out.data && out.data.error) || window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window.showDhToast("PurelyMail recheck request failed (network error): " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Recheck PurelyMail DNS" });
    };

    window.syncAllCatchallToPurelymailInbox = function () {
        _runAct("pmSyncRouting", function () {
            window.showDhToast("Unifying the Catch-All rules to your internal PurelyMail inbox and generating the App Password...");
            return fetch("/api/purelymail/inbox/sync-routing", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({})
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (!res || !res.success) {
                    window.showDhToast("PurelyMail Routing: " + ((res && res.error) || "Error"), true);
                    return;
                }
                window.showDhToast(res.message || "All Catch-All rules now point to your CRM PurelyMail inbox.");
                window.loadPortfolioFromDb();
                if (typeof window.loadPurelymailInbox === "function") {
                    window.loadPurelymailInbox();
                }
            })
            .catch(function (err) {
                window.showDhToast("PurelyMail network error: " + err, true);
            });
        }, { label: "Sync Catch-All Routing" });
    };

    /**
     * Subtab 6: exact inspector of the application tables in portfolio.db.
     * P3-2: the table list is DYNAMIC - it comes from the overview API
     * (`tables`, internal sqlite_% tables excluded server-side). The
     * hardcoded meta list is only a fallback when the API call failed, and
     * provides role labels for the known tables.
     */
    function renderDbTablesInspector(countsMap, apiTables) {
        var tbody = document.getElementById("settings-db-tables-tbody");
        if (!tbody) return;

        var syncCounts = (window.DH_STATE && window.DH_STATE.syncCounts) || window.INITIAL_SYNC_COUNTS || {};
        var fallbackMap = {
            domains: (window.DH_STATE && window.DH_STATE.domains) ? window.DH_STATE.domains.length : undefined,
            afternic_sync: syncCounts.afternic,
            sellerhub_sync: syncCounts.sellerhub,
            atom_sync: syncCounts.atom,
            sedo_sync: syncCounts.sedo,
            dynadot_sync: syncCounts.dynadot,
            purelymail_sync: syncCounts.purelymail
        };

        var roleMap = {};
        PORTFOLIO_DB_TABLES_META.forEach(function (t) { roleMap[t.name] = t.role; });

        var tables;
        if (apiTables && apiTables.length) {
            tables = apiTables.map(function (t) {
                return { name: t.name, role: roleMap[t.name] || "" };
            });
        } else {
            // API unavailable: keep the legacy reference list (fallback only).
            tables = PORTFOLIO_DB_TABLES_META.filter(function (t) { return t.name !== "sqlite_sequence"; })
                .map(function (t) { return { name: t.name, role: t.role }; });
        }
        tbody.innerHTML = tables.map(function (t) {
            var countVal = countsMap && countsMap[t.name] !== undefined ? countsMap[t.name] : fallbackMap[t.name];
            return (
                "<tr>" +
                "<td><code>" + escapeHtml(t.name) + "</code></td>" +
                '<td style="font-size:12.5px; color:var(--dh-text-secondary);">' + escapeHtml(t.role) + "</td>" +
                '<td style="text-align:right; font-weight:700;">' + (countVal !== undefined ? escapeHtml(countVal) : "-") + "</td>" +
                "</tr>"
            );
        }).join("");
        updateDbTablesTitle(null, tables.length);
    }

    /**
     * Dynamic title "Live State of the N SQLite Tables (portfolio.db)".
     * N = number of application tables (overview `tables`, internal tables
     * excluded server-side). When N is unknown the server-rendered value
     * (Jinja dynamic count) is left untouched - never a hardcoded figure.
     */
    function updateDbTablesTitle(tables, fallbackCount) {
        var el = document.getElementById("settings-db-tables-title");
        if (!el) return;
        var n = (tables && tables.length) ? tables.length : (fallbackCount || null);
        if (n === null) return;
        el.textContent = "Live State of the " + n + " SQLite Tables (portfolio.db)";
    }

    window.sendTestTelegramAlert = function () {
        _runAct("testTelegram", function () {
            window.showDhToast("Sending a test message to Telegram...");
            return fetch("/api/settings/test-telegram", { method: "POST" })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                if (out.ok && !out.data.error) {
                    window.showDhToast("Telegram test alert sent successfully.");
                } else {
                    window.showDhToast("Telegram : " + (out.data.error || window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                window.showDhToast("Telegram test request failed (network error): " + (e && e.message ? e.message : e), true);
            });
        }, { label: "Test Telegram Alert" });
    };

    /**
     * VPS Security Posture banner (VPS/CapRover, tab 1).
     * Non-sensitive data only (never any key value).
     */
    function renderSecurityPostureBanner(posture) {
        var box = document.getElementById("settings-security-posture-banner");
        if (!box) return;
        if (!posture || typeof posture !== "object") {
            box.style.display = "none";
            box.innerHTML = "";
            return;
        }
        var isVps = !!posture.is_vps_mode;
        var mk = posture.master_key_source || "generated";
        var warnings = Array.isArray(posture.warnings) ? posture.warnings : [];
        var shadowed = Array.isArray(posture.shadowed_env_keys) ? posture.shadowed_env_keys : [];
        var hasAlert = warnings.length > 0 || shadowed.length > 0;
        var border = hasAlert ? "var(--dh-rose-100)" : "var(--dh-emerald-200)";
        var bg = hasAlert ? "var(--dh-rose-50)" : "var(--dh-emerald-50)";
        var color = hasAlert ? "var(--dh-rose-600)" : "var(--dh-emerald-800)";
        var html =
            '<div style="padding:10px 14px; border:1px solid ' + border + '; background:' + bg + '; border-radius:10px; font-size:12.5px; color:' + color + ';">' +
            '<div style="font-weight:700; margin-bottom:4px;">VPS Security Posture | ' +
            (isVps ? "VPS/Container mode" : "Local mode") +
            ' | Master key: ' + escapeHtml(mk) +
            ' | Encryption: ' + escapeHtml(posture.encryption_scheme || "enc:v3") +
            (posture.cookie_secure ? " | Secure cookies: ON" : " | Secure cookies: OFF") +
            (posture.trust_proxy ? " | Proxy trust: ON" : " | Proxy trust: OFF") +
            (shadowed.length ? (" | Shadowed env keys: " + shadowed.length) : "") +
            '</div>';
        if (warnings.length) {
            html += '<ul style="margin:4px 0 0 18px; padding:0;">' + warnings.map(function (w) {
                return '<li>' + escapeHtml(w) + '</li>';
            }).join("") + '</ul>';
        }
        if (shadowed.length) {
            html += '<div style="margin-top:6px; font-size:11.5px;"><strong>DB overrides masking OS/CapRover env:</strong> ' +
                shadowed.map(function (k) { return '<code>' + escapeHtml(k) + '</code>'; }).join(", ") +
                '</div>';
        }
        html += '</div>';
        box.innerHTML = html;
        box.style.display = "block";
    }

    /**
     * Active mail transport banner (tab 5) - PurelyMail vs Custom SMTP/IMAP.
     * Never any password (only inbox_user).
     */
    function renderMailTransportBanner(transport) {
        var box = document.getElementById("settings-mail-transport-banner");
        if (!box) return;
        if (!transport || typeof transport !== "object" || !transport.provider) {
            box.style.display = "none";
            box.innerHTML = "";
            return;
        }
        var isCustom = transport.provider === "custom";
        var border = isCustom ? "var(--dh-blue-100)" : "var(--dh-emerald-200)";
        var bg = isCustom ? "var(--dh-blue-50)" : "var(--dh-emerald-50)";
        var color = isCustom ? "var(--dh-blue-600)" : "var(--dh-emerald-800)";
        var label = transport.label || (isCustom ? "Custom SMTP/IMAP" : "PurelyMail");
        var inbox = transport.inbox_user ? " | Inbox: " + escapeHtml(transport.inbox_user) : "";
        var smtp = transport.smtp_configured ? "SMTP: configured" : "SMTP: not configured";
        var imap = transport.imap_configured ? "IMAP: configured" : "IMAP: not configured";
        var html =
            '<div style="padding:10px 14px; border:1px solid ' + border + '; background:' + bg + '; border-radius:10px; font-size:12.5px; color:' + color + ';">' +
            '<div style="font-weight:700; margin-bottom:2px;">Active mail transport: ' + escapeHtml(label) + inbox + '</div>' +
            '<div style="font-size:11.5px;">' + smtp + " | " + imap + '</div>' +
            '</div>';
        box.innerHTML = html;
        box.style.display = "block";
    }


    /* === HYBRID CONFIG: CONNECTOR CONFIG MODAL === */

    var _CONNECTOR_MODAL_KEY = null;

    window.openConnectorConfigModal = function (connectorKey) {
        _CONNECTOR_MODAL_KEY = connectorKey;
        window._CURRENT_CFG_CONNECTOR_KEY = connectorKey || null;
        if (!connectorKey) return;

        var modal = document.getElementById("modal-configure-connector");
        if (!modal) return;

        var connector = ALL_CONNECTORS_CONFIG.find(function (c) { return c.key === connectorKey; });
        var titleEl = document.getElementById("modal-connector-title");
        var descEl = document.getElementById("modal-connector-desc");
        var fieldsEl = document.getElementById("cfg-connector-fields");
        var syncCk = document.getElementById("cfg-sync-env-cb");
        var syncNote = document.getElementById("cfg-sync-env-note");
        var statusEl = document.getElementById("cfg-save-status");

        if (titleEl) titleEl.textContent = "Configure: " + (connector ? connector.name : connectorKey);
        if (descEl) descEl.textContent = connector ? ("Environment variables: " + connector.env) : "";
        if (fieldsEl) fieldsEl.innerHTML = '<div style="padding:16px 4px; font-size:12.5px; color:var(--dh-text-muted);">Loading live configuration (.env + portfolio.db)...</div>';
        if (statusEl) statusEl.textContent = "";
        modal.classList.add("open");

        // REFETCH LIVE - the card must always reflect the current .env.
        // The in-memory DH_CONFIG_OVERVIEW is loaded when the Settings tab opens
        // and becomes STALE if the .env is later modified manually (observed
        // symptoms: "(not set)" values + "Local .env not found" although the .env
        // was filled in). The server re-reads os.environ on every request:
        // the refetch is therefore the source of truth.
        fetch("/api/settings/config", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (cfg) {
                if (_CONNECTOR_MODAL_KEY !== connectorKey) return; // modal closed or switched
                if (cfg && cfg.success !== false) {
                    window.DH_CONFIG_OVERVIEW = cfg;
                }
                _renderConnectorConfigFields(connectorKey);
            })
            .catch(function (err) {
                if (_CONNECTOR_MODAL_KEY !== connectorKey) return;
                var f = document.getElementById("cfg-connector-fields");
                if (f) f.innerHTML = '<div style="padding:16px 4px; font-size:12.5px; color:#b91c1c;">Unable to load the configuration overview: ' + escapeHtml(String(err)) + '</div>';
            });
    };

    // Modal field rendering (extracted to be called after the live
    // refetch of /api/settings/config - values + source badges + .env sync note).
    function _renderConnectorConfigFields(connectorKey) {
        var fieldsEl = document.getElementById("cfg-connector-fields");
        var syncCk = document.getElementById("cfg-sync-env-cb");
        var syncNote = document.getElementById("cfg-sync-env-note");
        if (!fieldsEl) return;
        fieldsEl.innerHTML = "";

        // STRICT mapping (CONNECTOR_KEYS_MAP) - the old envShort heuristic and its
        // "matched = true" fallback are removed: each connector displays ONLY its
        // exact keys, verified against CONFIG_SCHEMA.
        var keys = CONNECTOR_KEYS_MAP[connectorKey] || [];
        var overview = window.DH_CONFIG_OVERVIEW || {};
        var envWritable = Boolean(overview.env_file_exists && overview.env_file_writable);

        if (syncCk) {
            // Checked by default when the local .env exists and is writable
            // (disabled only in VPS / DB-only mode).
            syncCk.checked = envWritable;
            syncCk.disabled = !envWritable;
        }
        if (syncNote) {
            syncNote.textContent = envWritable
                ? "Local .env file is writable - changes auto-sync by default (uncheck to keep DB-only)."
                : "Local .env not found or not writable (VPS / DB-only mode) - values are stored in portfolio.db only.";
        }

        keys.forEach(function (cfgKey) {
            var item = _cfgItemByKey(cfgKey) || {};
            var value = item.value || "";
            var source = item.source || "none";
            var isSecret = item.secret === true;
            var label = item.label || cfgKey;
            var meta = _sourceBadgeMeta(source);

            var fieldDiv = document.createElement("div");
            fieldDiv.style.cssText = "display:flex; flex-direction:column; gap:4px;";

            var labelEl = document.createElement("label");
            labelEl.style.cssText = "font-size:12px; font-weight:600; color:var(--dh-text-muted);";
            labelEl.textContent = label;

            var rowDiv = document.createElement("div");
            rowDiv.style.cssText = "display:flex; gap:6px; align-items:center;";

            var fieldOptions = CONNECTOR_SELECT_OPTIONS[cfgKey];
            var input;
            if (fieldOptions) {
                // SELECT with closed values (MAIL_PROVIDER / SMTP/IMAP security)
                input = document.createElement("select");
                input.className = "dh-input";
                input.style.cssText = "flex:1; font-family:monospace; font-size:12px;";
                input.dataset.key = cfgKey;
                input.dataset.secret = "0";
                input.dataset.source = source;
                var prefillSel = String(item.value_or_masked || item.value || fieldOptions[0]).toLowerCase();
                if (fieldOptions.indexOf(prefillSel) === -1) prefillSel = fieldOptions[0];
                fieldOptions.forEach(function (opt) {
                    var o = document.createElement("option");
                    o.value = opt;
                    o.textContent = opt;
                    if (opt === prefillSel) o.selected = true;
                    input.appendChild(o);
                });
                input.dataset.originalValue = prefillSel;
            } else {
                input = document.createElement("input");
                input.className = "dh-input";
                input.style.cssText = "flex:1; font-family:monospace; font-size:12px;";
                input.dataset.key = cfgKey;
                input.dataset.secret = isSecret ? "1" : "0";
                input.dataset.source = source;
            }

            if (!fieldOptions && isSecret) {
                // A secret is NEVER pre-filled; the masked last4 value signals that
                // a key already exists (via .env or via the UI) without exposing its value.
                input.type = "password";
                input.value = "";
                input.dataset.originalValue = "";
                input.placeholder = item.configured
                    ? (item.value_or_masked || "••••") + " (leave blank to keep current)"
                    : "(not set - enter to configure)";
            } else if (!fieldOptions) {
                input.type = "text";
                var prefill = item.value_or_masked || item.value || "";
                input.value = prefill;
                input.dataset.originalValue = prefill;
                input.placeholder = "(not set)";
            }

            var srcBadge = document.createElement("span");
            srcBadge.className = "dh-badge " + meta.cls;
            srcBadge.style.cssText = "font-size:10px; padding:2px 6px; flex-shrink:0;" +
                (meta.cls === "" ? " background:var(--dh-bg-subtle); color:var(--dh-text-muted);" : "");
            srcBadge.textContent = meta.text;

            rowDiv.appendChild(input);
            rowDiv.appendChild(srcBadge);
            fieldDiv.appendChild(labelEl);
            fieldDiv.appendChild(rowDiv);
            fieldsEl.appendChild(fieldDiv);

            // Reset (fallback to .env) only for overrides entered via the UI
            if (source === "ui") {
                var resetBtn = document.createElement("button");
                resetBtn.type = "button";
                resetBtn.className = "dh-btn dh-btn-sm dh-btn-outline";
                resetBtn.style.cssText = "font-size:10px; padding:2px 8px; margin-top:2px; align-self:flex-end;";
                resetBtn.textContent = "Reset to .env";
                resetBtn.addEventListener("click", function () {
                    clearConfigOverrideKey(cfgKey);
                });
                fieldDiv.appendChild(resetBtn);
            }
        });
    }

    window.closeConnectorConfigModal = function () {
        var modal = document.getElementById("modal-configure-connector");
        if (modal) modal.classList.remove("open");
        _CONNECTOR_MODAL_KEY = null;
        window._CURRENT_CFG_CONNECTOR_KEY = null;
    };

    /**
     * IMMEDIATELY tests the key already active (.env / DB) for the connector
     * open in the modal, without re-entering and without closing - result +
     * latency in #cfg-save-status.
     */
    window.testCurrentConnectorFromModal = function () {
        var connectorKey = window._CURRENT_CFG_CONNECTOR_KEY || _CONNECTOR_MODAL_KEY;
        var statusEl = document.getElementById("cfg-save-status");
        var btn = document.getElementById("cfg-test-current-btn");
        if (!connectorKey) {
            if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">No connector selected.</span>';
            return;
        }
        if (btn) { btn.disabled = true; btn.textContent = "Testing..."; }
        if (statusEl) {
            statusEl.innerHTML = '<span style="color:var(--dh-text-muted);">Testing the current key (' +
                escapeHtml(connectorKey) + ') without re-entering it...</span>';
        }

        fetch("/api/settings/probe/" + encodeURIComponent(connectorKey), { method: "POST", headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (btn) { btn.disabled = false; btn.textContent = "Test Current Key"; }
                var lat = res && res.latency_ms ? " (" + res.latency_ms + " ms)" : "";
                var ok = res && (res.status === "ok" || res.status === "configured");
                var msg = (res && (res.detail || res.message)) || "Diagnostic complete";
                var cls = ok ? "dh-badge-listed" : ((res && res.status === "not_configured") ? "dh-badge-amber" : "dh-badge-cf");
                if (statusEl) {
                    statusEl.innerHTML = '<span class="dh-badge ' + cls + '">' + escapeHtml(msg) + '</span>' +
                        (lat ? ' <span style="color:var(--dh-text-muted);">' + escapeHtml(lat) + '</span>' : "");
                }
                window.showDhToast(connectorKey + " : " + msg + lat, !ok);
            })
            .catch(function (err) {
                if (btn) { btn.disabled = false; btn.textContent = "Test Current Key"; }
                if (statusEl) {
                    statusEl.innerHTML = '<span style="color:#e53e3e;">Network error: ' + escapeHtml(String(err)) + '</span>';
                }
            });
    };

    window.saveConnectorConfigModal = function (runProbeAfter) {
        var fieldsEl = document.getElementById("cfg-connector-fields");
        var syncCk = document.getElementById("cfg-sync-env-cb");
        var statusEl = document.getElementById("cfg-save-status");

        if (!fieldsEl || !statusEl) return;

        var updates = [];
        // All fields (text AND password) - a new key typed in a secret field
        // must actually be sent (pre-existing bug fixed).
        // SELECTs (MAIL_PROVIDER / SMTP/IMAP security) are
        // collected the same way via [data-key] (input AND select).
        var inputs = fieldsEl.querySelectorAll("[data-key]");
        inputs.forEach(function (input) {
            var key = input.dataset.key;
            var isSecret = input.dataset.secret === "1";
            var value = input.value;

            if (!key) return;

            // For secrets: only send if non-empty (user typed a new value)
            // For non-secrets: only send if changed from original
            if (isSecret) {
                if (!value) return; // empty means "keep as is"
            } else {
                if (value === (input.dataset.originalValue || "")) return; // no change
            }

            updates.push({ key: key, value: value });
        });

        if (!updates.length) {
            statusEl.innerHTML = '<span style="color:var(--dh-text-muted);">No changes to save.</span>';
            return;
        }

        // sync_to_env ALWAYS explicit - the server syncs by default
        // when .env is writable; unchecking the box must actually send false.
        var payload = { updates: updates, sync_to_env: Boolean(syncCk && syncCk.checked) };

        _runAct("saveConnectorConfig", function () {
            return fetch("/api/settings/config", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.success) {
                    statusEl.innerHTML = '<span class="dh-badge dh-badge-listed">Saved successfully</span>';
                    window.showDhToast("Configuration saved.");
                    window.refreshAllSettingsData();
                    // Also reload runtime config if available
                    if (typeof window.loadRuntimeConfigFromServer === "function") {
                        window.loadRuntimeConfigFromServer();
                    }
                    if (runProbeAfter && _CONNECTOR_MODAL_KEY) {
                        window.probeSingleConnectorLive(_CONNECTOR_MODAL_KEY);
                    }
                    setTimeout(function () { window.closeConnectorConfigModal(); }, 1500);
                } else {
                    statusEl.innerHTML = '<span style="color:#e53e3e;">Error: ' + escapeHtml(res && res.error || "Unknown error") + '</span>';
                    window.showDhToast("Save failed: " + (res && res.error || "Unknown error"), true);
                }
            })
            .catch(function (err) {
                statusEl.innerHTML = '<span style="color:#e53e3e;">Network error</span>';
                window.showDhToast("Network error", true);
            });
        }, { label: "Save Connector Config" });
    };

    window.clearConfigOverrideKey = function (key) {
        if (!key) return;
        fetch("/api/settings/config/clear", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ key: key })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.success) {
                    window.showDhToast("Config override cleared for " + key);
                    window.openConnectorConfigModal(_CONNECTOR_MODAL_KEY || "afternic");
                    window.refreshAllSettingsData();
                } else {
                    window.showDhToast("Clear failed: " + ((res && res.error) || "Unknown"), true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error", true);
            });
    };

    /* === TXT & OWNERSHIP CENTER === */

    /**
     * Load TXT center data from API and populate interactive table
     */
    window.loadTxtCenterData = function () {
        fetch("/api/settings/txt", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data) return;
                window.DH_TXT_DATA = data;
                renderInteractiveTxtTable(data);
                renderCustomTxtList(data.custom_txts || []);
            })
            .catch(function () {});
    };

    /**
     * Render interactive 5 Marketplace TXT table with editable Host/Value, Source badge, Copy & Save
     */
    function renderInteractiveTxtTable(txtData) {
        var tbody = document.getElementById("settings-txt-env-tbody");
        if (!tbody) return;

        var marketplaces = [
            { key: "afternic", label: "Afternic", hostKey: "AFTERNIC_VERIFY_TXT_HOST", valueKey: "AFTERNIC_VERIFY_TXT_VALUE" },
            { key: "sedo", label: "Sedo", hostKey: "SEDO_VERIFY_TXT_HOST", valueKey: "SEDO_VERIFY_TXT_VALUE" },
            { key: "atom", label: "Atom", hostKey: "ATOM_VERIFY_TXT_HOST", valueKey: "ATOM_VERIFY_TXT_VALUE" },
            { key: "spaceship", label: "Spaceship", hostKey: "SPACESHIP_VERIFY_TXT_HOST", valueKey: "SPACESHIP_VERIFY_TXT_VALUE" },
            { key: "dynadot", label: "Dynadot", hostKey: "DYNADOT_VERIFY_TXT_HOST", valueKey: "DYNADOT_VERIFY_TXT_VALUE" },
            { key: "unstoppable", label: "Unstoppable Marketplace", hostKey: "UNSTOPPABLE_VERIFY_TXT_HOST", valueKey: "UNSTOPPABLE_VERIFY_TXT_VALUE" }
        ];

        var mpData = txtData.marketplace_txts || {};

        tbody.innerHTML = marketplaces.map(function (mp) {
            var info = mpData[mp.key] || {};
            var currentHost = info.host || "@";
            var currentValue = info.value || "";
            var source = info.source || "none";

            // Generate a unique ID for the inputs (using data attributes instead of onclick interpolation)
            var hostInputId = "txt-host-" + mp.key;
            var valueInputId = "txt-val-" + mp.key;

            var srcBadgeClass = source === "ui" ? "dh-badge-listed" :
                source === "env" ? "dh-badge-amber" : "dh-badge-cf";

            return (
                "<tr>" +
                "<td><strong>" + escapeHtml(mp.label) + "</strong></td>" +
                '<td><input type="text" id="' + hostInputId + '" value="' + escapeHtml(currentHost) + '" data-mp-key="' + mp.key + '" data-field="host" class="dh-input" style="font-size:12px; font-family:monospace; padding:6px 8px; width:160px;"></td>' +
                '<td><input type="text" id="' + valueInputId + '" value="' + escapeHtml(currentValue) + '" data-mp-key="' + mp.key + '" data-field="value" class="dh-input" style="font-size:12px; font-family:monospace; padding:6px 8px; width:220px;"></td>' +
                '<td><span class="dh-badge ' + srcBadgeClass + '" style="font-size:10px; padding:2px 6px;">' + escapeHtml(source) + '</span></td>' +
                '<td style="text-align:right;">' +
                '<div style="display:inline-flex; gap:4px; justify-content:flex-end;">' +
                '<button type="button" class="dh-btn dh-btn-sm dh-btn-outline" onclick="copyTxtField(\'' + valueInputId + '\')" title="Copy value">Copy</button>' +
                '<button type="button" class="dh-btn dh-btn-sm dh-btn-dark" onclick="saveSingleMarketplaceTxt(\'' + mp.key + '\')">Save</button>' +
                "</div>" +
                "</td>" +
                "</tr>"
            );
        }).join("");
    }

    window.copyTxtField = function (inputId) {
        var input = document.getElementById(inputId);
        if (!input) return;
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(input.value).then(function () {
                window.showDhToast("Copied to clipboard.");
            }).catch(function () {
                _fallbackCopy(input.value);
            });
        } else {
            _fallbackCopy(input.value);
        }
    };

    function _fallbackCopy(text) {
        var ta = document.createElement("textarea");
        ta.value = text;
        ta.style.position = "fixed";
        ta.style.left = "-9999px";
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand("copy"); window.showDhToast("Copied to clipboard."); }
        catch (e) { window.showDhToast("Copy failed.", true); }
        document.body.removeChild(ta);
    }

    /**
     * Save a single marketplace TXT token
     */
    window.saveSingleMarketplaceTxt = function (mpKey) {
        var hostInput = document.querySelector('input[data-mp-key="' + mpKey + '"][data-field="host"]');
        var valueInput = document.querySelector('input[data-mp-key="' + mpKey + '"][data-field="value"]');

        if (!hostInput || !valueInput) return;

        var hostVal = hostInput.value.trim();
        var valueVal = valueInput.value.trim();

        var syncCk = document.getElementById("txt-sync-env-cb");
        var payload = {
            marketplace: mpKey,
            host: hostVal,
            value: valueVal,
            sync_to_env: Boolean(syncCk && syncCk.checked)
        };

        fetch("/api/settings/txt", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.success) {
                    window.showDhToast(mpKey + " TXT saved.");
                    window.loadTxtCenterData();
                } else {
                    window.showDhToast("Save failed: " + ((res && res.error) || "Unknown"), true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error", true);
            });
    };

    /**
     * Save all marketplace TXT tokens at once
     */
    window.saveAllMarketplaceTxts = function () {
        var mpKeys = ["afternic", "sedo", "atom", "spaceship", "dynadot", "unstoppable"];
        var payloads = [];
        var syncCk = document.getElementById("txt-sync-env-cb");

        mpKeys.forEach(function (mpKey) {
            var hostInput = document.querySelector('input[data-mp-key="' + mpKey + '"][data-field="host"]');
            var valueInput = document.querySelector('input[data-mp-key="' + mpKey + '"][data-field="value"]');

            if (!hostInput || !valueInput) return;

            var hostVal = hostInput.value.trim();
            var valueVal = valueInput.value.trim();

            if (!hostVal && !valueVal) return;

            var p = {
                marketplace: mpKey,
                host: hostVal,
                value: valueVal,
                sync_to_env: Boolean(syncCk && syncCk.checked)
            };
            payloads.push(p);
        });

        if (!payloads.length) {
            window.showDhToast("No TXT tokens to save.");
            return;
        }

        // Save sequentially to avoid race conditions
        _runAct("saveAllTxts", function () {
            return new Promise(function (resolve) {
                var idx = 0;
                function saveNext() {
                    if (idx >= payloads.length) {
                        window.showDhToast("All marketplace TXT tokens saved.");
                        window.loadTxtCenterData();
                        resolve({ ok: true });
                        return;
                    }
                    var p = payloads[idx];
                    idx++;
                    fetch("/api/settings/txt", {
                        method: "POST",
                        headers: { "Content-Type": "application/json", Accept: "application/json" },
                        body: JSON.stringify(p)
                    })
                        .then(function (r) { return r.json(); })
                        .then(function (res) {
                            if (res && res.success) {
                                window.showDhToast(p.marketplace + " saved.");
                            } else {
                                window.showDhToast((p.marketplace || "?") + " failed: " + ((res && res.error) || ""), true);
                            }
                            saveNext();
                        })
                        .catch(function () {
                            window.showDhToast((p.marketplace || "?") + " network error.", true);
                            saveNext();
                        });
                }
                saveNext();
            });
        }, { label: "Save Marketplace TXTs" });
    };

    /**
     * Custom TXT Records management
     */
    window.addCustomTxtRow = function () {
        var list = document.getElementById("txt-custom-list");
        if (!list) return;

        // Check max 20 entries
        var rows = list.querySelectorAll(".custom-txt-row");
        if (rows.length >= 20) {
            window.showDhToast("Maximum 20 custom TXT records reached.", true);
            return;
        }

        var row = document.createElement("div");
        row.className = "custom-txt-row";
        row.style.cssText = "display:flex; gap:6px; align-items:center;";

        var hostInput = document.createElement("input");
        hostInput.type = "text";
        hostInput.placeholder = "Host (@ or _dmarc.domain.com)";
        hostInput.className = "dh-input";
        hostInput.style.cssText = "flex:1; font-size:12px; padding:6px 8px; font-family:monospace;";

        var valueInput = document.createElement("input");
        valueInput.type = "text";
        valueInput.placeholder = "TXT Value (max 512 chars)";
        valueInput.className = "dh-input";
        valueInput.style.cssText = "flex:2; font-size:12px; padding:6px 8px; font-family:monospace;";
        valueInput.maxLength = 512;

        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "dh-btn dh-btn-sm";
        removeBtn.style.cssText = "background:var(--dh-rose-600, #e11d48); color:white;";
        removeBtn.textContent = "Remove";
        // Deletion by DOM reference - no more frozen index
        // going stale after another row is deleted. Re-render if the list is empty.
        removeBtn.addEventListener("click", function () {
            row.remove();
            var listEl = document.getElementById("txt-custom-list");
            if (listEl && listEl.querySelectorAll(".custom-txt-row").length === 0) {
                renderCustomTxtList([]);
            }
        });

        row.appendChild(hostInput);
        row.appendChild(valueInput);
        row.appendChild(removeBtn);

        // Remove placeholder message if present
        var placeholder = list.querySelector("[data-custom-placeholder]");
        if (placeholder) placeholder.remove();

        list.appendChild(row);
    };

    window.removeCustomTxtRow = function (idx) {
        var list = document.getElementById("txt-custom-list");
        if (!list) return;
        var rows = list.querySelectorAll(".custom-txt-row");
        if (rows[idx]) {
            rows[idx].remove();
        }
        // Re-index remaining rows
        list.querySelectorAll(".custom-txt-row").forEach(function (row, i) {
            row.dataset.idx = i;
        });
    };

    window.saveCustomTxts = function () {
        var list = document.getElementById("txt-custom-list");
        if (!list) return;
        var rows = list.querySelectorAll(".custom-txt-row");
        var customTxts = [];

        rows.forEach(function (row) {
            var inputs = row.querySelectorAll("input[type=text]");
            if (inputs.length >= 2) {
                var host = inputs[0].value.trim();
                var value = inputs[1].value.trim();
                if (host || value) {
                    customTxts.push({ host: host, value: value });
                }
            }
        });

        var syncCk = document.getElementById("txt-sync-env-cb");
        var payload = {
            custom_txts: customTxts,
            sync_to_env: Boolean(syncCk && syncCk.checked)
        };

        fetch("/api/settings/txt", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.success) {
                    window.showDhToast("Custom TXT records saved.");
                    window.loadTxtCenterData();
                } else {
                    window.showDhToast("Save failed: " + ((res && res.error) || "Unknown"), true);
                }
            })
            .catch(function () {
                window.showDhToast("Network error", true);
            });
    };

    function renderCustomTxtList(customs) {
        var list = document.getElementById("txt-custom-list");
        if (!list) return;
        list.innerHTML = "";

        if (!Array.isArray(customs) || !customs.length) {
            list.innerHTML = '<div data-custom-placeholder style="padding:10px; background:var(--dh-bg-subtle); border:1px dashed var(--dh-border); border-radius:8px; font-size:12px; color:var(--dh-text-muted); text-align:center;">No custom TXT records yet. Click "Add Row" to create one.</div>';
            return;
        }

        customs.forEach(function (c, idx) {
            var row = document.createElement("div");
            row.className = "custom-txt-row";
            row.style.cssText = "display:flex; gap:6px; align-items:center;";

            var hostInput = document.createElement("input");
            hostInput.type = "text";
            hostInput.value = c.host || "";
            hostInput.placeholder = "Host (@ or _dmarc.domain.com)";
            hostInput.className = "dh-input";
            hostInput.style.cssText = "flex:1; font-size:12px; padding:6px 8px; font-family:monospace;";

            var valueInput = document.createElement("input");
            valueInput.type = "text";
            valueInput.value = c.value || "";
            valueInput.placeholder = "TXT Value (max 512 chars)";
            valueInput.className = "dh-input";
            valueInput.style.cssText = "flex:2; font-size:12px; padding:6px 8px; font-family:monospace;";
            valueInput.maxLength = 512;

            var removeBtn = document.createElement("button");
            removeBtn.type = "button";
            removeBtn.className = "dh-btn dh-btn-sm";
            removeBtn.style.cssText = "background:var(--dh-rose-600, #e11d48); color:white;";
            removeBtn.textContent = "Remove";
            // Deletion by DOM reference (the frozen index went stale
            // after another row was deleted). Re-render if the list is empty.
            removeBtn.addEventListener("click", (function (r) {
                return function () {
                    r.remove();
                    var listEl = document.getElementById("txt-custom-list");
                    if (listEl && listEl.querySelectorAll(".custom-txt-row").length === 0) {
                        renderCustomTxtList([]);
                    }
                };
            })(row));

            row.appendChild(hostInput);
            row.appendChild(valueInput);
            row.appendChild(removeBtn);
            list.appendChild(row);
        });

        // Add save button
        var saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "dh-btn dh-btn-sm dh-btn-dark";
        saveBtn.style.cssText = "margin-top:8px;";
        saveBtn.textContent = "Save Custom TXTs";
        saveBtn.addEventListener("click", function () { saveCustomTxts(); });
        list.appendChild(saveBtn);
    }

    /**
     * Bulk TXT Sync & Ownership Push
     */
    window.loadActiveDomainsIntoTxtBatch = function () {
        var textarea = document.getElementById("txt-batch-domains");
        var counter = document.getElementById("txt-batch-count");
        if (!textarea) return;

        var domains = (window.DH_STATE && window.DH_STATE.domains) || [];
        var limit = Math.min(domains.length, 50);
        var list = [];

        for (var i = 0; i < limit; i++) {
            var d = domains[i];
            var name = d.domain_name || d.name || "";
            if (name) {
                list.push(name);
            }
        }

        textarea.value = list.join("\n");
        window.updateTxtBatchCounter(list.length);
        window.showDhToast("Loaded " + list.length + " active domains into the bulk textarea.");
    };

    window.updateTxtBatchCounter = function (count) {
        var counter = document.getElementById("txt-batch-count");
        if (!counter) return;
        // Without an argument (called from the textarea oninput), recompute
        // the domain count from the current content - avoids displaying
        // "[object Event] domains" (the event is passed as the first argument).
        if (count === undefined || count === null) {
            var ta = document.getElementById("txt-batch-domains");
            count = 0;
            if (ta) {
                count = ta.value.split(/\r?\n/).map(function (d) { return d.trim(); }).filter(Boolean).length;
            }
        }
        counter.textContent = (count || 0) + " domain" + (count !== 1 ? "s" : "");
    };

    window.runTxtBatchPush = function (dryRun) {
        var textarea = document.getElementById("txt-batch-domains");
        var resultsEl = document.getElementById("txt-batch-results");
        if (!textarea || !resultsEl) return;

        var domainText = textarea.value.trim();
        if (!domainText) {
            window.showDhToast("Please enter domain names (one per line) or click 'Load Active Domains'.", true);
            return;
        }

        var domains = domainText.split(/\r?\n/).map(function (d) { return d.trim(); }).filter(Boolean);

        if (!domains.length) {
            window.showDhToast("No valid domains found.", true);
            return;
        }

        if (domains.length > 50) {
            window.showDhToast("Too many domains: " + domains.length + ". Maximum is 50.", true);
            return;
        }

        // Get selected marketplaces
        var mpCbs = document.querySelectorAll(".txt-batch-mp-cb:checked");
        var selectedMps = [];
        mpCbs.forEach(function (cb) {
            selectedMps.push(cb.value);
        });

        var includeCustom = document.getElementById("txt-include-custom-cb");
        var payload = {
            domains: domains,
            marketplaces: selectedMps,
            include_custom: Boolean(includeCustom && includeCustom.checked),
            dry_run: Boolean(dryRun)
        };

        var btnText = dryRun ? "Previewing..." : "Pushing...";
        _runAct("txtBatchPush:" + (dryRun ? "dry" : "live"), function () {
            window.showDhToast(btnText + " " + domains.length + " domains...");

            return fetch("/api/settings/txt/push-batch", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (!res) {
                    resultsEl.innerHTML = '<p style="color:#e53e3e; font-size:12px;">No response from server.</p>';
                    return;
                }

                if (res.error) {
                    resultsEl.innerHTML = '<p style="color:#e53e3e; font-size:12px;">' + escapeHtml(res.error) + '</p>';
                    return;
                }

                var results = res.results || [];
                var summary = res.summary || {};

                var html = '<div style="margin-bottom:12px; font-size:12px; color:var(--dh-text-secondary);">';
                html += '<strong>' + escapeHtml(dryRun ? "Dry Run Preview" : "Push Results") + ':</strong> ';
                html += 'Total: ' + (summary.total || results.length) + ' | ';
                html += 'Routes: CF=' + (summary.cloudflare_count || 0) + ' | ';
                html += 'Registrar=' + (summary.registrar_count || 0) + ' | ';
                html += 'Manual=' + (summary.manual_count || 0);
                html += '</div>';

                if (results.length) {
                    html += '<table class="dh-table" style="font-size:12px;">';
                    html += '<thead><tr><th>Domain</th><th>Route</th><th>Status</th><th>Details</th></tr></thead>';
                    html += '<tbody>';
                    results.forEach(function (r) {
                        var statusClass = "dh-badge-listed";
                        var statusLabel = "OK";
                        if (r.status === "error" || r.status === "skipped") {
                            statusClass = "dh-badge-cf";
                            statusLabel = r.status === "skipped" ? "Skipped" : "Error";
                        } else if (r.route === "manual") {
                            statusClass = "dh-badge-amber";
                            statusLabel = "Manual";
                        }
                        html += "<tr>";
                        html += '<td><code>' + escapeHtml(r.domain || r.hostname || "?") + '</code></td>';
                        html += '<td><span class="dh-badge ' + (r.route === "cloudflare" ? "dh-badge-cf" : r.route === "registrar" ? "dh-badge-amber" : "dh-badge-pending") + '" style="font-size:10px; padding:2px 6px;">' + escapeHtml(r.route || "unknown") + '</span></td>';
                        html += '<td><span class="dh-badge ' + statusClass + '" style="font-size:10px; padding:2px 6px;">' + statusLabel + '</span></td>';
                        html += '<td style="color:var(--dh-text-secondary);">' + escapeHtml(r.details || r.message || "") + '</td>';
                        html += "</tr>";
                    });
                    html += "</tbody></table>";
                } else {
                    html += '<p style="font-size:12px; color:var(--dh-text-muted);">No results.</p>';
                }

                resultsEl.innerHTML = html;
            })
            .catch(function (err) {
                resultsEl.innerHTML = '<p style="color:#e53e3e; font-size:12px;">Network error: ' + escapeHtml(String(err)) + '</p>';
                window.showDhToast("Bulk push network error", true);
            });
        }, { label: dryRun ? "TXT Batch Preview" : "TXT Batch Push" });
    };

    /**
     * Phase 7: synchronize the color picker and the hex field (once)
     */
    function bindWlAccentInputs() {
        var picker = document.getElementById("wl-accent-color");
        var hex = document.getElementById("wl-accent-color-hex");
        if (!picker || !hex || window._wlAccentBound) return;
        window._wlAccentBound = true;
        picker.addEventListener("input", function () { hex.value = picker.value; });
        hex.addEventListener("input", function () {
            if (/^#[0-9a-fA-F]{6}$/.test(hex.value)) picker.value = hex.value;
        });
    }

    var WL_UPLOADED_ASSETS = { logo: "", favicon: "" };
    var WL_ALLOWED_MIMES = {
        "image/png": "PNG",
        "image/jpeg": "JPEG",
        "image/webp": "WEBP",
        "image/x-icon": "ICO",
        "image/vnd.microsoft.icon": "ICO"
    };

    function _wlAssetConfig(kind) {
        if (kind === "favicon") {
            return {
                kind: "favicon",
                maxBytes: 128 * 1024,
                maxLabel: "128 KB",
                urlId: "wl-favicon-url",
                fileId: "wl-favicon-file",
                previewId: "wl-favicon-preview",
                removeId: "wl-favicon-remove",
                summaryId: "wl-favicon-summary",
                defaultHint: "PNG, JPEG, WEBP, or ICO up to 128 KB, or paste an https:// URL."
            };
        }
        return {
            kind: "logo",
            maxBytes: 256 * 1024,
            maxLabel: "256 KB",
            urlId: "wl-logo-url",
            fileId: "wl-logo-file",
            previewId: "wl-logo-preview",
            removeId: "wl-logo-remove",
            summaryId: "wl-logo-summary",
            defaultHint: "PNG, JPEG, WEBP, or ICO up to 256 KB, or paste an https:// URL."
        };
    }

    function _wlFormatDataSummary(dataUri, fileName) {
        var m = /^data:(image\/[a-z0-9.+-]+);base64,([A-Za-z0-9+/=]+)$/i.exec(dataUri || "");
        if (!m) return "Uploaded image ready to save";
        var mime = m[1].toLowerCase();
        var b64 = m[2];
        var pad = b64.endsWith("==") ? 2 : (b64.endsWith("=") ? 1 : 0);
        var bytes = Math.max(0, Math.floor((b64.length * 3) / 4) - pad);
        var kb = (Math.max(102, bytes) / 1024).toFixed(1);
        var fmt = WL_ALLOWED_MIMES[mime] || mime.replace("image/", "").toUpperCase();
        return (fileName ? ("Uploaded: " + fileName) : "Uploaded image") + " (" + fmt + ", " + kb + " KB)";
    }

    function _wlApplyAssetState(kind, rawValue, fileName) {
        var cfg = _wlAssetConfig(kind);
        var urlEl = document.getElementById(cfg.urlId);
        var previewEl = document.getElementById(cfg.previewId);
        var removeBtn = document.getElementById(cfg.removeId);
        var summaryEl = document.getElementById(cfg.summaryId);
        var val = (rawValue || "").trim();

        if (/^data:image\//i.test(val)) {
            WL_UPLOADED_ASSETS[cfg.kind] = val;
            if (urlEl) urlEl.value = "";
            if (previewEl) {
                previewEl.src = val;
                previewEl.style.display = "block";
            }
            if (removeBtn) removeBtn.style.display = "inline-flex";
            if (summaryEl) {
                summaryEl.textContent = _wlFormatDataSummary(val, fileName);
                summaryEl.style.color = "var(--dh-emerald-600)";
            }
            return;
        }

        WL_UPLOADED_ASSETS[cfg.kind] = "";
        if (urlEl && urlEl.value.trim() !== val) urlEl.value = val;
        if (/^https?:\/\/[^\s]+$/i.test(val)) {
            if (previewEl) {
                previewEl.src = val;
                previewEl.style.display = "block";
            }
            if (removeBtn) removeBtn.style.display = "inline-flex";
            if (summaryEl) {
                summaryEl.textContent = "External URL active";
                summaryEl.style.color = "var(--dh-text-secondary)";
            }
        } else {
            if (previewEl) {
                previewEl.removeAttribute("src");
                previewEl.style.display = "none";
            }
            if (removeBtn) removeBtn.style.display = "none";
            if (summaryEl) {
                summaryEl.textContent = cfg.defaultHint;
                summaryEl.style.color = "var(--dh-text-muted)";
            }
        }
    }

    window.clearWhiteLabelAsset = function (kind) {
        var cfg = _wlAssetConfig(kind);
        var fileEl = document.getElementById(cfg.fileId);
        var urlEl = document.getElementById(cfg.urlId);
        if (fileEl) fileEl.value = "";
        if (urlEl) urlEl.value = "";
        _wlApplyAssetState(cfg.kind, "");
    };

    function bindWlAssetInputs() {
        if (window._wlAssetsBound) return;
        window._wlAssetsBound = true;
        ["logo", "favicon"].forEach(function (kind) {
            var cfg = _wlAssetConfig(kind);
            var fileEl = document.getElementById(cfg.fileId);
            var urlEl = document.getElementById(cfg.urlId);
            if (fileEl) {
                fileEl.addEventListener("change", function () {
                    var file = fileEl.files && fileEl.files[0];
                    if (!file) return;
                    var statusEl = document.getElementById("wl-save-status");
                    var ftype = String(file.type || "").toLowerCase().trim();
                    var fname = String(file.name || "");
                    if (!ftype && /\.ico$/i.test(fname)) ftype = "image/x-icon";

                    if (ftype === "image/svg+xml" || /\.svg$/i.test(fname)) {
                        fileEl.value = "";
                        var svgMsg = "SVG files are blocked for security reasons. Use PNG, JPEG, WEBP, or ICO.";
                        if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(svgMsg) + '</span>';
                        window.showDhToast(svgMsg, true);
                        return;
                    }
                    if (!WL_ALLOWED_MIMES[ftype]) {
                        fileEl.value = "";
                        var mimeMsg = "Unsupported image format. Allowed: PNG, JPEG, WEBP, or ICO.";
                        if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(mimeMsg) + '</span>';
                        window.showDhToast(mimeMsg, true);
                        return;
                    }
                    if (file.size > cfg.maxBytes) {
                        fileEl.value = "";
                        var sizeMsg = "Image exceeds " + cfg.maxLabel + " limit for " + cfg.kind + ".";
                        if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(sizeMsg) + '</span>';
                        window.showDhToast(sizeMsg, true);
                        return;
                    }

                    var reader = new FileReader();
                    reader.onload = function () {
                        var dataUrl = String(reader.result || "");
                        if (ftype === "image/x-icon") {
                            dataUrl = dataUrl.replace(/^data:(?:application\/octet-stream)?;base64,/i, "data:image/x-icon;base64,");
                        }
                        if (!/^data:image\/(?:png|jpeg|webp|x-icon|vnd\.microsoft\.icon);base64,[A-Za-z0-9+/=]+$/i.test(dataUrl)) {
                            fileEl.value = "";
                            var badMsg = "Invalid image file encoding.";
                            if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(badMsg) + '</span>';
                            window.showDhToast(badMsg, true);
                            return;
                        }
                        if (statusEl) statusEl.innerHTML = "";
                        _wlApplyAssetState(cfg.kind, dataUrl, fname);
                    };
                    reader.onerror = function () {
                        fileEl.value = "";
                        var readMsg = "Failed to read the selected image file.";
                        if (statusEl) statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(readMsg) + '</span>';
                        window.showDhToast(readMsg, true);
                    };
                    reader.readAsDataURL(file);
                });
            }
            if (urlEl) {
                urlEl.addEventListener("input", function () {
                    if (fileEl) fileEl.value = "";
                    _wlApplyAssetState(cfg.kind, urlEl.value);
                });
            }
        });
    }

    /**
     * Phase 7: load the white-label charter + the sovereign lander domains
     */
    window.loadWhiteLabelSettings = function () {
        var listEl = document.getElementById("wl-sovereign-list");
        fetch("/api/white_label", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
            .then(function (d) {
                var s = d.settings || {};
                var setVal = function (id, v) {
                    var el = document.getElementById(id);
                    if (el) el.value = v == null ? "" : v;
                };
                setVal("wl-brand-name", s.brand_name);
                setVal("wl-tagline", s.tagline);
                _wlApplyAssetState("logo", s.logo_url || "");
                _wlApplyAssetState("favicon", s.favicon_url || "");
                setVal("wl-storefront-domain", s.storefront_domain);
                setVal("wl-vps-ip", s.vps_ip);
                var vpsEl = document.getElementById("wl-vps-ip");
                var vpsHintEl = document.getElementById("wl-vps-ip-hint");
                var vpsSrc = s.vps_ip_source || "unset";
                if (vpsEl) {
                    vpsEl.dataset.source = vpsSrc;
                    vpsEl.dataset.loadedVal = s.vps_ip || "";
                }
                if (vpsHintEl) {
                    if (vpsSrc === "settings") {
                        vpsHintEl.textContent = "Active source: Settings (saved in DB). Auto-pushes A @ and A www (TTL 600) for Sovereign Lander.";
                    } else if (vpsSrc === "env") {
                        vpsHintEl.textContent = "Active source: REDIRECT_ENGINE_PUBLIC_IP env var. Edit to override in Settings.";
                    } else {
                        vpsHintEl.textContent = "Not configured: Sovereign Lander activation will require manual DNS setup (or set REDIRECT_ENGINE_PUBLIC_IP).";
                    }
                }
                setVal("wl-tracker-id", s.tracker_id);
                setVal("wl-footer", s.footer);
                setVal("wl-x-url", s.x_url);
                setVal("wl-linkedin-url", s.linkedin_url);
                var colHex = s.accent_color || "#10b981";
                setVal("wl-accent-color", colHex);
                setVal("wl-accent-color-hex", colHex);
                var prov = document.getElementById("wl-tracker-provider");
                if (prov) prov.value = s.tracker_provider || "";
                var sp = document.getElementById("wl-show-price");
                if (sp) sp.checked = (s.show_price === "1");
                bindWlAccentInputs();
                bindWlAssetInputs();

                var rows = d.sovereign_domains || [];
                if (!rows.length) {
                    listEl.innerHTML = '<div style="padding:10px 12px; background:var(--dh-bg-subtle); border:1px dashed var(--dh-border); border-radius:8px; font-size:12px; color:var(--dh-text-muted);">No domain is in sovereign lander mode yet. Enable it from the Actions modal (tab 3 &ldquo;Sales Lander HTTPS&rdquo; &rarr; Sovereign Lander).</div>';
                    return;
                }
                var chips = rows.map(function (row) {
                    var dn = escapeHtml(row.domain_name);
                    var px = row.price > 0 ? "$" + Number(row.price).toLocaleString("en-US") : "on request";
                    return '<a href="/lander/' + encodeURIComponent(row.domain_name) + '" target="_blank" rel="noopener" title="Preview this domain\'s sovereign lander" style="display:inline-flex; align-items:center; gap:6px; margin:0 8px 8px 0; padding:6px 12px; border:1px solid var(--dh-border); border-radius:20px; font-size:12px; font-weight:600; color:var(--dh-text-secondary); text-decoration:none; background:var(--dh-bg-subtle);">'
                        + dn + ' <span style="color:var(--dh-emerald-600);">' + px + '</span> <span style="opacity:.55;" aria-hidden="true">&nearr;</span></a>';
                }).join("");
                listEl.innerHTML = chips;
            })
            .catch(function (err) {
                listEl.innerHTML = '<p style="color:#e53e3e; font-size:12px;">Failed to load white-label branding: ' + escapeHtml(String(err)) + '</p>';
            });
    };

    /**
     * Phase 7: save the white-label charter (POST /api/white_label)
     */
    window.saveWhiteLabelSettings = function () {
        var statusEl = document.getElementById("wl-save-status");
        var logoUrlEl = document.getElementById("wl-logo-url");
        var faviconUrlEl = document.getElementById("wl-favicon-url");
        var payload = {
            brand_name: document.getElementById("wl-brand-name").value,
            tagline: document.getElementById("wl-tagline").value,
            logo_url: WL_UPLOADED_ASSETS.logo || (logoUrlEl ? logoUrlEl.value.trim() : ""),
            favicon_url: WL_UPLOADED_ASSETS.favicon || (faviconUrlEl ? faviconUrlEl.value.trim() : ""),
            accent_color: document.getElementById("wl-accent-color-hex").value,
            show_price: document.getElementById("wl-show-price").checked ? "1" : "0",
            storefront_domain: document.getElementById("wl-storefront-domain").value,
            tracker_provider: document.getElementById("wl-tracker-provider").value,
            tracker_id: document.getElementById("wl-tracker-id").value,
            footer: document.getElementById("wl-footer").value,
            x_url: (document.getElementById("wl-x-url") || { value: "" }).value.trim(),
            linkedin_url: (document.getElementById("wl-linkedin-url") || { value: "" }).value.trim()
        };
        var vpsInput = document.getElementById("wl-vps-ip");
        if (vpsInput) {
            var vpsVal = vpsInput.value.trim();
            var isUnchangedEnv = (vpsInput.dataset.source === "env" && vpsVal === (vpsInput.dataset.loadedVal || ""));
            if (!isUnchangedEnv) {
                payload.vps_ip = vpsVal;
            }
        }
        _runAct("saveWhiteLabel", function () {
            return fetch("/api/white_label", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                if (res.ok) {
                    statusEl.innerHTML = '<span style="color:var(--dh-emerald-600); font-weight:600;">Branding saved &mdash; the VPS engine picks it up on its next cache refresh.</span>';
                    window.showDhToast("White-label branding saved");
                    window.loadWhiteLabelSettings();
                } else {
                    statusEl.innerHTML = '<span style="color:#e53e3e;">' + escapeHtml(res.d.error || "Save failed") + '</span>';
                    window.showDhToast(res.d.error || "White-label save failed", true);
                }
            })
            .catch(function (err) {
                statusEl.innerHTML = '<span style="color:#e53e3e;">Network error: ' + escapeHtml(String(err)) + '</span>';
                window.showDhToast("White-label save network error", true);
            });
        }, { label: "Save White-Label Branding" });
    };

    /**
     * Phase 7: white-label storefront preview (authenticated route)
     */
    window.openLanderStorefrontPreview = function () {
        window.open("/lander", "_blank");
    };

    /* =================================================================
     * DB restore (2026-11-27) - Settings Tab 6, card 3.
     * Two-stage replacement of portfolio.db:
     *   Stage 1  POST /api/settings/restore-db        (upload + validate)
     *   Stage 2  POST /api/settings/restore-db/confirm (typed phrase)
     * Plus restore history + server-side backup management.
     * The production DB is only touched by the backend, after its quiesce
     * protocol; this UI never talks to the DB directly.
     * ================================================================= */
    var RESTORE_STATE = { token: null, preview: null, compat: null, busy: false,
                          disabled: false };

    function _restoreCsrf() {
        var meta = document.querySelector('meta[name="csrf-token"]');
        return meta ? (meta.getAttribute("content") || "") : "";
    }

    function _restoreShow(id, visible) {
        var el = document.getElementById(id);
        if (el) el.style.display = visible ? "block" : "none";
    }

    function _restoreHideResult() {
        _restoreShow("restore-result", false);
        _restoreShow("restore-busy", false);
    }

    function renderRestoreTarget(t) {
        if (!t) return;
        var badge = document.getElementById("restore-target-badge");
        var info = document.getElementById("restore-target-info");
        var local = !t.external_data_dir;
        var label = local
            ? "Restore target: Local machine"
            : "Restore target: VPS / external data dir";
        if (badge) {
            badge.textContent = label;
            badge.title = "hostname: " + t.hostname + " \u00b7 " + t.system +
                " \u00b7 DB: " + t.db_path;
        }
        if (info) {
            info.innerHTML = "Restore target: <strong>" + escapeHtml(t.hostname) +
                "</strong> (" + escapeHtml(t.system) + ") \u2014 database: <code>" +
                escapeHtml(t.db_path) + "</code>" +
                (local
                    ? " \u2014 <strong>Local deployment</strong> (DB inside the app folder)."
                    : " \u2014 <strong>External data directory</strong>: <code>" +
                      escapeHtml(t.data_dir) + "</code> (VPS / CapRover volume).");
        }
        // HARDENING (task 7): server-side availability of the restore
        // EXECUTION (display of the server gate; the server refuses with
        // 503 regardless - this is UX, not an extra control).
        var enabled = t.restore_enabled !== false;
        RESTORE_STATE.disabled = !enabled;
        var banner = document.getElementById("restore-disabled-banner");
        var reason = document.getElementById("restore-disabled-reason");
        if (banner) banner.style.display = enabled ? "none" : "block";
        if (reason) {
            reason.textContent = t.restore_enabled_reason
                ? t.restore_enabled_reason + "." : "";
        }
        var dz = document.getElementById("restore-dropzone");
        if (dz) {
            dz.style.opacity = enabled ? "1" : "0.55";
            dz.style.cursor = enabled ? "pointer" : "not-allowed";
            if (!enabled) {
                dz.style.borderColor = "#ef4444";
            }
        }
        var fi = document.getElementById("restore-file-input");
        if (fi) fi.disabled = !enabled;  // a disabled input: .click() is a no-op
    }

    function _restoreFormatBytes(n) {
        if (!n && n !== 0) return "-";
        var v = Number(n) || 0;
        if (v < 1024) return v + " B";
        if (v < 1024 * 1024) return (v / 1024).toFixed(1) + " KB";
        return (v / (1024 * 1024)).toFixed(2) + " MB";
    }

    function _restoreSetBusy(text) {
        RESTORE_STATE.busy = true;
        var el = document.getElementById("restore-busy");
        if (el) {
            el.innerHTML = text;
            el.style.display = "block";
        }
        var btn = document.getElementById("restore-confirm-btn");
        if (btn) btn.disabled = true;
    }

    function _restoreClearBusy() {
        RESTORE_STATE.busy = false;
        _restoreShow("restore-busy", false);
        var btn = document.getElementById("restore-confirm-btn");
        if (btn) btn.disabled = false;
    }

    /** Render the success or error block below the confirm zone. */
    function _restoreRenderResult(ok, d) {
        _restoreShow("restore-result", true);
        var el = document.getElementById("restore-result");
        if (!el) return;
        if (ok) {
            var e = d.entry || {};
            var b = d.backup || {};
            el.style.cssText = "padding:14px; border-radius:10px; border:1px solid #10b981; background:#ecfdf5;";
            el.innerHTML =
                '<div style="font-size:14px; font-weight:700; color:#065f46; margin-bottom:6px;">' +
                "\u2705 Database restored successfully</div>" +
                '<div style="font-size:12.5px; color:#065f46; display:flex; flex-direction:column; gap:3px;">' +
                '<div>Operation: <code>' + escapeHtml(d.op_id || "-") + "</code> &middot; result: " +
                escapeHtml(e.result || "success") + "</div>" +
                '<div>Domains after restore: <strong>' +
                escapeHtml(String((d.preview && d.preview.domains_total) != null ? d.preview.domains_total : "-")) +
                "</strong> &middot; tables: <strong>" +
                escapeHtml(String((d.preview && d.preview.table_count) != null ? d.preview.table_count : "-")) +
                "</strong>" +
                ((e.reencrypted) ? " &middot; vault re-encrypted with this server's key" : "") + "</div>" +
                (b.name ? '<div>Pre-restore backup kept: <code>' + escapeHtml(b.name) + "</code>" +
                (b.sha256 ? " (sha256 " + escapeHtml(String(b.sha256).slice(0, 12)) + "&hellip;)" : "") +
                " &mdash; available in the server backups below, never deleted automatically.</div>" : "") +
                "</div>";
        } else {
            el.style.cssText = "padding:14px; border-radius:10px; border:1px solid #ef4444; background:#fef2f2;";
            var jobs = (d && d.jobs) ? "<br><br>In-progress operations blocking the restore:<ul style='margin:6px 0 0 18px;'>" +
                d.jobs.map(function (j) { return "<li>" + escapeHtml(j.id) + " (" + escapeHtml(j.job_type || "generic") + ")</li>"; }).join("") + "</ul>" : "";
            el.innerHTML =
                '<div style="font-size:14px; font-weight:700; color:#991b1b; margin-bottom:6px;">' +
                (d && d.error === "active_jobs" ? "\u26d4 Restore blocked by in-progress operations" :
                 d && d.error === "restore_in_progress" ? "\u26d4 Another restore is already in progress" :
                 "\u274c Restore failed") + "</div>" +
                '<div style="font-size:12.5px; color:#991b1b;">' +
                escapeHtml((d && d.message) || "The database was not modified. Check the restore history for details.") + jobs + "</div>";
        }
    }

    /** Reset the panel to the idle state (drop zone visible again). */
    window.restoreDbReset = function () {
        RESTORE_STATE.token = null;
        RESTORE_STATE.preview = null;
        RESTORE_STATE.compat = null;
        _restoreHideResult();
        _restoreShow("restore-preview", false);
        _restoreShow("restore-confirm", false);
        _restoreShow("restore-dropzone", true);
        var input = document.getElementById("restore-file-input");
        if (input) input.value = "";
    };

    /** Stage 1: upload the file (XHR for real progress), validate, preview. */
    function _restoreUpload(file) {
        if (!file || RESTORE_STATE.busy) return;
        var fd = new FormData();
        fd.append("file", file);
        _restoreShow("restore-dropzone", false);
        _restoreShow("restore-upload-progress", true);
        document.getElementById("restore-upload-label").textContent =
            "Uploading " + file.name + " (" + _restoreFormatBytes(file.size) + ")&hellip;";
        var xhr = new XMLHttpRequest();
        xhr.open("POST", "/api/settings/restore-db");
        xhr.setRequestHeader("X-CSRF-Token", _restoreCsrf());
        xhr.upload.onprogress = function (ev) {
            if (ev.lengthComputable) {
                var pct = Math.round((ev.loaded / ev.total) * 100);
                document.getElementById("restore-upload-pct").textContent = pct + "%";
                document.getElementById("restore-upload-bar").style.width = pct + "%";
            }
        };
        xhr.onload = function () {
            _restoreShow("restore-upload-progress", false);
            var d = null;
            try { d = JSON.parse(xhr.responseText); } catch (e) { /* handled below */ }
            if (xhr.status >= 200 && xhr.status < 300 && d && d.success) {
                RESTORE_STATE.token = d.restore_token;
                RESTORE_STATE.preview = d.preview;
                RESTORE_STATE.compat = d.secret_compat;
                _restoreRenderPreview(d.preview, d.secret_compat, d.max_mb);
                window.showDhToast("Database validated - review the preview and confirm.");
            } else {
                _restoreShow("restore-dropzone", true);
                var msg = (d && d.message) || ("Upload failed: " + window._dhPlainHttp(xhr.status));
                _restoreRenderResult(false, { error: (d && d.error) || "upload_failed", message: msg });
                window.showDhToast(msg, true);
            }
        };
        xhr.onerror = function () {
            _restoreShow("restore-upload-progress", false);
            _restoreShow("restore-dropzone", true);
            _restoreRenderResult(false, { error: "network", message: "Network error during the upload - the file was not stored." });
            window.showDhToast("Network error during the upload", true);
        };
        xhr.send(fd);
    }

    function _restoreRenderPreview(p, compat, maxMb) {
        var rows = [
            ["File", escapeHtml(p.filename || "-")],
            ["Size", _restoreFormatBytes(p.size) + " (limit " + (maxMb || "?") + " MB)"],
            ["SHA-256", p.sha256 ? "<code>" + escapeHtml(String(p.sha256).slice(0, 16)) + "&hellip;</code>" : "-"],
            ["SQLite tables", String(p.table_count != null ? p.table_count : "-")],
            ["Domains (total / active)", (p.domains_total != null ? p.domains_total : 0) +
                " / " + (p.domains_active != null ? p.domains_active : 0)],
            ["Marketplace listings", String(p.marketplace_listings != null ? p.marketplace_listings : 0)],
            ["Watchlist / offers", (p.watchlist != null ? p.watchlist : 0) + " / " + (p.offers != null ? p.offers : 0)]
        ];
        var tbody = document.getElementById("restore-preview-tbody");
        if (tbody) {
            tbody.innerHTML = rows.map(function (r) {
                return "<tr><td style='width:38%; font-weight:600;'>" + r[0] +
                    "</td><td>" + r[1] + "</td></tr>";
            }).join("");
        }
        var compatEl = document.getElementById("restore-secret-compat");
        var reNote = document.getElementById("restore-reencrypt-note");
        var reLbl = document.getElementById("restore-reencrypt-label");
        if (compatEl) {
            if (compat && compat.compatible) {
                compatEl.innerHTML = '<span style="color:var(--dh-emerald-600); font-weight:600;">\u2713 Encrypted credentials are compatible with this server&rsquo;s key.</span>';
                if (reNote) reNote.style.display = "none";
                if (reLbl) reLbl.style.display = "none";
            } else if (compat) {
                compatEl.innerHTML = '<span style="color:#b45309; font-weight:600;">\u26a0 Encrypted credentials use a different key' +
                    (compat.incompatible_fields && compat.incompatible_fields.length ?
                        " (" + escapeHtml(compat.incompatible_fields.slice(0, 3).join(", ")) +
                        (compat.incompatible_fields.length > 3 ? "&hellip;" : "") + ")" : "") +
                    (compat.reencrypt_possible ?
                        " &mdash; re-encryption with this server&rsquo;s key is possible." :
                        " &mdash; the restore will be blocked (the vault could not be made readable).") +
                    "</span>";
                if (compat.reencrypt_possible) {
                    if (reNote) reNote.style.display = "block";
                    if (reLbl) reLbl.style.display = "block";
                } else {
                    if (reNote) reNote.style.display = "none";
                    if (reLbl) reLbl.style.display = "none";
                }
            }
        }
        var phrase = document.getElementById("restore-phrase-input");
        if (phrase) phrase.value = "";
        var chk = document.getElementById("restore-reencrypt-chk");
        if (chk) chk.checked = false;
        _restoreShow("restore-preview", true);
        _restoreShow("restore-confirm", true);
    }

    /** Stage 2: typed confirmation + (optional) re-encryption, then restore. */
    window.restoreDbConfirm = function () {
        if (!RESTORE_STATE.token || RESTORE_STATE.busy) return;
        var phrase = (document.getElementById("restore-phrase-input").value || "").trim();
        if (phrase !== "RESTORE DATABASE") {
            window.showDhToast('Type the exact phrase "RESTORE DATABASE" to confirm.', true);
            return;
        }
        var reencrypt = !!(document.getElementById("restore-reencrypt-chk") || {}).checked;
        _restoreClearBusy();
        _runAct("restoreDbConfirm", function () {
            _restoreSetBusy("Running the controlled restore: maintenance mode &rarr; scheduler pause &rarr; write barrier &rarr; validated pre-restore backup &rarr; atomic swap &rarr; post-swap validation. This can take a few seconds&hellip;");
            return fetch("/api/settings/restore-db/confirm", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
                token: RESTORE_STATE.token,
                confirm_phrase: phrase,
                reencrypt_secrets: reencrypt
            })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                _restoreClearBusy();
                var d = res.d || {};
                if (res.ok && d.restored) {
                    // Post-restore refresh: the table inspector + its dynamic
                    // title now reflect the restored database.
                    if (typeof window.refreshAllSettingsData === "function") {
                        window.refreshAllSettingsData();
                    }
                    window.loadRestorePanel();
                    _restoreShow("restore-confirm", false);
                    _restoreShow("restore-preview", false);
                    _restoreRenderResult(true, d);
                    window.showDhToast("Database restored - the pre-restore backup is kept.");
                    RESTORE_STATE.token = null;
                } else if (d.error === "active_jobs" || d.error === "restore_in_progress") {
                    // Transient: the token is still valid - the operator can
                    // re-confirm. Keep the confirm zone open.
                    _restoreRenderResult(false, d);
                    window.showDhToast((d.message) || "Restore temporarily blocked", true);
                } else {
                    _restoreShow("restore-confirm", false);
                    _restoreRenderResult(false, d);
                    window.showDhToast((d.message) || "Restore failed", true);
                    RESTORE_STATE.token = null;
                }
            })
            .catch(function (err) {
                _restoreClearBusy();
                _restoreRenderResult(false, { error: "network", message: "Network error: " + err });
                window.showDhToast("Network error during the restore", true);
            });
        }, { label: "Restore Database" });
    };

    /** Restore history (merged DB rows + external JSONL evidence). */
    function _restoreLoadHistory() {
        var el = document.getElementById("restore-history-list");
        if (!el) return;
        fetch("/api/settings/restore-history", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (d) {
                if (!d) { el.textContent = "History unavailable."; return; }
                if (!d.history || !d.history.length) {
                    el.innerHTML = "No restore operation recorded yet.";
                    return;
                }
                var rows = d.history.slice().reverse().map(function (h) {
                    var badge = h.result === "success"
                        ? '<span style="color:var(--dh-emerald-600); font-weight:700;">success</span>'
                        : h.result === "rolled_back"
                            ? '<span style="color:#b45309; font-weight:700;">rolled back</span>'
                            : '<span style="color:#dc2626; font-weight:700;">' + escapeHtml(h.result || "failed") + "</span>";
                    return '<div style="padding:8px 0; border-bottom:1px solid var(--dh-border);">' +
                        "<strong>" + escapeHtml(h.created_at || "-") + "</strong> &middot; " + badge +
                        " &middot; op <code>" + escapeHtml(h.op_id || "-") + "</code>" +
                        (h.operator ? " &middot; by " + escapeHtml(h.operator) : "") +
                        (h.source_filename ? " &middot; from <code>" + escapeHtml(h.source_filename) + "</code>" : "") +
                        (h.before_domain_count != null ? " &middot; domains " +
                        h.before_domain_count + " &rarr; " + (h.after_domain_count != null ? h.after_domain_count : "?") : "") +
                        (h.reencrypted ? " &middot; vault re-encrypted" : "") +
                        (h.error_detail ? '<br><span style="color:#dc2626; font-size:11.5px;">' + escapeHtml(h.error_detail) + "</span>" : "") +
                        "</div>";
                }).join("");
                el.innerHTML = rows;
            })
            .catch(function () { el.textContent = "History unavailable."; });
    }

    /** Server-side backups (pre-restore + manual snapshots). */
    function _restoreLoadBackups() {
        var el = document.getElementById("restore-backups-list");
        if (!el) return;
        fetch("/api/settings/db-backups", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (d) {
                if (!d) { el.textContent = "Backups unavailable."; return; }
                if (!d.backups || !d.backups.length) {
                    el.innerHTML = "No server-side snapshot yet - use <em>Create Snapshot</em>.";
                    return;
                }
                el.innerHTML = d.backups.map(function (b) {
                    return '<div style="display:flex; align-items:center; gap:10px; padding:6px 0; border-bottom:1px solid var(--dh-border);">' +
                        '<code style="flex:1;">' + escapeHtml(b.name) + "</code>" +
                        "<span>" + _restoreFormatBytes(b.size) + "</span>" +
                        '<a href="/api/settings/db-backups/' + encodeURIComponent(b.name) + '" ' +
                        'style="font-size:12px;" title="Download this snapshot">' +
                        '<svg width="13" height="13"><use href="#icon-download"></use></svg></a>' +
                        '<button type="button" class="dh-btn dh-btn-outline dh-btn-sm" ' +
                        'style="padding:2px 8px;" onclick="window.restoreDbDeleteBackup(\'' +
                        escapeHtml(b.name) + '\')" title="Delete this snapshot (manual action only)">' +
                        "\u00d7</button></div>";
                }).join("");
            })
            .catch(function () { el.textContent = "Backups unavailable."; });
    }

    window.restoreDbCreateBackup = function (btn) {
        _runAct("restoreCreateBackup", function () {
            _restoreSetBusy("Creating a validated snapshot of the current database (Online Backup API)&hellip;");
            return fetch("/api/settings/db-backups", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: "{}"
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (res) {
                    _restoreClearBusy();
                    if (res.ok && res.d && res.d.backup) {
                        window.showDhToast("Snapshot created: " + res.d.backup.name);
                        _restoreLoadBackups();
                    } else {
                        window.showDhToast((res.d && res.d.message) || "Snapshot failed", true);
                    }
                })
                .catch(function () {
                    _restoreClearBusy();
                    window.showDhToast("Snapshot network error", true);
                });
        }, { btn: btn, label: "Create DB Backup" });
    };

    window.restoreDbDeleteBackup = function (name) {
        if (!name) return;
        if (!window.confirm("Delete server-side backup " + name + "? This cannot be undone.")) return;
        _runAct("restoreDeleteBackup:" + name, function () {
            return fetch("/api/settings/db-backups/" + encodeURIComponent(name), { method: "DELETE" })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (res) {
                    if (res.ok) {
                        window.showDhToast("Backup deleted.");
                        _restoreLoadBackups();
                    } else {
                        window.showDhToast((res.d && res.d.message) || "Delete failed", true);
                    }
                })
                .catch(function () { window.showDhToast("Delete network error", true); });
        }, { label: "Delete DB Backup" });
    };

    /** Load the restore panel: history + backups + drag & drop wiring. */
    /* CON-F12 (BATCH-2): poll the restore status (read-only, always reachable)
       and surface an incomplete journal / maintenance gate with reconcile
       actions (Verify & Finish / Rollback to Backup). */
    window._restoreLoadStatus = function () {
        fetch("/api/settings/restore-status", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                var banner = document.getElementById("restore-incomplete-banner");
                if (!banner || !d || !d.success) return;
                var j = d.journal || {};
                var m = d.maintenance || {};
                var stuck = !!j.incomplete || m.reason === "restore_incomplete";
                banner.style.display = stuck ? "" : "none";
                if (stuck) {
                    var det = document.getElementById("restore-incomplete-detail");
                    if (det) det.textContent =
                        "journal state: " + (j.state || "?") +
                        (j.updated_at ? " (updated " + j.updated_at + ")" : "") +
                        (m.active ? " - maintenance mode ACTIVE" : "") + ".";
                }
            })
            .catch(function () {});
    };

    window.restoreDbReconcile = function (action) {
        if (action !== "verify_and_finish" && action !== "rollback_to_backup") return;
        if (!window.confirm('Reconcile the restore journal: ' + action + '?')) return;
        var out = document.getElementById("restore-result");
        if (out) {
            out.style.display = "";
            out.innerHTML = '<div style="font-size:12.5px; color:var(--dh-text-secondary);">Reconciling (' +
                escapeHtml(action) + ')&hellip;</div>';
        }
        fetch("/api/settings/restore-reconcile", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-CSRF-Token": _restoreCsrf() },
            body: JSON.stringify({ action: action })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                var ok = !!(res.d && res.d.success);
                if (out) {
                    out.innerHTML = '<div style="font-size:12.5px; color:' + (ok ? "#059669" : "#b91c1c") + ';">' +
                        escapeHtml((res.d && (res.d.message || res.d.error)) ||
                            ("reconcile " + (ok ? "ok" : "failed"))) + "</div>";
                }
                window._restoreLoadStatus();
                window._restoreLoadHistory();
            })
            .catch(function () {
                if (out) {
                    out.innerHTML = '<div style="font-size:12.5px; color:#b91c1c;">' +
                        "Reconcile request failed (network error) - try again.</div>";
                }
            });
    };

    window.loadRestorePanel = function () {
        window._restoreLoadStatus();
        _restoreLoadHistory();
        _restoreLoadBackups();
        var dz = document.getElementById("restore-dropzone");
        if (!dz || dz.dataset.bound) return;
        dz.dataset.bound = "1";
        ["dragenter", "dragover"].forEach(function (ev) {
            dz.addEventListener(ev, function (e) {
                e.preventDefault(); e.stopPropagation();
                dz.style.borderColor = "var(--dh-blue-600)";
                dz.style.background = "var(--dh-bg-subtle)";
            });
        });
        ["dragleave", "drop"].forEach(function (ev) {
            dz.addEventListener(ev, function (e) {
                e.preventDefault(); e.stopPropagation();
                dz.style.borderColor = "";
                dz.style.background = "";
            });
        });
        dz.addEventListener("drop", function (e) {
            var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
            if (f) _restoreUpload(f);
        });
        var input = document.getElementById("restore-file-input");
        if (input) input.addEventListener("change", function () {
            if (input.files && input.files[0]) _restoreUpload(input.files[0]);
        });
    };

    /* Lazy init - refreshAllSettingsData() no longer runs at boot
       (double loading of /api/settings/config + /api/settings/overview, ipify/TypeSafe
       server calls + count of the 34 tables (35 objects) on / load).
       It runs:
       - immediately if the Settings view is already active on open,
       - on the first opening of the view (switchCrmView already calls it). */
    document.addEventListener("DOMContentLoaded", function () {
        var settingsView = document.getElementById("view-settings");
        if (settingsView && settingsView.classList.contains("active")) {
            window.refreshAllSettingsData();
        }
    });
})();