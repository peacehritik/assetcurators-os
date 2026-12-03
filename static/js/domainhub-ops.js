/* Operational: terminal logs, notifications, audit feed, CSV export, sync trigger,
   PurelyMail inbox, watchlist, alert channels, snapshots, weekly report.
   Load order: after domainhub-core.js (shared helpers via window.*). */
(function () {
    'use strict';

    function _runAct(key, fn, opts) {
        return (typeof window._dhRunAction === "function") ? window._dhRunAction(key, fn, opts) : fn();
    }

    window.loadTerminalLogs = function () {
        var lvlEl = document.getElementById("term-level-filter");
        var searchEl = document.getElementById("term-search-input");
        var box = document.getElementById("dh-live-terminal-box");
        if (!box) return;
        var params = "limit=300" +
            (lvlEl && lvlEl.value ? "&level=" + encodeURIComponent(lvlEl.value) : "") +
            (searchEl && searchEl.value.trim() ? "&search=" + encodeURIComponent(searchEl.value.trim()) : "");
        fetch("/api/system/terminal-logs?" + params, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (res) {
                if (!res || !res.success) return;
                var st = res.stats || {};
                var totalBadge = document.getElementById("term-stat-total");
                var warnBadge = document.getElementById("term-stat-warn");
                var errBadge = document.getElementById("term-stat-err");
                if (totalBadge) totalBadge.textContent = (st.total || 0) + " lines";
                if (warnBadge) warnBadge.textContent = (st.warnings || 0) + " warnings";
                if (errBadge) errBadge.textContent = (st.errors || 0) + " errors";
                var sbBadge = document.getElementById("sb-terminal-badge");
                if (sbBadge) {
                    if ((st.errors || 0) > 0) {
                        sbBadge.textContent = (st.errors || 0) + " Err";
                        sbBadge.className = "dh-nav-badge dh-nav-badge-rose";
                    } else {
                        sbBadge.textContent = "Logs";
                        sbBadge.className = "dh-nav-badge dh-nav-badge-slate";
                    }
                }
                var lines = res.lines || [];
                var colors = {
                    ERROR: "#fb7185",
                    WARN: "#fbbf24",
                    SUCCESS: "#34d399",
                    HTTP: "#38bdf8",
                    CRON: "#c084fc",
                    INFO: "#e2e8f0"
                };
                if (!lines.length) {
                    box.innerHTML = '<div style="color:#64748b;">No terminal log lines matching current filter.</div>';
                    return;
                }
                box.innerHTML = lines.map(function (ln) {
                    var lvl = String(ln.level || "INFO");
                    var color = colors[lvl] || "#e2e8f0";
                    var weight = lvl === "ERROR" ? " font-weight:700;" : "";
                    return '<div style="color:' + color + ';' + weight + ' padding:1px 0;">[' +
                        escapeHtml(ln.ts || "") + "] [" + escapeHtml(lvl) + "] [" +
                        escapeHtml(ln.source || "app") + "] " + escapeHtml(ln.text || "") + "</div>";
                }).join("");
                box.scrollTop = box.scrollHeight;
            })
            .catch(function () {});
    };

    window.toggleTerminalLiveTail = function () {
        var btn = document.getElementById("term-tail-btn");
        if (window.TERMINAL_TAIL_TIMER) {
            clearInterval(window.TERMINAL_TAIL_TIMER);
            window.TERMINAL_TAIL_TIMER = null;
            if (btn) btn.textContent = "Live Tail: OFF";
        } else {
            window.loadTerminalLogs();
            window.TERMINAL_TAIL_TIMER = setInterval(window.loadTerminalLogs, 2500);
            if (btn) btn.textContent = "Live Tail: ON (2s)";
        }
    };

    window.clearTerminalLogs = function () {
        _runAct("clearTerminalLogs", function () {
            return fetch("/api/system/terminal-logs/clear", { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) {
                    return r.json().catch(function () { return {}; }).then(function (d) {
                        return { ok: r.ok, code: r.status, data: d || {} };
                    });
                })
                .then(function (out) {
                    if (out.ok && out.data.success !== false) {
                        window.showDhToast("Terminal buffer cleared.");
                        if (typeof window.loadTerminalLogs === "function") window.loadTerminalLogs();
                    } else {
                        window.showDhToast((out.data && out.data.error) || ("Clear failed: " + window._dhPlainHttp(out.code)), true);
                    }
                })
                .catch(function (e) {
                    window.showDhToast("Clear request failed: " + (e && e.message ? e.message : e), true);
                });
        }, { label: "Clear Terminal Logs" });
    };

    window.renderNotificationsDropdownAndCenter = function (alerts) {
        var list = Array.isArray(alerts) ? alerts : [];
        var count = list.length;

        var hBadge = document.getElementById("dh-header-notif-badge");
        if (hBadge) {
            hBadge.textContent = count;
            hBadge.style.display = count > 0 ? "flex" : "none";
        }
        var sbBadge = document.getElementById("sb-notif-count");
        if (sbBadge) {
            sbBadge.textContent = count;
            sbBadge.style.display = count > 0 ? "inline-block" : "none";
        }

        var dropBox = document.getElementById("dh-header-notif-list");
        if (dropBox) {
            if (!list.length) {
                dropBox.innerHTML = '<div style="padding:14px 12px; font-size:12.5px; color:var(--dh-text-muted);">No new notifications. You are all caught up.</div>';
            } else {
                dropBox.innerHTML = list.slice(0, 6).map(function (a) {
                    var dotColor = a.severity === "rose" ? "#f43f5e" : (a.severity === "emerald" ? "#10b981" : (a.severity === "purple" ? "#8b5cf6" : "#f59e0b"));
                    return (
                        '<button type="button" class="dh-dropdown-item" onclick="switchCrmView(\'view-notifications\')">' +
                        '<span class="dh-badge-dot" style="background:' + dotColor + '; width:8px; height:8px; border-radius:50%; flex-shrink:0;"></span>' +
                        "<div>" +
                        '<div style="font-weight:600; color:#0f172a; font-size:12.5px;">' + escapeHtml(a.title) + "</div>" +
                        '<div style="font-size:11px; color:#64748b;">' + escapeHtml(a.subtitle) + "</div>" +
                        "</div>" +
                        "</button>"
                    );
                }).join("");
            }
        }

        window.renderNotificationsCenter();
    }

    window.loadNotificationsCenter = function () {
        fetch("/api/notifications", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                if (!data || !data.success) return;
                var alerts = Array.isArray(data.alerts) ? data.alerts : [];
                if (window.DH_STATE) window.DH_STATE.alerts = alerts;
                window.renderNotificationsDropdownAndCenter(alerts);
                if (alerts.length) {
                    fetch("/api/notifications/mark-seen", { method: "POST", headers: { Accept: "application/json" } })
                        .then(function (r) { return r.ok ? r.json() : null; })
                        .then(function (res) {
                            if (!res || !res.success) return;
                            // The center keeps the list the investor is viewing;
                            // the bell / sidebar badges reset to 0 (next visit = 0).
                            var hBadge = document.getElementById("dh-header-notif-badge");
                            if (hBadge) { hBadge.textContent = "0"; hBadge.style.display = "none"; }
                            var sbBadge = document.getElementById("sb-notif-count");
                            if (sbBadge) { sbBadge.textContent = "0"; sbBadge.style.display = "none"; }
                        })
                        .catch(function () {});
                }
            })
            .catch(function () {});
    };

    window.renderNotificationsCenter = function () {
        var centerBox = document.getElementById("dh-notifications-center-body");
        if (!centerBox) return;
        var list = (window.DH_STATE && window.DH_STATE.alerts) || [];
        if (!list.length) {
            centerBox.innerHTML =
                '<div style="display:flex; flex-direction:column; align-items:center; justify-content:center; padding:52px 16px; text-align:center;">' +
                '<svg width="34" height="34" viewBox="0 0 24 24" fill="none" stroke="#10b981" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" style="margin-bottom:12px;"><path d="M18 8a6 6 0 0 0-12 0c0 7-3 9-3 9h18s-3-2-3-9"></path><path d="M13.73 21a2 2 0 0 1-3.46 0"></path></svg>' +
                '<div style="font-weight:700; font-size:14.5px; color:var(--dh-text-main);">0 notifications</div>' +
                '<div style="font-size:12.5px; color:var(--dh-text-secondary); margin-top:5px; max-width:440px;">You are all caught up. New expiration, offer, and AI action alerts will appear here as soon as they happen in portfolio.db.</div>' +
                "</div>";
            return;
        }
        var typeLabel = { "offer": "Offer", "assistant_action": "AI Action", "expiry": "Expiry" };
        var sevDot = { "rose": "#f43f5e", "emerald": "#10b981", "purple": "#8b5cf6", "amber": "#f59e0b" };
        var sevBadge = {
            "rose": "background:#fff1f2; color:#e11d48; border:1px solid #fecdd3;",
            "emerald": "background:#ecfdf5; color:#059669; border:1px solid #a7f3d0;",
            "purple": "background:var(--dh-purple-50); color:var(--dh-purple-600); border:1px solid var(--dh-purple-100);",
            "amber": "background:#fffbeb; color:#d97706; border:1px solid #fde68a;"
        };
        centerBox.innerHTML =
            '<div style="font-size:12.5px; font-weight:600; color:var(--dh-text-secondary); margin-bottom:12px;">' +
            list.length + " new notification" + (list.length > 1 ? "s" : "") + " since your last visit</div>" +
            '<div style="display:flex; flex-direction:column; gap:10px;">' +
            list.map(function (a) {
                var dot = sevDot[a.severity] || sevDot.amber;
                return (
                    '<div style="display:flex; align-items:center; justify-content:space-between; gap:12px; padding:12px 16px; border:1px solid var(--dh-border); border-radius:10px; background:var(--dh-bg-subtle);">' +
                    '<div style="display:flex; align-items:flex-start; gap:10px; min-width:0;">' +
                    '<span style="width:8px; height:8px; border-radius:50%; background:' + dot + '; margin-top:5px; flex-shrink:0;"></span>' +
                    '<div style="min-width:0;">' +
                    '<div style="font-weight:700; font-size:13.5px; color:var(--dh-text-main);">' + escapeHtml(a.title) + "</div>" +
                    '<div style="font-size:12px; color:var(--dh-text-secondary); margin-top:2px;">' + escapeHtml(a.subtitle) +
                    (a.ref_ts ? ' <span style="color:var(--dh-text-muted);">&middot; ' + dhAlertRelTime(a.ref_ts) + "</span>" : "") +
                    "</div>" +
                    "</div>" +
                    "</div>" +
                    '<span class="dh-badge" style="font-size:10.5px; padding:2px 8px; ' + (sevBadge[a.severity] || sevBadge.amber) + '">' +
                    escapeHtml(typeLabel[a.type] || "Alert") + "</span>" +
                    "</div>"
                );
            }).join("") +
            "</div>";
    };

    window.refreshAuditLogsView = function () {
        var tbody = document.getElementById("dh-full-audit-tbody");
        if (!tbody) return;
        fetch("/api/audit-logs?limit=50", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : null; })
            .then(function (data) {
                var logs = (data && (data.logs || data.items || data)) || [];
                if (!Array.isArray(logs) || !logs.length) {
                    tbody.innerHTML = '<tr><td colspan="6" style="text-align:center; padding:20px; color:var(--dh-text-muted);">No entry returned.</td></tr>';
                    return;
                }
                tbody.innerHTML = logs.map(function (l) {
                    return (
                        "<tr>" +
                        "<td>" + escapeHtml(l.timestamp || "") + "</td>" +
                        "<td><strong>" + escapeHtml(l.domain_name || l.domain || "-") + "</strong></td>" +
                        "<td>" + escapeHtml(l.action_type || l.action || "") + "</td>" +
                        "<td>" + escapeHtml(l.provider || "") + "</td>" +
                        "<td>" + escapeHtml(l.status || "") + "</td>" +
                        '<td style="font-size:12px; color:var(--dh-text-secondary);">' + escapeHtml(String(l.details || "").slice(0, 120)) + "</td>" +
                        "</tr>"
                    );
                }).join("");
            })
            .catch(function () {});
    };

    window.exportPortfolioCsv = function () {
        var rows = window.DH_STATE.filteredDomains;
        if (!rows.length) {
            window.showDhToast("No domain to export.", true);
            return;
        }
        var header = ["domain_name", "status", "registrar", "current_nameservers", "ns_locked", "buy_now_price", "floor_price", "min_offer", "target_price", "sales_lander", "catchall_status", "expiration_date"];
        var csvLines = [header.join(",")];
        rows.forEach(function (d) {
            var line = header.map(function (k) {
                var v = d[k] == null ? "" : String(d[k]).replace(/"/g, '""');
                return '"' + v + '"';
            });
            csvLines.push(line.join(","));
        });
        var blob = new Blob([csvLines.join("\n")], { type: "text/csv;charset=utf-8;" });
        var url = URL.createObjectURL(blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = "portfolio-export-" + new Date().toISOString().slice(0, 10) + ".csv";
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
        window.showDhToast("CSV export generated (" + rows.length + " domains).");
    };

    window.triggerGlobalPortfolioSync = function () {
        _runAct("masterSync", function () {
            var t0 = Date.now();
            window.showDhToast("Master Sync (Registrars, 6 Marketplaces & PurelyMail) started toward portfolio.db...");
            return new Promise(function (resolve) {
                fetch("/api/system/sync_all", { method: "POST", headers: { Accept: "application/json" } })
                    .then(function (r) {
                        return r.json().catch(function () { return {}; }).then(function (d) {
                            if (d && typeof d === "object") d._httpStatus = r.status;
                            return d;
                        });
                    })
                    .then(function (res) {
                        var doneCb = function (r2) { finish(r2); resolve(r2); };
                        var errCb = function (err) { fail(err); resolve({ error: err }); };
                        if (window.handleJobRejected(res, function (existingId) {
                            window.pollJob(existingId, doneCb, errCb, { label: "Master Sync", timeoutMs: 1800000 });
                        })) {
                            if (!(res && res.existing_job_id)) resolve(res);
                            return;
                        }
                        if (res && res.async && res.job_id) {
                            window.pollJob(res.job_id, doneCb, errCb, { label: "Master Sync", timeoutMs: 1800000 });
                            return;
                        }
                        doneCb(res);
                    })
                    .catch(function () {
                        fail("The server could not be reached. Check your connection and try again.");
                        resolve({ error: "network" });
                    });
            });
            function finish(res) {
                var elapsed = Math.round((Date.now() - t0) / 1000);
                window.loadPortfolioFromDb();
                if (typeof window.renderMarketplaceMirrorTable === "function") {
                    window.renderMarketplaceMirrorTable();
                }
                if (res && res.message) {
                    window.showDhToast(res.message + " (" + elapsed + "s)");
                } else {
                    window.showDhToast("portfolio.db synced successfully in " + elapsed + "s.");
                }
            }
            function fail(err) {
                window.loadPortfolioFromDb();
                window.showDhToast("Master Sync error: " + err, true);
            }
        }, { label: "Master Sync" });
    };

    window.probeMarketplaceFromTab = function (mpKey) {
        _runAct("probeMp:" + mpKey, function () {
            window.showDhToast("API connection test for " + mpKey + "...");
            return fetch("/api/settings/probe/" + encodeURIComponent(mpKey), { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    var lat = res.latency_ms ? " (" + res.latency_ms + " ms)" : "";
                    var ok = res.status === "ok" || res.success;
                    window.showDhToast(mpKey + " : " + (res.message || "Test complete") + lat, !ok);
                })
                .catch(function (err) {
                    window.showDhToast(mpKey + " : Communication error (" + err + ")", true);
                });
        }, { label: "Probe " + mpKey });
    };

    window.syncMarketplaceFromTab = function (mpKey) {
        _runAct("syncMp:" + mpKey, function () {
            window.showDhToast("Syncing the " + mpKey + "_sync table in portfolio.db...");
            return fetch("/api/sync/marketplace/" + encodeURIComponent(mpKey), { method: "POST", headers: { Accept: "application/json" } })
                .then(function (r) { return r.json(); })
                .then(function (res) {
                    var lat = res.latency_ms ? " (" + res.latency_ms + " ms)" : "";
                    if (res && res.success) {
                        window.showDhToast((res.message || (mpKey + " synced")) + lat);
                        window.loadPortfolioFromDb();
                        if (typeof window.renderMarketplaceMirrorTable === "function") {
                            window.renderMarketplaceMirrorTable();
                        }
                    } else {
                        window.showDhToast("Sync failed " + mpKey + ": " + ((res && res.error) || "Error"), true);
                    }
                })
                .catch(function (err) {
                    window.showDhToast("Sync network error " + mpKey + ": " + err, true);
                });
        }, { label: "Sync " + mpKey });
    };

    window.INBOX_CURRENT_FOLDER = "inbox";
    window.INBOX_LOAD_SEQ = 0;
    window.INBOX_DETAIL_SEQ = 0;
    // Dual inbox machinery: the mail account selected for the current view.
    // "active" = hybrid .env routing (default); "custom" / "purelymail" =
    // an explicit UI selection (independent from MAIL_PROVIDER).
    window.INBOX_CURRENT_PROVIDER = "active";
    window.INBOX_PROVIDERS = {};              // providers[] catalog (last API response)
    window.INBOX_LAST_USED_PROVIDER = "";     // real transport of the last response
    window.INBOX_LAST_PROVIDER_LABEL = "PurelyMail";

    window._inboxSendLabel = function () {
        // 'active' resolves to the real transport of the last response.
        var p = (window.INBOX_CURRENT_PROVIDER === "custom" || window.INBOX_CURRENT_PROVIDER === "purelymail")
            ? window.INBOX_CURRENT_PROVIDER
            : (window.INBOX_LAST_USED_PROVIDER || "purelymail");
        if (p === "custom") return "Custom SMTP";
        var known = window.INBOX_PROVIDERS || {};
        var l = (known["purelymail"] && known["purelymail"].label) || "PurelyMail";
        return l + " SMTP";
    };

    window.updateInboxProviderUI = function () {
        var sendLabel = window._inboxSendLabel();
        var t = document.getElementById("inbox-composer-title");
        if (t) t.textContent = "Reply / Send on behalf of the Domain (" + sendLabel + " SSL)";
        var b = document.getElementById("inbox-send-btn-label");
        if (b) b.textContent = "Send via " + sendLabel;
    };

    window.renderInboxProviderSwitch = function (providers, usedId) {
        if (!providers || !providers.length) return;
        window.INBOX_PROVIDERS = {};
        providers.forEach(function (p) {
            window.INBOX_PROVIDERS[p.id] = p;
            var acc = document.getElementById("inbox-provider-acc-" + p.id);
            if (acc) acc.textContent = p.account ? "| " + p.account : (p.configured ? "" : "| not configured");
            var btn = document.getElementById("inbox-provider-btn-" + p.id);
            if (btn && !p.configured) {
                btn.title = "Not configured - open SMTP / IMAP Settings (card 14) to enable this account";
            }
        });
        // The real transport of the last response takes precedence for the highlight.
        if (usedId === "custom" || usedId === "purelymail") {
            window.INBOX_LAST_USED_PROVIDER = usedId;
        }
        var hi = window.INBOX_LAST_USED_PROVIDER;
        var bC = document.getElementById("inbox-provider-btn-custom");
        var bP = document.getElementById("inbox-provider-btn-purelymail");
        if (bC) bC.className = "dh-btn dh-btn-sm " + (hi === "custom" ? "dh-btn-dark" : "dh-btn-outline");
        if (bP) bP.className = "dh-btn dh-btn-sm " + (hi === "purelymail" ? "dh-btn-dark" : "dh-btn-outline");
        window.updateInboxProviderUI();
    };

    window.selectInboxProvider = function (id) {
        if (id !== "custom" && id !== "purelymail") return;
        if (id === window.INBOX_LAST_USED_PROVIDER) return; // already on this account
        window.INBOX_CURRENT_PROVIDER = id;
        // Immediate feedback on the labels, then reader reset + list reload
        // via the selected transport (fail-loud 400 if not configured).
        window.updateInboxProviderUI();
        window.switchInboxFolder(window.INBOX_CURRENT_FOLDER);
    };

    window.switchInboxFolder = function (folder) {
        if (folder !== "inbox" && folder !== "sent") return;
        window.INBOX_CURRENT_FOLDER = folder;
        var bi = document.getElementById("inbox-folder-btn-inbox");
        var bs = document.getElementById("inbox-folder-btn-sent");
        if (bi) bi.className = "dh-btn dh-btn-sm " + (folder === "inbox" ? "dh-btn-dark" : "dh-btn-outline");
        if (bs) bs.className = "dh-btn dh-btn-sm " + (folder === "sent" ? "dh-btn-dark" : "dh-btn-outline");
        var modeSel = document.getElementById("inbox-mode-filter");
        if (modeSel) modeSel.style.display = folder === "sent" ? "none" : "";
        // Reset the detail pane (the message list below is reloaded per folder).
        var subjEl = document.getElementById("inbox-detail-subject");
        var bodyEl = document.getElementById("inbox-detail-body");
        var stripEl = document.getElementById("inbox-domain-deal-strip");
        var delBtn = document.getElementById("inbox-delete-btn");
        var fuBtn = document.getElementById("inbox-followup-btn");
        if (subjEl) subjEl.textContent = folder === "sent"
            ? "Select an email from the Sent list on the left"
            : "Select an email from the list on the left";
        if (bodyEl) {
            bodyEl.style.maxHeight = "260px";
            bodyEl.textContent = "No message selected.";
        }
        if (stripEl) stripEl.style.display = "none";
        if (delBtn) delBtn.style.display = "none";
        if (fuBtn) fuBtn.style.display = "none";
        window.loadPurelymailInbox();
    };

    window.populateInboxDomainFilter = function () {
        var sel = document.getElementById("inbox-domain-filter");
        if (!sel) return;
        var cur = sel.value;
        var doms = (window.DH_STATE && window.DH_STATE.domains) || [];
        var html = '<option value="">All domains (' + doms.length + ')</option>';
        doms.forEach(function (d) {
            var name = d.domain_name || "";
            if (!name) return;
            var selected = name === cur ? " selected" : "";
            html += '<option value="' + escapeHtml(name) + '"' + selected + ">" + escapeHtml(name) + "</option>";
        });
        sel.innerHTML = html;
    };

    window.loadPurelymailInbox = function () {
        var listBox = document.getElementById("inbox-messages-list");
        var domSel = document.getElementById("inbox-domain-filter");
        var modeSel = document.getElementById("inbox-mode-filter");
        if (!listBox) return;

        var domFilter = domSel ? domSel.value : "";
        var modeFilter = modeSel ? modeSel.value : "all";

        listBox.innerHTML = '<div style="padding:24px 16px; text-align:center; color:var(--dh-text-muted); font-size:12.5px;">Connecting to PurelyMail over IMAP SSL...</div>';

        var folder = window.INBOX_CURRENT_FOLDER === "sent" ? "sent" : "inbox";
        var provQ = (window.INBOX_CURRENT_PROVIDER === "custom" || window.INBOX_CURRENT_PROVIDER === "purelymail")
            ? "&provider=" + window.INBOX_CURRENT_PROVIDER : "";
        var qs = "?limit=40&filter=" + encodeURIComponent(modeFilter)
            + "&folder=" + encodeURIComponent(folder) + provQ
            + (domFilter ? "&domain=" + encodeURIComponent(domFilter) : "");
        // Sequence guard: a folder change while loading
        // invalidates previous IMAP responses (concurrent requests).
        var seq = ++window.INBOX_LOAD_SEQ;
        fetch("/api/purelymail/inbox" + qs, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (seq !== window.INBOX_LOAD_SEQ) return; // stale response
                if (!data || !data.success) {
                    listBox.innerHTML =
                        '<div style="padding:22px 16px; color:var(--dh-rose-600); font-size:12.5px;">' +
                        escapeHtml((data && data.error) || "Unable to read the PurelyMail inbox.") +
                        "</div>";
                    // The badge still shows the requested transport
                    // (400 configuration errors carry mail_provider_label).
                    var providerBadgeErr = document.getElementById("inbox-mail-provider-badge");
                    if (providerBadgeErr && data && (data.mail_provider_label || data.mail_provider)) {
                        providerBadgeErr.textContent = "Mail provider: " + (data.mail_provider_label || data.mail_provider);
                    }
                    if (data && data.mail_provider) window.INBOX_LAST_USED_PROVIDER = data.mail_provider;
                    if (data && data.providers) window.renderInboxProviderSwitch(data.providers, data.mail_provider);
                    window.updateInboxProviderUI();
                    return;
                }

                var accBadge = document.getElementById("inbox-active-account-badge");
                if (accBadge && data.inbox_user) {
                    accBadge.textContent = "Inbox: " + data.inbox_user;
                }

                // Badge for the transport used for THIS ACCOUNT
                // (UI selection via ?provider=, hybrid .env routing otherwise).
                var providerBadge = document.getElementById("inbox-mail-provider-badge");
                if (providerBadge) {
                    providerBadge.textContent = "Mail provider: " + (data.mail_provider_label || data.mail_provider || "PurelyMail");
                }
                window.INBOX_LAST_PROVIDER_LABEL = data.mail_provider_label || data.mail_provider || "PurelyMail";
                window.INBOX_LAST_USED_PROVIDER = data.mail_provider || "";
                window.renderInboxProviderSwitch(data.providers, data.mail_provider);
                window.updateInboxProviderUI();

                // Sidebar badge = TOTAL messages in the received folder
                // (box size), not the unread count. Refreshed on every
                // inbox load: view open, filter change, folder switch,
                // send and delete all re-run loadPurelymailInbox().
                // Fallback: rendered list length.
                var sidebarInboxBadge = document.getElementById("sb-inbox-count");
                if (sidebarInboxBadge && data.folder === "inbox") {
                    sidebarInboxBadge.textContent = data.total_messages != null
                        ? data.total_messages : (data.messages || []).length;
                }

                // Folder counters: Sent = local history (sent_count),
                // Inbox = total messages in the received folder.
                var sentBadge = document.getElementById("inbox-folder-sent-count");
                if (sentBadge) {
                    sentBadge.textContent = data.sent_count != null
                        ? data.sent_count : (data.folder === "sent" ? (data.messages || []).length : 0);
                }
                var inboxBadge = document.getElementById("inbox-folder-inbox-count");
                if (inboxBadge && data.folder === "inbox") {
                    inboxBadge.textContent = data.total_messages != null ? data.total_messages : (data.messages || []).length;
                }

                var msgs = data.messages || [];
                var cntBadge = document.getElementById("inbox-list-count-badge");
                if (cntBadge) {
                    cntBadge.textContent = msgs.length + " message(s)";
                }

                if (!msgs.length) {
                    listBox.innerHTML = '<div style="padding:28px 16px; text-align:center; color:var(--dh-text-muted); font-size:12.5px;">No email found for this filter.</div>';
                    return;
                }

                listBox.innerHTML = msgs.map(function (m) {
                    var unreadDot = m.unread
                        ? '<span style="width:8px; height:8px; border-radius:50%; background:#10b981; display:inline-block; flex-shrink:0;"></span>'
                        : "";
                    var domPill = m.matched_domain
                        ? '<span class="dh-badge ' + (m.in_portfolio ? "dh-badge-listed" : "dh-badge-pending") + '" style="font-size:10.5px; padding:2px 7px;">' +
                          escapeHtml(m.matched_domain) +
                          (m.buy_now_price ? " | " + formatUsd(m.buy_now_price) : "") +
                          "</span>"
                        : "";
                    var bg = m.unread ? "#f8fafc" : "#ffffff";
                    var srcBadge = "";
                    if (m.source === "crm" || m.source === "assistant" || m.source === "imap") {
                        var srcLabel = m.source === "crm" ? "CRM" : (m.source === "assistant" ? "Assistant" : "IMAP");
                        srcBadge = '<span style="font-size:10px; font-weight:700; padding:2px 6px; border-radius:8px; background:rgba(37,99,235,.12); color:#1d4ed8;">' + srcLabel + "</span>";
                    }

                    return (
                        '<div style="padding:13px 16px; border-bottom:1px solid var(--dh-border); background:' + bg + '; cursor:pointer; transition:background 0.15s;" ' +
                        'data-inbox-uid="' + escapeHtml(m.uid) + '" onclick="openInboxMessage(this.getAttribute(\'data-inbox-uid\'))">' +
                        '<div style="display:flex; align-items:center; justify-content:space-between; gap:8px; margin-bottom:4px;">' +
                        '<div style="display:flex; align-items:center; gap:6px; font-weight:' + (m.unread ? "700" : "600") + '; font-size:13px; color:var(--dh-text-main); overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">' +
                        unreadDot +
                        "<span>" + escapeHtml(m.from_name || m.from_email) + "</span>" +
                        "</div>" +
                        '<span style="font-size:11px; color:var(--dh-text-muted); flex-shrink:0;">' + escapeHtml(m.date || "") + "</span>" +
                        "</div>" +
                        '<div style="font-size:12.5px; font-weight:' + (m.unread ? "700" : "500") + '; color:var(--dh-text-main); margin-bottom:6px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;">' +
                        escapeHtml(m.subject) +
                        "</div>" +
                        '<div style="display:flex; align-items:center; justify-content:space-between; gap:8px;">' +
                        domPill +
                        '<span style="display:flex; align-items:center; gap:6px;">' + srcBadge +
                        '<span style="font-size:11px; color:var(--dh-text-muted);">To: ' + escapeHtml(m.recipient_email || "-") + "</span>" +
                        "</span>" +
                        "</div>" +
                        "</div>"
                    );
                }).join("");
            })
            .catch(function (err) {
                if (seq !== window.INBOX_LOAD_SEQ) return; // stale response
                listBox.innerHTML = '<div style="padding:20px; color:var(--dh-rose-600); font-size:12.5px;">IMAP network error: ' + escapeHtml(String(err)) + "</div>";
            });
    };

    window.openInboxMessage = function (uid) {
        var subjEl = document.getElementById("inbox-detail-subject");
        var metaEl = document.getElementById("inbox-detail-meta");
        var bodyEl = document.getElementById("inbox-detail-body");
        var stripEl = document.getElementById("inbox-domain-deal-strip");
        var delBtn = document.getElementById("inbox-delete-btn");

        var fuBtn = document.getElementById("inbox-followup-btn");
        var isSent = window.INBOX_CURRENT_FOLDER === "sent";
        var dseq = ++window.INBOX_DETAIL_SEQ;

        if (subjEl) subjEl.textContent = "Loading message #" + uid + "...";
        if (bodyEl) bodyEl.textContent = "Reading over IMAP...";

        // The message detail is read from the selected account (?provider=).
        var pSuffix = (window.INBOX_CURRENT_PROVIDER === "custom" || window.INBOX_CURRENT_PROVIDER === "purelymail")
            ? (isSent ? "&provider=" : "?provider=") + window.INBOX_CURRENT_PROVIDER : "";
        fetch("/api/purelymail/inbox/" + encodeURIComponent(uid) + (isSent ? "?folder=sent" : "") + pSuffix, { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (dseq !== window.INBOX_DETAIL_SEQ) return; // stale response
                if (!d || !d.success) {
                    if (bodyEl) bodyEl.textContent = (d && d.error) || "Unable to read this message.";
                    return;
                }
                window.INBOX_CURRENT_DETAIL = d;

                if (subjEl) subjEl.textContent = d.subject || "(No subject)";
                if (metaEl) {
                    metaEl.innerHTML = isSent
                        ? "<strong>Sent to:</strong> <code>" + escapeHtml(d.to_email || d.to_header || "") + "</code> | " +
                          "<strong>From:</strong> " + escapeHtml(d.from_email || "") + " | " +
                          "<span>" + escapeHtml(d.date || "") + "</span>"
                        : "<strong>From:</strong> " + escapeHtml(d.from_name || "") + " &lt;" + escapeHtml(d.from_email || "") + "&gt; | " +
                          "<strong>Received on:</strong> <code>" + escapeHtml(d.recipient_email || d.to_header || "") + "</code> | " +
                          "<span>" + escapeHtml(d.date || "") + "</span>";
                }
                if (bodyEl) {
                    if (d.body_html) {
                        // HTML e-mail: rendered inside a sandboxed iframe (no scripts,
                        // links open in a new tab, remote images allowed).
                        bodyEl.innerHTML = "";
                        bodyEl.style.maxHeight = "420px";
                        var frame = document.createElement("iframe");
                        frame.setAttribute("sandbox", "allow-popups");
                        frame.style.cssText = "width:100%; height:400px; border:1px solid var(--dh-border); border-radius:8px; background:#ffffff; display:block;";
                        frame.srcdoc = d.body_html;
                        bodyEl.appendChild(frame);
                    } else {
                        bodyEl.style.maxHeight = "260px";
                        bodyEl.textContent = d.body_text || "(Textless message)";
                    }
                }
                if (delBtn) delBtn.style.display = isSent ? "none" : "inline-flex";
                if (fuBtn) fuBtn.style.display = "inline-flex";

                document.getElementById("inbox-current-uid").value = d.uid || "";
                document.getElementById("inbox-current-domain").value = d.matched_domain || "";
                document.getElementById("inbox-current-domain-id").value = (d.domain_info && d.domain_info.id) || "";
                document.getElementById("inbox-reply-in-reply-to").value = d.message_id || "";
                document.getElementById("inbox-reply-references").value = d.references || d.message_id || "";

                document.getElementById("inbox-reply-from").value = d.suggested_from_email || "";
                document.getElementById("inbox-reply-to").value = isSent ? (d.to_email || "") : (d.from_email || "");
                var reSubj = d.subject || "Domain Inquiry";
                if (reSubj.toLowerCase().indexOf("re:") !== 0) {
                    reSubj = "Re: " + reSubj;
                }
                document.getElementById("inbox-reply-subject").value = reSubj;

                if (d.domain_info && stripEl) {
                    var info = d.domain_info;
                    stripEl.style.display = "flex";
                    document.getElementById("inbox-deal-domain-name").textContent = info.domain_name;
                    document.getElementById("inbox-deal-prices-summary").textContent =
                        "Buy Now: " + formatUsd(info.buy_now_price) +
                        " | Floor: " + formatUsd(info.floor_price) +
                        " | Min Offer: " + formatUsd(info.min_offer);
                    document.getElementById("inbox-deal-recipient-info").textContent =
                        "Contacted via " + (d.recipient_email || ("*@" + info.domain_name)) + " | Registrar: " + (info.registrar || "-");
                } else if (stripEl) {
                    stripEl.style.display = "none";
                }
            })
            .catch(function (err) {
                if (bodyEl) bodyEl.textContent = "Error: " + err;
            });
    };

    window.followUpInboxMessage = function () {
        var cur = window.INBOX_CURRENT_DETAIL || {};
        var isSent = window.INBOX_CURRENT_FOLDER === "sent";
        var recipient = isSent ? (cur.to_email || "") : (cur.from_email || "");
        if (!recipient) {
            window.showDhToast("No recipient found for this message.", true);
            return;
        }
        var fromEm = cur.suggested_from_email || cur.from_email || "";
        var subj = cur.subject || "Follow-up";
        if (subj.toLowerCase().indexOf("re:") !== 0) subj = "Re: " + subj;
        document.getElementById("inbox-reply-from").value = fromEm;
        document.getElementById("inbox-reply-to").value = recipient;
        document.getElementById("inbox-reply-subject").value = subj;
        document.getElementById("inbox-reply-in-reply-to").value = cur.message_id || "";
        document.getElementById("inbox-reply-references").value = cur.references || cur.message_id || "";
        var box = document.getElementById("inbox-reply-body");
        if (box) {
            box.focus();
            box.scrollIntoView({ behavior: "smooth", block: "center" });
        }
        window.showDhToast("Composer pre-filled with this thread - edit the body and send.");
    };

    window.openNewCatchallCompose = function () {
        window.INBOX_CURRENT_DETAIL = null;
        var domSel = document.getElementById("inbox-domain-filter");
        var chosenDom = (domSel && domSel.value) || ((window.DH_STATE.domains[0] && window.DH_STATE.domains[0].domain_name) || "your-domain.com");

        document.getElementById("inbox-detail-subject").textContent = "New Outgoing Message (" + window._inboxSendLabel() + ")";
        document.getElementById("inbox-detail-meta").textContent = "Choose the sender domain alias and the recipient below.";
        document.getElementById("inbox-detail-body").textContent = "Compose your message in the composer below.";
        document.getElementById("inbox-domain-deal-strip").style.display = "none";
        document.getElementById("inbox-delete-btn").style.display = "none";

        document.getElementById("inbox-current-uid").value = "";
        document.getElementById("inbox-current-domain").value = chosenDom;
        document.getElementById("inbox-reply-in-reply-to").value = "";
        document.getElementById("inbox-reply-references").value = "";
        document.getElementById("inbox-reply-from").value = "sales@" + chosenDom;
        document.getElementById("inbox-reply-to").value = "";
        document.getElementById("inbox-reply-subject").value = "Domain Availability - " + chosenDom;
        document.getElementById("inbox-reply-body").value = "";
        document.getElementById("inbox-reply-to").focus();
    };

    window.insertInboxDealSnippet = function (snippetType) {
        var cur = window.INBOX_CURRENT_DETAIL || {};
        var info = cur.domain_info || {};
        var dom = info.domain_name || document.getElementById("inbox-current-domain").value || "the domain";
        // Zero hardcoded prices: the domain's stored prices first, then the
        // runtime config from /api/public-config (app_settings / .env), and
        // finally an explicit "[Price TBD]" placeholder.
        var cfg = window.CRM_RUNTIME_CONFIG || {};
        var binNum = Number(info.buy_now_price) > 0 ? Number(info.buy_now_price)
            : (Number(cfg.defaultBuyNowUsd) > 0 ? Number(cfg.defaultBuyNowUsd) : null);
        var flrNum = Number(info.floor_price) > 0 ? Number(info.floor_price)
            : (Number(info.buy_now_price) > 0 ? Number(info.buy_now_price)
            : (Number(cfg.defaultFloorPriceUsd) > 0 ? Number(cfg.defaultFloorPriceUsd) : null));
        var bin = binNum != null ? formatUsd(binNum) : "[Price TBD]";
        var flr = flrNum != null ? formatUsd(flrNum) : "[Price TBD]";
        var shUrl = cur.spaceship_lander_url || ("https://www.spaceship.com/marketplace/domain/" + dom);
        var sedoUrl = cur.sedo_offer_url || ("https://www.sedo.com/commerce/offer?domain=" + dom);

        var text = "";
        if (snippetType === "bin") {
            text =
                "Hello,\n\nThank you for your inquiry regarding " + dom + ".\n" +
                "The Buy Now price for immediate acquisition of " + dom + " is " + bin + " USD.\n\n" +
                "Best regards,\nDomain Sales";
        } else if (snippetType === "floor") {
            text =
                "Hello,\n\nThank you for your offer on " + dom + ".\n" +
                "While our standard Buy Now price is " + bin + " USD, we can accept a firm counter-offer of " + flr + " USD for a quick closing.\n\n" +
                "Best regards,\nDomain Sales";
        } else if (snippetType === "checkout") {
            text =
                "You can complete the secure transaction and instant domain transfer via either of our verified escrow partners:\n" +
                "- Spaceship SellerHub Checkout: " + shUrl + "\n" +
                "- Sedo Escrow Offer Page: " + sedoUrl + "\n";
        }

        var box = document.getElementById("inbox-reply-body");
        if (!box) return;
        box.value = box.value ? (box.value.trim() + "\n\n" + text) : text;
        box.focus();
    };

    window.sendPurelymailReply = function () {
        var fromEm = document.getElementById("inbox-reply-from").value.trim();
        var toEm = document.getElementById("inbox-reply-to").value.trim();
        var subj = document.getElementById("inbox-reply-subject").value.trim();
        var body = document.getElementById("inbox-reply-body").value.trim();
        var inReplyTo = document.getElementById("inbox-reply-in-reply-to").value.trim();
        var refs = document.getElementById("inbox-reply-references").value.trim();
        var btn = document.getElementById("inbox-send-btn");

        if (!fromEm || !toEm || !body) {
            window.showDhToast("Please fill in the sender address (From), the recipient (To), and the message.", true);
            return;
        }

        _runAct("sendEmail", function () {
            window.showDhToast("Sending the email via " + window._inboxSendLabel() + " (" + fromEm + " -> " + toEm + ")...");

            return fetch("/api/purelymail/inbox/send", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                from_email: fromEm,
                to_email: toEm,
                subject: subj,
                body_text: body,
                in_reply_to: inReplyTo,
                references: refs,
                // Send via the account selected in the UI
                // ('active' = hybrid .env routing, zero regression).
                provider: window.INBOX_CURRENT_PROVIDER
            })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (!res || !res.success) {
                    window.showDhToast("SMTP send error: " + ((res && res.error) || "Unknown"), true);
                    return;
                }
                window.showDhToast("Email sent successfully with sender " + fromEm +
                    (res.mail_provider_label ? " (via " + res.mail_provider_label + ")" : "") + ".");
                document.getElementById("inbox-reply-body").value = "";
                // Sent counter (sent_emails) + automatic list refresh in the Sent folder.
                var sentBadge = document.getElementById("inbox-folder-sent-count");
                if (sentBadge && res.sent_count != null) {
                    sentBadge.textContent = res.sent_count;
                }
                if (window.INBOX_CURRENT_FOLDER === "sent") {
                    window.loadPurelymailInbox();
                }
            })
            .catch(function (err) {
                window.showDhToast("SMTP network error: " + err, true);
            });
        }, { btn: btn, label: "Send Email" });
    };

    window.deleteCurrentInboxMessage = function () {
        var uid = document.getElementById("inbox-current-uid").value;
        if (!uid) return;
        if (!window.confirm("Delete this message from the inbox? This cannot be undone.")) return;
        var btn = document.getElementById("inbox-delete-btn");
        if (btn) btn.disabled = true;
        // Delete inside the selected account (?provider=).
        var pSuffix = (window.INBOX_CURRENT_PROVIDER === "custom" || window.INBOX_CURRENT_PROVIDER === "purelymail")
            ? "?provider=" + window.INBOX_CURRENT_PROVIDER : "";
        fetch("/api/purelymail/inbox/" + encodeURIComponent(uid) + "/delete" + pSuffix, { method: "POST" })
            .then(function (r) {
                return r.json().catch(function () { return {}; }).then(function (d) {
                    return { ok: r.ok, code: r.status, data: d || {} };
                });
            })
            .then(function (out) {
                if (btn) btn.disabled = false;
                if (out.ok && out.data.success) {
                    window.showDhToast("Message deleted from the inbox.");
                    window.loadPurelymailInbox();
                } else {
                    window.showDhToast((out.data && out.data.error) || ("Inbox delete failed: " + window._dhPlainHttp(out.code)), true);
                }
            })
            .catch(function (e) {
                if (btn) btn.disabled = false;
                window.showDhToast("Inbox delete request failed: " + (e && e.message ? e.message : e), true);
            });
    };

    window.recordOfferFromInboxEmail = function () {
        var domId = document.getElementById("inbox-current-domain-id").value;
        var amt = Number(document.getElementById("inbox-offer-amount-input").value);
        var cur = window.INBOX_CURRENT_DETAIL || {};
        if (!domId || !amt || amt <= 0) {
            window.showDhToast("Enter a valid offer amount (USD > 0).", true);
            return;
        }
        fetch("/api/domain/" + encodeURIComponent(domId) + "/offers", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({
                amount: amt,
                source: "Catch-All Email",
                note: "From: " + (cur.from_email || "") + " - Subject: " + (cur.subject || "")
            })
        })
            .then(function (r) { return r.json(); })
            .then(function (res) {
                if (res && res.success) {
                    document.getElementById("inbox-offer-amount-input").value = "";
                    window.showDhToast("$" + amt + " offer recorded in the offers table (portfolio.db).");
                    window.loadPortfolioFromDb();
                } else {
                    window.showDhToast((res && res.error) || "Error while recording the offer.", true);
                }
            })
            .catch(function (e) {
                window.showDhToast("Offer recording request failed: " + (e && e.message ? e.message : e), true);
            });
    };

    window.inspectCurrentInboxDomain = function () {
        var dom = document.getElementById("inbox-current-domain").value;
        if (dom && typeof window.openDomainInspectModal === "function") {
            window.openDomainInspectModal(dom);
        }
    };

    window.loadWatchlist = function () {
        var tbody = document.getElementById("watchlist-tbody");
        if (!tbody) return;
        tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:var(--dh-text-muted);">Loading watchlist...</td></tr>';
        fetch("/api/watchlist", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (!d || !d.success) {
                    tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:#b91c1c;">' +
                        escapeHtml((d && d.error) || "Unable to load the watchlist.") + "</td></tr>";
                    return;
                }
                var n = d.notify || {};
                var st = document.getElementById("watchlist-notify-status");
                if (st) {
                    st.textContent = "Telegram: " + (n.telegram_configured ? "ON" : "OFF") +
                        "   |   Slack webhook: " + (n.slack_configured ? "ON (" + (n.slack_url_masked || "") + ")" : "OFF");
                }
                var sl = document.getElementById("watchlist-slack-url");
                if (sl && !sl.value) {
                    sl.placeholder = n.slack_url_masked
                        ? "Saved: " + n.slack_url_masked + " (type a new URL to replace, empty to clear)"
                        : "https://hooks.slack.com/services/... (optional Slack webhook)";
                }
                var items = d.items || [];
                if (!items.length) {
                    tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:var(--dh-text-muted);">No domain in the watchlist yet - add a target above.</td></tr>';
                    return;
                }
                var html = "";
                items.forEach(function (it) {
                    var badge;
                    if (it.status === "available") {
                        badge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(5,150,105,.14); color:#047857;">AVAILABLE NOW</span>';
                    } else if (it.status === "purchased") {
                        badge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(100,116,139,.14); color:#475569;">Purchased</span>';
                    } else if (it.status === "removed") {
                        badge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(100,116,139,.10); color:#94a3b8;">Removed</span>';
                    } else {
                        badge = '<span style="font-size:11px; font-weight:700; padding:2px 8px; border-radius:9px; background:rgba(37,99,235,.12); color:#1d4ed8;">Watching</span>';
                    }
                    var actions = "";
                    var base = ' data-wl-id="' + escapeHtml(String(it.id)) + '" data-wl-domain="' + escapeHtml(it.domain_name) +
                        '" type="button" class="dh-btn dh-btn-sm dh-btn-outline" style="margin-right:6px;"';
                    if (it.status !== "purchased" && it.status !== "removed") {
                        actions += '<button' + base + ' onclick="watchlistCheckOne(this)">Check Now</button>';
                    }
                    if (it.status === "watching" || it.status === "available") {
                        actions += '<button' + base + ' data-wl-status="purchased" onclick="watchlistSetStatus(this)">Mark Purchased</button>';
                    }
                    if (it.status === "removed") {
                        actions += '<button' + base + ' data-wl-status="watching" onclick="watchlistSetStatus(this)">Watch Again</button>';
                    }
                    actions += '<button' + base + ' style="color:#be123c; border-color:#fecdd3;" onclick="watchlistRemove(this)">Remove</button>';
                    html += '<tr style="border-top:1px solid var(--dh-border);">' +
                        '<td style="padding:8px 12px; font-weight:600;">' + escapeHtml(it.domain_name) + "</td>" +
                        '<td style="padding:8px 12px;">' + (it.target_budget != null ? escapeHtml(formatUsd(it.target_budget)) : '<span style="color:var(--dh-text-muted);">-</span>') + "</td>" +
                        '<td style="padding:8px 12px; max-width:200px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap;" title="' + escapeHtml(it.reason || "") + '">' + escapeHtml(it.reason || "-") + "</td>" +
                        "<td style=\"padding:8px 12px;\">" + badge + "</td>" +
                        '<td style="padding:8px 12px; color:var(--dh-text-muted);">' + escapeHtml(String(it.last_checked_at || "-").replace("T", " ").slice(0, 16)) + "</td>" +
                        '<td style="padding:8px 12px;">' + escapeHtml(it.last_check_result || "-") + "</td>" +
                        '<td style="padding:8px 12px; white-space:nowrap;">' + actions + "</td>" +
                        "</tr>";
                });
                tbody.innerHTML = html;
            })
            .catch(function (e) {
                tbody.innerHTML = '<tr><td colspan="7" style="padding:14px 12px; color:#b91c1c;">Error: ' +
                    escapeHtml(String(e)) + "</td></tr>";
            });
    };

    window.watchlistAdd = function () {
        var domEl = document.getElementById("watchlist-domain-input");
        var budEl = document.getElementById("watchlist-budget-input");
        var reaEl = document.getElementById("watchlist-reason-input");
        var dom = domEl ? domEl.value.trim() : "";
        if (!dom) {
            window.showDhToast("Enter a domain to watch (e.g. example.com).", true);
            return;
        }
        var budget = null;
        if (budEl && budEl.value !== "") {
            budget = Number(budEl.value);
            if (isNaN(budget) || budget < 0) budget = null;
        }
        _runAct("watchlistAdd:" + dom, function () {
            return fetch("/api/watchlist", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({
                    domain_name: dom,
                    target_budget: budget,
                    reason: reaEl ? reaEl.value.trim() : ""
                })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
                .then(function (res) {
                    if (!res.ok || !res.d || !res.d.success) {
                        window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                        return;
                    }
                    if (domEl) domEl.value = "";
                    if (budEl) budEl.value = "";
                    if (reaEl) reaEl.value = "";
                    window.showDhToast("Watching " + res.d.domain + " (RDAP probe every 6h + on demand).");
                    window.loadWatchlist();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { label: "Add Watchlist", domain: dom });
    };

    window.watchlistCheckOne = function (btn) {
        var id = Number(btn.getAttribute("data-wl-id"));
        var dom = btn.getAttribute("data-wl-domain") || "";
        if (!id) return;
        btn.disabled = true;
        fetch("/api/watchlist/check", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ watchlist_id: id })
        })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                if (window.handleJobRejected(d, function (existingId) {
                    window.pollJob(existingId, function (result) {
                        btn.disabled = false;
                        handle(result);
                    }, function (err) {
                        btn.disabled = false;
                        window.showDhToast(err, true);
                    }, { label: "Watchlist Check", domain: dom, timeoutMs: 120000 });
                })) {
                    // queue_full (429): no existing job to track -> re-enable now.
                    // duplicate (409): the existing-job poll above re-enables on completion.
                    if (d.error === "queue_full") btn.disabled = false;
                    return;
                }
                if (d && d.async && d.job_id) {
                    btn.disabled = true;
                    window.pollJob(d.job_id, function (result) {
                        btn.disabled = false;
                        handle(result);
                    }, function (err) {
                        btn.disabled = false;
                        window.showDhToast(err, true);
                    }, { label: "Watchlist Check", domain: dom, timeoutMs: 120000 });
                    return;
                }
                handle(d);
            })
            .catch(function (e) {
                btn.disabled = false;
                window.showDhToast("Network error: " + e, true);
            });
        function handle(d) {
            if (!d || !d.success || !d.results || !d.results.length) {
                window.showDhToast((d && d.error) || "Watchlist check failed.", true);
                return;
            }
            var r0 = d.results[0];
            if (r0.became_available) {
                window.showDhToast("AVAILABLE NOW: " + r0.domain + " - alert sent (Telegram/Slack).");
            } else {
                window.showDhToast(r0.domain + " : " + r0.result + (r0.detail ? " (" + r0.detail + ")" : ""));
            }
            window.loadWatchlist();
        }
    };

    window.watchlistCheckAll = function () {
        if (!window.confirm("Probe every watching domain now (max 50, RDAP, ~6s each)?")) return;
        _runAct("watchlistCheckAll", function () {
            window.showDhToast("Checking all watching domains (this can take a minute)...");
            return new Promise(function (resolve) {
                fetch("/api/watchlist/check", {
                    method: "POST",
                    headers: { "Content-Type": "application/json", Accept: "application/json" },
                    body: JSON.stringify({})
                })
                    .then(function (r) {
                        return r.json().catch(function () { return {}; }).then(function (d) {
                            if (d && typeof d === "object") d._httpStatus = r.status;
                            return d;
                        });
                    })
                    .then(function (d) {
                        var doneCb = function (result) { handle(result); resolve(result); };
                        var errCb = function (err) { window.showDhToast(err, true); resolve({ error: err }); };
                        if (window.handleJobRejected(d, function (existingId) {
                            window.pollJob(existingId, doneCb, errCb, { label: "Watchlist Check", timeoutMs: 900000 });
                        })) {
                            if (!(d && d.existing_job_id)) resolve(d);
                            return;
                        }
                        if (d && d.async && d.job_id) {
                            window.pollJob(d.job_id, doneCb, errCb, { label: "Watchlist Check", timeoutMs: 900000 });
                            return;
                        }
                        doneCb(d);
                    })
                    .catch(function (e) {
                        window.showDhToast("Network error: " + e, true);
                        resolve({ error: String(e) });
                    });
            });
        }, { label: "Watchlist Check" });
        function handle(d) {
            if (!d || !d.success) {
                window.showDhToast((d && d.error) || "Watchlist check failed.", true);
                return;
            }
            var newAvail = (d.results || []).filter(function (x) { return x.became_available; });
            if (newAvail.length) {
                window.showDhToast(newAvail.length + " domain(s) became AVAILABLE: " +
                    newAvail.map(function (x) { return x.domain; }).join(", "));
            } else {
                window.showDhToast(d.checked + " domain(s) checked - none available yet.");
            }
            window.loadWatchlist();
        }
    };

    window.watchlistSetStatus = function (btn) {
        var id = Number(btn.getAttribute("data-wl-id"));
        var status = btn.getAttribute("data-wl-status") || "";
        var dom = btn.getAttribute("data-wl-domain") || "";
        if (!id || (status !== "purchased" && status !== "watching")) return;
        if (!window.confirm("Set status \"" + status + "\" for " + dom + "?")) return;
        btn.disabled = true;
        fetch("/api/watchlist/status", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ watchlist_id: id, status: status })
        })
            .then(function (r) { return r.json(); })
            .then(function (d) {
                btn.disabled = false;
                if (!d || !d.success) {
                    window.showDhToast((d && d.error) || "Status update failed.", true);
                    return;
                }
                window.showDhToast(dom + " : status set to " + status + ".");
                window.loadWatchlist();
            })
            .catch(function (e) {
                btn.disabled = false;
                window.showDhToast("Network error: " + e, true);
            });
    };

    window.watchlistRemove = function (btn) {
        var id = Number(btn.getAttribute("data-wl-id"));
        var dom = btn.getAttribute("data-wl-domain") || "";
        if (!id) return;
        if (!window.confirm("Remove " + dom + " from the watchlist?")) return;
        _runAct("watchlistRemove:" + id, function () {
            return fetch("/api/watchlist/remove", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ watchlist_id: id })
            })
                .then(function (r) { return r.json(); })
                .then(function (d) {
                    if (!d || !d.success) {
                        window.showDhToast((d && d.error) || "Remove failed.", true);
                        return;
                    }
                    window.showDhToast(dom + " removed from the watchlist.");
                    window.loadWatchlist();
                })
                .catch(function (e) {
                    window.showDhToast("Network error: " + e, true);
                });
        }, { btn: btn, label: "Remove Watchlist", domain: dom });
    };

    window.saveWatchlistSlack = function () {
        var el = document.getElementById("watchlist-slack-url");
        var url = el ? el.value.trim() : "";
        fetch("/api/watchlist/notify-config", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ slack_webhook_url: url })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, code: r.status, d: d }; }); })
            .then(function (res) {
                if (!res.ok || !res.d || !res.d.success) {
                    window.showDhToast((res.d && res.d.error) || window._dhPlainHttp(res.code), true);
                    return;
                }
                if (el) el.value = "";
                window.showDhToast(res.d.slack_configured ? "Slack webhook saved for watchlist alerts." : "Slack webhook cleared.");
                window.loadWatchlist();
            })
            .catch(function (e) {
                window.showDhToast("Network error: " + e, true);
            });
    };

    window.switchAutomationsSubtab = function (paneId, btnEl) {
        document.querySelectorAll("[data-automations-tab]").forEach(function (b) {
            if (btnEl) b.classList.toggle("active", b === btnEl);
        });
        var a = document.getElementById("auto-alerts");
        var s = document.getElementById("auto-snapshots");
        if (a) a.style.display = paneId === "auto-alerts" ? "" : "none";
        if (s) s.style.display = paneId === "auto-snapshots" ? "" : "none";
    };

    window.loadAlertChannels = function () {
        fetch("/api/alert_channels", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
            .then(function (d) {
                var ch = d.channels || {};
                var setBadge = function (id, on, onTxt, offTxt) {
                    var el = document.getElementById(id);
                    if (!el) return;
                    el.textContent = on ? onTxt : offTxt;
                    el.className = "dh-badge " + (on ? "dh-badge-listed" : "dh-badge-pending");
                };
                var setVal = function (id, v) {
                    var el = document.getElementById(id);
                    if (el) el.value = v || "";
                };
                // Slack
                var sl = ch.slack || {};
                setBadge("ac-slack-badge", sl.configured, "Configured", "Not configured");
                var slSt = document.getElementById("ac-slack-status");
                if (slSt) slSt.textContent = sl.configured
                    ? "Active webhook: " + (sl.url_masked || "")
                    : "No dedicated webhook - falling back to the Watchlist webhook, then the SLACK_WEBHOOK_URL env variable.";
                // Discord
                var dd = ch.discord || {};
                setBadge("ac-discord-badge", dd.configured, "Configured", "Not configured");
                var ddSt = document.getElementById("ac-discord-status");
                if (ddSt) ddSt.textContent = dd.configured
                    ? "Active webhook: " + (dd.url_masked || "")
                    : "No Discord webhook configured.";
                // E-mail
                var em = ch.email || {};
                setBadge("ac-email-badge", em.enabled, "Active", "Inactive");
                setVal("ac-email-to", em.to);
                setVal("ac-email-from", em.from);
                var en = document.getElementById("ac-email-enabled");
                if (en) en.checked = !!em.enabled;
                var emSt = document.getElementById("ac-email-status");
                if (emSt) emSt.textContent = em.enabled
                    ? "Sending via PurelyMail SMTP (portfolio alias) to " + (em.to || "") + "."
                    : "Channel inactive. Enable it, then fill in recipient + sender alias.";
            })
            .catch(function (err) {
                ["ac-slack-status", "ac-discord-status", "ac-email-status"].forEach(function (id) {
                    var el = document.getElementById(id);
                    if (el) el.textContent = "Loading error: " + String(err);
                });
            });
    };

    window.saveAlertChannels = function () {
        var statusEl = document.getElementById("ac-save-status");
        var payload = {
            email_enabled: document.getElementById("ac-email-enabled").checked ? "1" : "0",
            email_to: document.getElementById("ac-email-to").value.trim(),
            email_from: document.getElementById("ac-email-from").value.trim()
        };
        var s = document.getElementById("ac-slack-url").value.trim();
        if (s) payload.slack_webhook_url = s;
        var dd = document.getElementById("ac-discord-url").value.trim();
        if (dd) payload.discord_webhook_url = dd;
        _runAct("saveAlertChannels", function () {
            return fetch("/api/alert_channels", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify(payload)
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (res) {
                    if (res.ok) {
                        statusEl.innerHTML = '<span style="color:var(--dh-emerald-600); font-weight:600;">Channels saved.</span>';
                        window.showDhToast("Alert channels saved");
                        document.getElementById("ac-slack-url").value = "";
                        document.getElementById("ac-discord-url").value = "";
                        window.loadAlertChannels();
                    } else {
                        statusEl.innerHTML = '<span style="color:#b91c1c;">' + escapeHtml(res.d.error || "Save failed") + '</span>';
                        window.showDhToast(res.d.error || "Failed to save channels", true);
                    }
                })
                .catch(function (err) {
                    statusEl.innerHTML = '<span style="color:#b91c1c;">Network error: ' + escapeHtml(String(err)) + '</span>';
                });
        }, { label: "Save Alert Channels" });
    };

    window.removeAlertChannel = function (ch) {
        if (ch !== "slack" && ch !== "discord") return;
        var payload = ch === "slack" ? { slack_webhook_url: "" } : { discord_webhook_url: "" };
        fetch("/api/alert_channels", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify(payload)
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                if (res.ok) {
                    window.showDhToast(ch + " webhook removed");
                    window.loadAlertChannels();
                } else {
                    window.showDhToast(res.d.error || "Removal failed", true);
                }
            })
            .catch(function () { window.showDhToast("Network error", true); });
    };

    window.testAlertChannel = function (ch) {
        var statusEl = document.getElementById("ac-" + ch + "-status");
        if (statusEl) statusEl.textContent = "Sending test...";
        _runAct("testAlert:" + ch, function () {
            return fetch("/api/alert_channels/test", {
                method: "POST",
                headers: { "Content-Type": "application/json", Accept: "application/json" },
                body: JSON.stringify({ channels: [ch] })
            })
                .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
                .then(function (res) {
                    var ok = res.ok && res.d.sent && res.d.sent[ch];
                    if (statusEl) statusEl.textContent = ok ? "Test sent (OK)" : "Send failed (channel not configured?)";
                    window.showDhToast("Test " + ch + ": " + (ok ? "sent" : "failed"), !ok);
                })
                .catch(function () {
                    if (statusEl) statusEl.textContent = "Network error.";
                    window.showDhToast("Network error", true);
                });
        }, { label: "Test Alert (" + ch + ")" });
    };

    window.loadPortfolioSnapshots = function () {
        var tbody = document.getElementById("snap-tbody");
        if (!tbody) return;
        fetch("/api/snapshots?limit=16", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
            .then(function (d) {
                var rows = d.snapshots || [];
                if (!rows.length) {
                    tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; padding:20px; color:var(--dh-text-muted);">No snapshot yet - click "Take a Snapshot". The first daily one is scheduled at 00:30 UTC.</td></tr>';
                    return;
                }
                var typeBadge = { daily: "dh-badge-listed", weekly: "dh-badge-amber", manual: "dh-badge-pending" };
                tbody.innerHTML = rows.map(function (it) {
                    var dt = (it.created_at || "").replace("T", " ").slice(0, 16);
                    var delta = it.delta
                        ? (it.delta.total_domains >= 0 ? "+" : "") + it.delta.total_domains + " dom. | " +
                          (it.delta.sales_revenue_total >= 0 ? "+" : "") + Math.round(it.delta.sales_revenue_total).toLocaleString("en-US") + " $"
                        : "-";
                    return "<tr>"
                        + '<td style="white-space:nowrap;">' + escapeHtml(dt) + "</td>"
                        + '<td><span class="dh-badge ' + (typeBadge[it.snapshot_type] || "dh-badge-pending") + '">' + escapeHtml(it.snapshot_type) + "</span></td>"
                        + "<td>" + it.total_domains + "</td>"
                        + "<td>" + it.active_domains + "</td>"
                        + "<td>" + formatUsd(it.total_invested) + "</td>"
                        + "<td>" + formatUsd(it.buy_now_total) + "</td>"
                        + "<td>" + formatUsd(it.annual_renewal_runrate) + "</td>"
                        + "<td>" + formatUsd(it.sales_revenue_total) + "</td>"
                        + "<td>" + it.health_score_pct + "%</td>"
                        + '<td style="font-size:11.5px; color:var(--dh-text-muted);">' + escapeHtml(delta) + "</td>"
                        + "</tr>";
                }).join("");
            })
            .catch(function (err) {
                tbody.innerHTML = '<tr><td colspan="10" style="text-align:center; padding:20px; color:#b91c1c;">Error: ' + escapeHtml(String(err)) + "</td></tr>";
            });
    };

    window.takePortfolioSnapshot = function () {
        _runAct("takeSnapshot", function () {
            return fetch("/api/snapshots", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({ type: "manual" })
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                if (res.ok) {
                    window.showDhToast("Portfolio snapshot saved (#" + res.d.snapshot.id + ")");
                    window.loadPortfolioSnapshots();
                } else {
                    window.showDhToast(res.d.error || "Snapshot failed", true);
                }
            })
            .catch(function () { window.showDhToast("Network error", true); });
        }, { label: "Take Portfolio Snapshot" });
    };

    window.previewWeeklyReport = function () {
        var box = document.getElementById("wr-preview-box");
        if (!box) return;
        box.style.display = "";
        box.innerHTML = '<div style="padding:14px; background:var(--dh-bg-subtle); border:1px solid var(--dh-border); border-radius:10px; font-size:12px; color:var(--dh-text-muted);">Loading report...</div>';
        fetch("/api/weekly_report/preview", { headers: { Accept: "application/json" } })
            .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("HTTP " + r.status)); })
            .then(function (d) {
                var rep = d.report || {};
                box.innerHTML = '<div style="border:1px solid var(--dh-border); border-radius:10px; overflow:hidden;">'
                    + '<div style="padding:8px 14px; background:var(--dh-bg-subtle); border-bottom:1px solid var(--dh-border); font-size:12px; font-weight:700;">Weekly report preview (not sent) - click "Send Weekly Report" to distribute it.</div>'
                    + '<pre style="margin:0; padding:14px; font-size:12px; line-height:1.55; white-space:pre-wrap; word-break:break-word; font-family:ui-monospace,SFMono-Regular,Consolas,monospace;">'
                    + escapeHtml(rep.text || "") + "</pre></div>";
            })
            .catch(function (err) {
                box.innerHTML = '<div style="padding:14px; color:#b91c1c; font-size:12px;">Error: ' + escapeHtml(String(err)) + "</div>";
            });
    };

    window.sendWeeklyReport = function () {
        if (!window.confirm("Distribute the weekly report on all enabled channels (Slack / Discord / E-mail)?")) return;
        _runAct("sendWeeklyReport", function () {
            return fetch("/api/weekly_report/send", {
            method: "POST",
            headers: { "Content-Type": "application/json", Accept: "application/json" },
            body: JSON.stringify({})
        })
            .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
            .then(function (res) {
                if (res.ok) {
                    var s = res.d.sent || {};
                    var parts = ["slack", "discord", "email"].map(function (c) { return c + " : " + (s[c] ? "OK" : "-"); });
                    window.showDhToast("Weekly report distributed - " + parts.join(" | "));
                    window.loadPortfolioSnapshots();
                } else {
                    window.showDhToast(res.d.error || "Failed to send the report", true);
                }
            })
            .catch(function () { window.showDhToast("Network error", true); });
        }, { label: "Send Weekly Report" });
    };

})();
