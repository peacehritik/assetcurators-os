(function () {
    "use strict";

    /**
     * Builds an SVG Sparkline curve from a numeric series sourced from portfolio.db
     */
    function buildSparklineSvg(points, strokeColor, fillId) {
        var clean = Array.isArray(points)
            ? points.map(function (v) { return Number(v) || 0; })
            : [];
        if (clean.length === 1) {
            clean = [clean[0], clean[0]];
        } else if (clean.length === 0) {
            clean = [0, 0];
        }

        var width = 240;
        var height = 38;
        var min = Math.min.apply(null, clean);
        var max = Math.max.apply(null, clean);
        var range = max - min || 1;
        var stepX = width / Math.max(1, clean.length - 1);

        var coords = clean.map(function (val, idx) {
            var x = Math.round(idx * stepX * 10) / 10;
            var y = Math.round((height - 6 - ((val - min) / range) * (height - 12)) * 10) / 10;
            return { x: x, y: y };
        });

        var pathD = "M " + coords[0].x + " " + coords[0].y;
        for (var i = 1; i < coords.length; i++) {
            var prev = coords[i - 1];
            var cur = coords[i];
            var midX = Math.round(((prev.x + cur.x) / 2) * 10) / 10;
            pathD += " C " + midX + " " + prev.y + ", " + midX + " " + cur.y + ", " + cur.x + " " + cur.y;
        }

        var areaD = pathD + " L " + width + " " + height + " L 0 " + height + " Z";
        var last = coords[coords.length - 1];

        return (
            '<svg viewBox="0 0 ' + width + " " + height + '" width="100%" height="38" preserveAspectRatio="none">' +
            "<defs>" +
            '<linearGradient id="' + fillId + '" x1="0%" y1="0%" x2="0%" y2="100%">' +
            '<stop offset="0%" stop-color="' + strokeColor + '" stop-opacity="0.28"/>' +
            '<stop offset="100%" stop-color="' + strokeColor + '" stop-opacity="0.0"/>' +
            "</linearGradient>" +
            "</defs>" +
            '<path d="' + areaD + '" fill="url(#' + fillId + ')"/>' +
            '<path d="' + pathD + '" fill="none" stroke="' + strokeColor + '" stroke-width="2.2" stroke-linecap="round"/>' +
            '<circle cx="' + last.x + '" cy="' + last.y + '" r="3.2" fill="' + strokeColor + '"/>' +
            "</svg>"
        );
    }

    /**
     * Splits a list of numbers into N compartments (buckets) to plot the actual distribution of portfolio.db
     */
    function buildBucketsFromValues(values, bucketCount) {
        var n = bucketCount || 7;
        if (!Array.isArray(values) || !values.length) {
            return [0, 0];
        }
        var out = [];
        var chunkSize = Math.max(1, Math.ceil(values.length / n));
        for (var i = 0; i < values.length; i += chunkSize) {
            var slice = values.slice(i, i + chunkSize);
            var sum = slice.reduce(function (acc, v) { return acc + (Number(v) || 0); }, 0);
            out.push(Math.round(sum / slice.length));
        }
        if (out.length === 1) {
            out.unshift(0);
        }
        return out;
    }

    /**
     * Initializes the 4 KPI Sparklines of the Dashboard exclusively from portfolio.db data
     */
    window.renderKpiSparklines = function (stats) {
        stats = stats || {};
        var domains = (window.DH_STATE && window.DH_STATE.domains) || [];
        var syncCounts = (window.DH_STATE && window.DH_STATE.syncCounts) || window.INITIAL_SYNC_COUNTS || {};

        var elDom = document.getElementById("sparkline-domains");
        var elVal = document.getElementById("sparkline-value");
        var elSale = document.getElementById("sparkline-forsale");
        var elViews = document.getElementById("sparkline-views");

        var totalDoms = Number(stats.totalDomains != null ? stats.totalDomains : domains.length) || 0;
        var activeDoms = Number(stats.forSaleCount != null ? stats.forSaleCount : domains.filter(function (d) { return d.status === "Actif"; }).length) || 0;

        // 1. Domains Curve: actual distribution by status / sync in portfolio.db
        if (elDom) {
            var domPoints = [
                Number(syncCounts.purelymail || 0),
                Number(syncCounts.sedo || 0),
                Number(syncCounts.afternic || 0),
                Number(syncCounts.atom || 0),
                Number(syncCounts.dynadot || 0),
                activeDoms,
                totalDoms
            ];
            elDom.innerHTML = buildSparklineSvg(domPoints, "#3b82f6", "gradSparkDom");
        }

        // 2. Value Curve: actual distribution of calibrated Buy Now prices in portfolio.db
        if (elVal) {
            var prices = domains
                .filter(function (d) { return Number(d.buy_now_price) > 0; })
                .map(function (d) { return Number(d.buy_now_price); })
                .sort(function (a, b) { return a - b; });
            elVal.innerHTML = buildSparklineSvg(buildBucketsFromValues(prices, 7), "#10b981", "gradSparkVal");
        }

        // 3. Syndication Curve: actual coverage of the 5 *_sync tables in portfolio.db
        if (elSale) {
            var salePoints = [
                Number(syncCounts.sedo || 0),
                Number(syncCounts.afternic || 0),
                Number(syncCounts.sellerhub || 0),
                Number(syncCounts.atom || 0),
                Number(syncCounts.dynadot || 0),
                activeDoms
            ];
            elSale.innerHTML = buildSparklineSvg(salePoints, "#8b5cf6", "gradSparkSale");
        }

        // 4. Views & Catch-All Curve: actual distribution of Afternic 30-day views in portfolio.db
        if (elViews) {
            var viewsList = domains.map(function (d) { return Number(d.views_30d) || 0; });
            var hasViews = viewsList.some(function (v) { return v > 0; });
            var viewPoints = hasViews
                ? buildBucketsFromValues(viewsList, 7)
                : [Number(syncCounts.purelymail || 0), activeDoms];
            elViews.innerHTML = buildSparklineSvg(viewPoints, "#f59e0b", "gradSparkViews");
        }
    };

    /**
     * Generates the "Marketplace Performance" chart from the 5 *_sync tables in portfolio.db
     */
    window.renderMarketplacePerformanceChart = function (syncCounts) {
        var box = document.getElementById("dh-marketplace-chart-box");
        var domains = (window.DH_STATE && window.DH_STATE.domains) || [];
        var activeDomains = domains.filter(function (d) { return (d.status || "Actif") === "Actif"; });
        var totalActive = activeDomains.length;

        var c = syncCounts || (window.DH_STATE && window.DH_STATE.syncCounts) || window.INITIAL_SYNC_COUNTS || {};
        var afCount = c.afternic != null ? Number(c.afternic) : activeDomains.filter(function (d) { return d.afternic_price != null; }).length;
        var atCount = c.atom != null ? Number(c.atom) : activeDomains.filter(function (d) { return d.atom_price != null; }).length;
        var dyCount = c.dynadot != null ? Number(c.dynadot) : activeDomains.filter(function (d) { return d.dynadot_price != null; }).length;
        var shCount = c.sellerhub != null ? Number(c.sellerhub) : activeDomains.filter(function (d) { return d.sellerhub_price != null; }).length;
        var seCount = c.sedo != null ? Number(c.sedo) : activeDomains.filter(function (d) { return d.sedo_price != null; }).length;
        // 6th marketplace: Unstoppable Domains (ud_sync) - same format as the other 5.
        var udCount = c.unstoppable != null ? Number(c.unstoppable) : activeDomains.filter(function (d) {
            return Number(d.unstoppable_price || 0) > 0 || Boolean(d.unstoppable_listed) ||
                String(d.marketplaces || "").toLowerCase().indexOf("unstoppable") !== -1;
        }).length;

        var setTxt = function (id, val) {
            var el = document.getElementById(id);
            if (el) el.textContent = val;
        };

        // Updates the legends of the Bento Grid and the cards of the Marketplaces tab
        setTxt("leg-afternic", afCount);
        setTxt("leg-atom", atCount);
        setTxt("leg-dynadot", dyCount);
        setTxt("leg-sellerhub", shCount);
        setTxt("leg-sedo", seCount);
        setTxt("leg-unstoppable", udCount);

        setTxt("mp-card-afternic-count", afCount + " listed");
        setTxt("mp-card-sellerhub-count", shCount + " listed");
        setTxt("mp-card-atom-count", atCount + " listed");
        setTxt("mp-card-sedo-count", seCount + " listed");
        setTxt("mp-card-dynadot-count", dyCount + " listed");
        setTxt("mp-card-unstoppable-count", udCount + " listed");

        if (!box) return;

        var modeEl = document.getElementById("dh-perf-metric");
        var metricMode = modeEl ? modeEl.value : "coverage";

        var items = [
            { name: "Afternic", table: "afternic_sync", color: "#10b981", count: afCount, priceField: "afternic_price" },
            { name: "Atom", table: "atom_sync", color: "#3b82f6", count: atCount, priceField: "atom_price" },
            { name: "Dynadot", table: "dynadot_sync", color: "#8b5cf6", count: dyCount, priceField: "dynadot_price" },
            { name: "Spaceship", table: "sellerhub_sync", color: "#f59e0b", count: shCount, priceField: "sellerhub_price" },
            { name: "Sedo", table: "sedo_sync", color: "#06b6d4", count: seCount, priceField: "sedo_price" },
            // Unstoppable Domains (ud_sync) - color #2563eb aligned with
            // the reg-unstoppable brand icon from _icons_inline.html.
            { name: "Unstoppable", table: "ud_sync", color: "#2563eb", count: udCount, priceField: "unstoppable_price" }
        ];

        if (metricMode === "pricing") {
            items.forEach(function (it) {
                var sum = 0;
                var cnt = 0;
                activeDomains.forEach(function (d) {
                    var p = Number(d[it.priceField]);
                    if (p > 0) {
                        sum += p;
                        cnt++;
                    }
                });
                it.metricValue = cnt ? Math.round(sum / cnt) : 0;
                it.displayLabel = it.metricValue ? "$" + it.metricValue.toLocaleString("en-US") : "$0";
            });
        } else {
            items.forEach(function (it) {
                it.metricValue = it.count;
                it.displayLabel = it.count + (totalActive ? " / " + totalActive : "");
            });
        }

        var w = 520;
        var h = 185;
        var padL = 44;
        var padR = 20;
        var padT = 22;
        var padB = 30;
        var plotW = w - padL - padR;
        var plotH = h - padT - padB;

        var maxVal = Math.max.apply(null, items.map(function (i) { return i.metricValue; }).concat([totalActive || 10, 1]));
        var yPos = function (v) {
            return Math.round((padT + plotH - (Math.min(v, maxVal) / maxVal) * plotH) * 10) / 10;
        };

        var svg = '<svg viewBox="0 0 ' + w + " " + h + '" width="100%" height="100%">';

        // Dynamic horizontal grid lines
        var stepTick = Math.max(1, Math.round(maxVal / 4));
        [0, stepTick, stepTick * 2, stepTick * 3, maxVal].forEach(function (tick) {
            var y = yPos(tick);
            svg += '<line x1="' + padL + '" y1="' + y + '" x2="' + (w - padR) + '" y2="' + y + '" stroke="#e2e8f0" stroke-dasharray="3 3" stroke-width="1"/>';
            svg += '<text x="' + (padL - 8) + '" y="' + (y + 4) + '" fill="#64748b" font-size="10" text-anchor="end">' + tick + "</text>";
        });

        // Reference line for the total of active domains in portfolio.db (coverage mode)
        if (metricMode === "coverage" && totalActive > 0) {
            var yTarget = yPos(totalActive);
            svg += '<line x1="' + padL + '" y1="' + yTarget + '" x2="' + (w - padR) + '" y2="' + yTarget + '" stroke="#0f172a" stroke-dasharray="4 2" stroke-width="1.2" opacity="0.4"/>';
        }

        var slotW = plotW / items.length;
        var barW = Math.min(46, Math.round(slotW * 0.52));

        items.forEach(function (it, idx) {
            var centerX = Math.round(padL + idx * slotW + slotW / 2);
            var barX = Math.round(centerX - barW / 2);
            var barY = yPos(it.metricValue);
            var barH = Math.max(2, padT + plotH - barY);

            svg += '<rect x="' + barX + '" y="' + barY + '" width="' + barW + '" height="' + barH + '" rx="6" fill="' + it.color + '" fill-opacity="0.88"/>';
            svg += '<text x="' + centerX + '" y="' + Math.max(12, barY - 6) + '" fill="#0f172a" font-size="10.5" font-weight="700" text-anchor="middle">' + it.displayLabel + "</text>";
            svg += '<text x="' + centerX + '" y="' + (h - 9) + '" fill="#475569" font-size="11" font-weight="600" text-anchor="middle">' + it.name + "</text>";
        });

        svg += "</svg>";
        box.innerHTML = svg;
    };
})();