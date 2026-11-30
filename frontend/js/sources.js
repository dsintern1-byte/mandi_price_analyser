/* "Data sources & freshness" panel: availability, last successful fetch, failed requests, freshness. */
(function (global) {
  "use strict";
  var M = (global.Mandi = global.Mandi || {});
  var U = M.utils, A = M.api, P = M.panels, $ = U.$, el = U.el;

  var HEALTH = { ok: "Working", degraded: "Partly failing", down: "Failing", no_data: "No data returned",
                 not_configured: "Not configured", off: "Off", never_run: "Not run yet" };
  var CELL = { ok: "OK", failed: "Failed", empty: "No data", skipped: "Skipped", never_run: "Not run" };
  var ROLE = { primary: "Primary", additional: "Additional", verification: "Verification" };
  var OVERALL = { healthy: "Healthy", degraded: "Degraded", down: "Using stored data" };
  var FRESH = { fresh: "Fresh", delayed: "Delayed", stale: "Stale", never: "No successful fetch" };

  function st(cls, text) { return el("span", { class: "st " + cls, text: text }); }
  function td(content, cls) {
    return el("td", { class: cls || null }, [typeof content === "string" ? document.createTextNode(content) : content]);
  }

  function SourcesPanel(root) {
    var p = P.Panel(root), load = A.createLoader(), data = null;

    function render() {
      p.clear();
      var badge = $("#srcOverall"), msg = $("#srcMsg");
      if (!data) { badge.textContent = "…"; badge.className = "badge"; msg.textContent = ""; return; }
      badge.textContent = OVERALL[data.overall] || data.overall;
      badge.className = "badge " + data.overall;
      msg.textContent = data.message || "";

      var body = $("#srcBody");
      body.replaceChildren.apply(body, data.sources.map(function (s) {
        var health = st(s.health, HEALTH[s.health] || s.health);
        var statusCell = el("td", null, [health]);
        if (s.note && !s.configured) statusCell.appendChild(el("small", { class: "muted", text: " " + s.note }));
        else if (s.last_error && (s.health === "down" || s.health === "degraded")) {
          statusCell.appendChild(el("div", { class: "muted small", text: s.last_error.slice(0, 140) }));
        }
        if (s.site_reachable !== undefined) {
          statusCell.appendChild(el("div", { class: "muted small",
            text: "enam.gov.in " + (s.site_reachable ? "reachable" : "not reachable") + (s.site_detail ? " (" + s.site_detail + ")" : "") }));
        }
        var fresh = s.configured && s.last_success_at ? st(s.freshness === "fresh" ? "ok" : s.freshness === "delayed" ? "degraded" : "down", FRESH[s.freshness] || s.freshness) : el("span", { class: "muted", text: "—" });
        return el("tr", null, [
          td(s.label), td(ROLE[s.role] || s.role), statusCell,
          td(s.last_success_at ? U.relTime(s.last_success_at) + " (" + U.fmtDateTime(s.last_success_at) + ")" : "never"),
          td(s.latest_price_date ? U.fmtDate(s.latest_price_date) + (s.data_age_days > 0 ? " · " + s.data_age_days + " d old" : "") : "—", "num"),
          td(s.requests_24h ? s.failed_requests_24h + " of " + s.requests_24h : "0", "num" + (s.failed_requests_24h ? " neg" : "")),
          td(U.fmtNum(s.records_total), "num"), el("td", null, [fresh]),
        ]);
      }));

      var head = $("#srcCovHead"), cbody = $("#srcCovBody");
      head.replaceChildren(el("tr", null, [el("th", { text: "Source" })].concat(
        data.commodities.map(function (c) { return el("th", { text: c.label }); }))));
      var priced = data.sources.filter(function (s) { return s.role !== "verification"; });
      cbody.replaceChildren.apply(cbody, priced.map(function (s) {
        return el("tr", null, [td(s.label)].concat(data.commodities.map(function (c) {
          var cell = s.commodities[c.name], kids = [st(cell.status === "ok" ? "ok" : cell.status === "failed" ? "failed" : "off", CELL[cell.status] || cell.status)];
          if (cell.latest_price_date) kids.push(el("small", { text: "latest " + U.fmtDate(cell.latest_price_date) + " · " + U.fmtNum(cell.records) + " rec" }));
          else if (cell.last_error) kids.push(el("small", { text: cell.last_error.slice(0, 60) }));
          return el("td", { class: "cov-cell" }, kids);
        })));
      }));

      var f = data.fallback;
      $("#srcFallback").replaceChildren(
        el("strong", { text: "Fallback: " + f.name + " — " }),
        document.createTextNode(U.fmtNum(f.records) + " records" +
          (f.latest_price_date ? ", latest price date " + U.fmtDate(f.latest_price_date) + (f.data_age_days > 0 ? " (" + f.data_age_days + " d old)" : "") : "") +
          (f.untracked_records ? ", " + U.fmtNum(f.untracked_records) + " from before source tracking" : "") + ". "),
        el("span", { class: f.serving_from_history ? "neg" : "muted",
                     text: f.serving_from_history ? "Currently serving stored history because live sources are failing or behind. " : "" }),
        el("span", { class: "muted", text: f.note }));

      var vbox = $("#srcVerify"), ver = (data.verification || [])[0];
      var enam = data.sources.filter(function (s) { return s.role === "verification"; })[0];
      if (ver && enam) {
        var checked = ver.rows.filter(function (r) { return r.compared !== null; });
        vbox.hidden = false;
        if (!checked.length) {
          vbox.replaceChildren(el("strong", { text: enam.label + ": " }),
            document.createTextNode(enam.configured ? "no comparison has run yet." : (enam.note || "not active.")));
        } else {
          var c = checked.reduce(function (a, r) { a.n += r.compared; a.m += r.matched; a.d += r.discrepancies; return a; }, { n: 0, m: 0, d: 0 });
          vbox.replaceChildren(el("strong", { text: enam.label + ": " }),
            document.createTextNode(c.m + " of " + c.n + " matching market-days agree within tolerance; " + c.d + " differ." +
              (checked.some(function (r) { return r.sample; }) ? " e.g. " + checked.filter(function (r) { return r.sample; })[0].sample.split("; ")[0] : "")));
        }
      } else { vbox.hidden = true; }
    }

    async function refresh() {
      p.loading(true);
      try {
        data = await load(function (signal) { return A.get("/api/sources", {}, { signal: signal }); });
        render(); p.loading(false);
      } catch (e) {
        if (e.stale) return;
        p.loading(false); data = null; render(); p.error(e.message, refresh);
      }
    }
    return { load: refresh, render: render, root: root };
  }

  M.sources = { SourcesPanel: SourcesPanel };
})(window);
