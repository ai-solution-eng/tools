(function () {
  "use strict";

  var KEY_STORAGE = "mb-api-key";

  function getKey() {
    try { return sessionStorage.getItem(KEY_STORAGE) || ""; } catch (e) { return ""; }
  }

  function setKey(k) {
    try { sessionStorage.setItem(KEY_STORAGE, k); } catch (e) { /* private mode */ }
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  // fetch wrapper: attaches X-API-Key, prompts once on 401, retries once
  function api(path, opts) {
    opts = opts || {};
    opts.headers = Object.assign({ "X-API-Key": getKey() }, opts.headers || {});
    if (opts.body && !opts.headers["Content-Type"]) opts.headers["Content-Type"] = "application/json";
    return fetch(path, opts).then(function (resp) {
      if (resp.status === 401) {
        return promptForKey().then(function (k) {
          if (!k) throw new Error("API key required");
          setKey(k);
          opts.headers["X-API-Key"] = k;
          return fetch(path, opts).then(function (r2) { return finish(r2, path); });
        });
      }
      return finish(resp, path);
    });
  }

  function finish(resp, path) {
    return resp.text().then(function (text) {
      var data = null;
      try { data = text ? JSON.parse(text) : null; } catch (e) { data = { raw: text }; }
      if (!resp.ok) {
        var detail = data && (data.detail || data.error) ? (data.detail || data.error) : resp.status + " " + resp.statusText;
        var err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
        err.status = resp.status;
        err.data = data;
        throw err;
      }
      return data;
    });
  }

  function promptForKey() {
    return new Promise(function (resolve) {
      var existing = document.getElementById("mb-key-overlay");
      if (existing) existing.remove();
      var wrap = document.createElement("div");
      wrap.id = "mb-key-overlay";
      wrap.style.cssText = "position:fixed;inset:0;background:rgba(1,4,9,.82);display:flex;align-items:center;justify-content:center;z-index:99;";
      wrap.innerHTML =
        '<div class="panel" style="max-width:440px;width:92%">' +
        "<h1 style=margin-top:0>API key required</h1>" +
        '<p class="sub">Benchmark pages are gated by the deployment\'s API key ' +
        "(the value in the chart's Secret). The key stays in this tab only.</p>" +
        '<input id="mb-key-input" type="password" placeholder="X-API-Key" autocomplete="off" autofocus>' +
        '<div style="display:flex;gap:8px;margin-top:14px">' +
        '<button id="mb-key-save">Unlock</button>' +
        '<button id="mb-key-cancel" class="secondary">Cancel</button>' +
        "</div></div>";
      document.body.appendChild(wrap);
      var input = wrap.querySelector("#mb-key-input");
      input.focus();
      function submit() {
        var v = input.value.trim();
        wrap.remove();
        resolve(v);
      }
      wrap.querySelector("#mb-key-save").addEventListener("click", submit);
      wrap.querySelector("#mb-key-cancel").addEventListener("click", function () { wrap.remove(); resolve(""); });
      input.addEventListener("keydown", function (e) { if (e.key === "Enter") submit(); });
    });
  }

  var LOGO_SVG_ATTRS = 'xmlns="http://www.w3.org/2000/svg" width="40" height="27" viewBox="0 0 432 288" style="flex-shrink:0"';

  function header(active) {
    var links = [
      ["/", "Memory estimator"],
      ["/benchmark/chat", "Chat benchmark"],
      ["/benchmark/endpoint", "Endpoint benchmark"],
      ["/results", "Results"],
    ];
    var nav = links
      .map(function (l) {
        return '<a href="' + l[0] + '"' + (l[0] === active ? ' class="active"' : "") + ">" + l[1] + "</a>";
      })
      .join("");
    var logo = document.getElementById("hpe-logo-template").innerHTML.replace("<svg ", "<svg " + LOGO_SVG_ATTRS + " ");
    var el = document.createElement("header");
    el.className = "hpe-header";
    el.innerHTML =
      '<div class="hpe-header-left" style="display:flex;align-items:center;gap:14px">' +
      '<div style="width:40px;flex-shrink:0">' + logo + "</div>" +
      '<div class="hpe-brand">' +
      '<div class="hpe-brand-name">Hewlett Packard Enterprise</div>' +
      '<div class="hpe-brand-title">Model <b>Benchmarker</b></div>' +
      "</div></div>" +
      "<nav>" + nav + "</nav>" +
      '<div class="theme-seg" role="group" aria-label="Theme">' +
      '<button type="button" data-theme-btn="auto">Auto</button>' +
      '<button type="button" data-theme-btn="light">Light</button>' +
      '<button type="button" data-theme-btn="dark">Dark</button>' +
      "</div>" +
      '<span class="chip" id="mb-status-chip" style="margin-left:12px">checking…</span>';
    document.body.insertBefore(el, document.body.firstChild);
    // The pre-paint resolver in each page already set data-theme; this marks the
    // active segment and wires the three buttons. Auto follows the OS live in CSS.
    var saved = "auto";
    try { saved = localStorage.getItem(THEME_KEY) || "auto"; } catch (e) {}
    applyTheme(saved);
    var themeBtns = document.querySelectorAll("[data-theme-btn]");
    for (var i = 0; i < themeBtns.length; i++) {
      themeBtns[i].addEventListener("click", function () {
        applyTheme(this.getAttribute("data-theme-btn"));
      });
    }
    fetch("/api/status")
      .then(function (r) { return r.json(); })
      .then(function (s) {
        var chip = document.getElementById("mb-status-chip");
        if (!chip) return;
        var bits = ["v" + s.version];
        bits.push(s.auth_required ? "key-gated" : "auth open");
        if (s.telemetry) bits.push("GPU telemetry on");
        chip.textContent = bits.join(" · ");
        chip.title = JSON.stringify(s, null, 2);
      })
      .catch(function () {
        var chip = document.getElementById("mb-status-chip");
        if (chip) chip.textContent = "status unavailable";
      });
  }

  // Three-state theme: Auto (the default) follows the OS, Light/Dark pin. The key
  // is the app's existing 'theme', so a Light/Dark choice saved by the old toggle
  // still wins — nothing is migrated or cleared.
  var THEME_KEY = "theme";

  function applyTheme(t) {
    if (t !== "light" && t !== "dark") t = "auto";
    document.documentElement.setAttribute("data-theme", t);
    try { localStorage.setItem(THEME_KEY, t); } catch (e) { /* private mode */ }
    var btns = document.querySelectorAll("[data-theme-btn]");
    for (var i = 0; i < btns.length; i++) {
      var on = btns[i].getAttribute("data-theme-btn") === t;
      btns[i].classList.toggle("on", on);
      btns[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
  }

  // In Auto the palette follows the OS without JS; re-mark the control when the OS
  // flips so it stays truthful if anything else rewrote the attribute.
  try {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
      if (document.documentElement.getAttribute("data-theme") !== "auto") return;
      applyTheme("auto");
    });
  } catch (e) { /* very old browser: the media query still themes the page */ }

  // --- time formatting (the server stores UTC; humans read local time) -----
  function pad2(n) { return (n < 10 ? "0" : "") + n; }

  function tzShort(d) {
    try {
      var parts = new Intl.DateTimeFormat(undefined, { timeZoneName: "short" }).formatToParts(d);
      for (var i = 0; i < parts.length; i++) if (parts[i].type === "timeZoneName") return parts[i].value;
    } catch (e) { /* older browser: no zone label */ }
    return "";
  }

  function utcOffset(d) {
    var mins = -d.getTimezoneOffset();
    var sign = mins < 0 ? "-" : "+";
    mins = Math.abs(mins);
    return "UTC" + sign + pad2(Math.floor(mins / 60)) + ":" + pad2(mins % 60);
  }

  // "2026-12-13 02:00 EST (UTC-05:00)" -- the viewer's clock, zone named
  function fmtLocal(d, withSeconds) {
    var t = d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " +
      pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + (withSeconds ? ":" + pad2(d.getSeconds()) : "");
    var zone = tzShort(d);
    return t + (zone ? " " + zone : "") + " (" + utcOffset(d) + ")";
  }

  // "2026-12-13 07:00 UTC" -- what the API/records carry, no guesswork
  function fmtUtc(d, withSeconds) {
    return d.toISOString().slice(0, withSeconds ? 19 : 16).replace("T", " ") + " UTC";
  }

  // an ISO-8601 server timestamp -> "local = UTC" (both, so a shared link is
  // readable from a machine in another timezone)
  function fmtWhen(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    if (isNaN(d.getTime())) return String(iso);
    return fmtLocal(d) + " = " + fmtUtc(d);
  }

  // "2 h 05 m" / "3 d 4 h" -- coarse on purpose: a countdown, not a clock
  function fmtDelta(ms) {
    var s = Math.max(0, Math.round(ms / 1000));
    var days = Math.floor(s / 86400);
    s -= days * 86400;
    var hours = Math.floor(s / 3600);
    s -= hours * 3600;
    var mins = Math.floor(s / 60);
    s -= mins * 60;
    if (days) return days + " d " + hours + " h";
    if (hours) return hours + " h " + pad2(mins) + " m";
    if (mins) return mins + " m " + pad2(s) + " s";
    return s + " s";
  }

  function fmtBytes(n) {
    if (n == null) return "-";
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(1) + " KiB";
    return (n / 1048576).toFixed(2) + " MiB";
  }

  function fmtNum(n, digits) {
    if (n == null || isNaN(n)) return "-";
    return Number(n).toLocaleString(undefined, { maximumFractionDigits: digits == null ? 1 : digits });
  }

  // artifact download: header-authenticated fetch -> blob save (the key never
  // appears in a URL, so it cannot leak into access logs or Referer headers)
  function downloadArtifact(runId, name) {
    return api("/api/runs/" + encodeURIComponent(runId) + "/artifacts/" + encodeURIComponent(name))
      .then(function () {
        // api() returns parsed JSON; re-fetch raw for the blob
        return fetch("/api/runs/" + encodeURIComponent(runId) + "/artifacts/" + encodeURIComponent(name), {
          headers: { "X-API-Key": getKey() },
        });
      })
      .then(function (resp) {
        if (!resp.ok) throw new Error("download failed (" + resp.status + ")");
        return resp.blob();
      })
      .then(function (blob) {
        var url = URL.createObjectURL(blob);
        var a = document.createElement("a");
        a.href = url;
        a.download = name;
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(function () { URL.revokeObjectURL(url); }, 5000);
      });
  }

  // Searchable combobox (ModelDownloader-style): input + toggle + menu of
  // matches; free text ALWAYS wins -- an unmatched term just stays typed.
  // opts.emptyText (string or function) replaces the target-centric empty
  // message; the returned handle lets a caller refresh an open menu in place
  // after suggestions arrive asynchronously (e.g. the chat page's model list).
  function combobox(inputId, getSuggestions, renderMeta, opts) {
    var input = document.getElementById(inputId);
    if (!input) return;
    opts = opts || {};
    var wrap = input.closest(".combo");
    if (!wrap) return;
    var menu = wrap.querySelector(".combo-menu");
    var toggle = wrap.querySelector(".combo-toggle");
    if (!menu || !toggle) return;

    function show(q) {
      var items = getSuggestions() || [];
      var ql = (q || "").toLowerCase();
      var matches = items
        .filter(function (t) {
          return t.url.toLowerCase().indexOf(ql) >= 0 || t.name.toLowerCase().indexOf(ql) >= 0;
        })
        .slice(0, 50);
      menu.innerHTML = "";
      if (!matches.length) {
        var empty = document.createElement("div");
        empty.className = "combo-empty";
        var emptyText = opts.emptyText;
        if (typeof emptyText === "function") emptyText = emptyText();
        empty.textContent = emptyText || "No suggested targets match \u2014 you can still type any URL manually.";
        menu.appendChild(empty);
      } else {
        matches.forEach(function (t) {
          var item = document.createElement("button");
          item.type = "button";
          item.className = "combo-item";
          item.innerHTML = '<span class="combo-item-id">' + esc(t.name) + "</span>" +
            // a model id is both fields: print it once, not twice
            (t.name === t.url ? "" : '<span class="combo-item-name">' + esc(t.url) + "</span>");
          item.addEventListener("click", function () {
            input.value = t.url;
            hideMenu();
            if (renderMeta) renderMeta(t);
          });
          menu.appendChild(item);
        });
      }
      menu.hidden = false;
    }

    toggle.addEventListener("click", function () {
      if (menu.hidden) show(input.value);
      else menu.hidden = true;
    });
    // Keep the OPEN menu pinned to the input while the page scrolls: fixed
    // positioning detaches it from the scrolling flow, and a scroll/resize
    // re-anchor (rAF-throttled) moves it with the input. The menu also never
    // auto-closes on scroll -- it follows instead.
    var anchorRAF = 0;
    function anchorMenu() {
      if (menu.hidden) return;
      var r = input.getBoundingClientRect();
      if (r.width === 0) { menu.hidden = true; return; }
      menu.style.position = "fixed";
      menu.style.left = r.left + "px";
      menu.style.width = r.width + "px";
      menu.style.right = "auto";
      var mh = menu.scrollHeight || 260;
      var below = window.innerHeight - r.bottom - 6;
      var above = r.top - 6;
      if (below >= Math.min(mh, 120) || below >= above) {
        menu.style.top = r.bottom + 4 + "px";
        menu.style.bottom = "auto";
        menu.style.maxHeight = Math.max(below - 4, 120) + "px";
      } else {
        menu.style.bottom = window.innerHeight - r.top + 4 + "px";
        menu.style.top = "auto";
        menu.style.maxHeight = Math.max(above - 4, 120) + "px";
      }
    }
    function requestAnchor() {
      if (anchorRAF) return;
      anchorRAF = requestAnimationFrame(function () { anchorRAF = 0; anchorMenu(); });
    }
    window.addEventListener("scroll", requestAnchor, true);   // capture: inner scrollers too
    window.addEventListener("resize", requestAnchor);
    input.addEventListener("input", function () { show(input.value); });
    input.addEventListener("focus", function () { show(input.value); });
    input.addEventListener("keydown", function (e) {
      if (e.key === "Escape" || e.key === "Enter") hideMenu();
    });
    document.addEventListener("click", function (e) {
      if (!e.target.closest(".combo")) hideMenu();
    });
    function hideMenu() {
      menu.hidden = true;
      menu.style.position = menu.style.left = menu.style.top = menu.style.bottom = "";
      menu.style.width = menu.style.maxHeight = menu.style.right = "";
    }
    return {
      show: function () { show(input.value); },
      // re-render only when open: an async suggestion fetch must not pop the
      // menu open (or steal focus) after the user closed it
      refresh: function () { if (!menu.hidden) show(input.value); },
      hide: hideMenu,
    };
  }

  // --- optional scheduled start (both launcher pages) -----------------------
  // Sharing a backend with another team is a WHEN problem: the box may be
  // saturated now and quiet at 02:00. Checking the box reveals a
  // datetime-local input -- always the BROWSER's local time -- plus a live
  // hint that prints the current time next to the instant the server will
  // store, so "did I mean 02:00 my time or the cluster's?" is answerable at a
  // glance. The launcher sends scheduled_at as ISO-8601 UTC (toISOString),
  // which is exactly what POST /api/runs validates.
  function scheduleField(opts) {
    opts = opts || {};
    var toggle = document.getElementById(opts.toggle);
    var row = document.getElementById(opts.row);
    var input = document.getElementById(opts.input);
    var hint = document.getElementById(opts.hint);
    if (!toggle || !row || !input || !hint) return null;
    var timer = 0;

    // the value datetime-local reads back: "YYYY-MM-DDTHH:MM" in LOCAL time
    function localInput(d) {
      return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) +
        "T" + pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    }

    // a date-time WITHOUT an offset parses as the browser's local time
    function picked() {
      var v = String(input.value || "").trim();
      if (!v) return null;
      var d = new Date(v);
      return isNaN(d.getTime()) ? null : d;
    }

    // The hint is built ONCE as three nodes: the per-second clock (decorative,
    // never announced), a role="status" line updated ONLY when the picked
    // instant changes (so a screen reader speaks it once, not every second),
    // and the static caveat. Rebuilding the whole block each tick inside an
    // aria-live region would re-announce several sentences per second.
    var elClock = null;
    var elStart = null;
    var startLine = "";

    function buildHint() {
      hint.innerHTML = "";
      elClock = document.createElement("div");
      elStart = document.createElement("div");
      elStart.setAttribute("role", "status");
      var elNote = document.createElement("div");
      elNote.innerHTML = "The run is queued now and starts by itself at that time. Scheduled runs live " +
        "in this app pod, so an app restart before the start time marks the run interrupted; if the " +
        "target is still busy then, the run waits briefly for a free slot before giving up (the " +
        "reason lands in its log).";
      hint.appendChild(elClock);
      hint.appendChild(elStart);
      hint.appendChild(elNote);
    }

    function setStartLine(html) {
      if (html === startLine) return;
      startLine = html;
      elStart.innerHTML = html;
    }

    function renderHint() {
      if (!toggle.checked) return;
      if (!elClock) buildHint();
      var now = new Date();
      var d = picked();
      var countdown = "";
      if (d && d.getTime() > now.getTime()) {
        countdown = " - starts in <b>" + esc(fmtDelta(d.getTime() - now.getTime())) + "</b>";
      }
      elClock.innerHTML = "Your local time now: <b>" + esc(fmtLocal(now, true)) + "</b> = " +
        esc(fmtUtc(now, true)) + countdown + ".";
      if (!d) {
        setStartLine("Pick the date and time to start; minutes are enough, up to 30 days ahead.");
      } else if (d.getTime() <= now.getTime()) {
        setStartLine('<span class="sched-warn">That time has already passed - pick a future date and time.</span>');
      } else {
        setStartLine("Starts " + esc(fmtLocal(d)) + " = " + esc(fmtUtc(d)) + ".");
      }
    }

    function tick() {
      if (!toggle.checked) { timer = 0; return; }
      renderHint();
      timer = setTimeout(tick, 1000);
    }

    function setEnabled(on) {
      row.style.display = on ? "" : "none";
      if (on) {
        // prefill one hour ahead: the picker then opens with a usable value
        // instead of an empty box the user has to build from scratch
        if (!picked()) input.value = localInput(new Date(Date.now() + 3600000));
        renderHint();
        if (!timer) tick();
        try { input.focus(); } catch (e) { /* no focus in some embeds */ }
      } else if (timer) {
        clearTimeout(timer);
        timer = 0;
      }
    }

    function reset() {
      toggle.checked = false;
      setEnabled(false);
    }

    toggle.addEventListener("change", function () { setEnabled(toggle.checked); });
    input.addEventListener("input", renderHint);
    input.addEventListener("change", renderHint);
    setEnabled(toggle.checked); // bfcache restore / reload with the box checked

    return {
      enabled: function () { return !!toggle.checked; },
      // "" when the schedule is usable (or off): the launcher blocks on it
      error: function () {
        if (!toggle.checked) return "";
        var d = picked();
        if (!d) return "pick the date and time to start the benchmark";
        if (d.getTime() <= Date.now()) return "that start time has already passed - pick a future time";
        return "";
      },
      // ISO-8601 UTC for POST /api/runs; "" when scheduling is off
      payload: function () {
        if (!toggle.checked) return "";
        var d = picked();
        return d ? d.toISOString() : "";
      },
      // human summary for the launch confirmation ("scheduled ... for <this>")
      summary: function () {
        var d = picked();
        return d ? fmtLocal(d) + " = " + fmtUtc(d) : "";
      },
      reset: reset,
      refresh: renderHint,
    };
  }

  // Status -> badge class for this file's strips. The pages keep a one-line
  // copy each (a stale cached shared.js must not brick a launcher), so a NEW
  // status has to be added here AND in results.html + both launcher pages:
  // "scheduled" is pending (amber), not a failure (red).
  function statusClass(s) {
    if (s === "success") return "ok";
    if (s === "running") return "run";
    if (s === "scheduled") return "warn";
    if (s === "cancelled" || s === "interrupted") return "idle";
    return "bad";
  }

  function statusBadge(s) {
    return '<span class="badge ' + statusClass(s) + '">' + esc(s) + "</span>";
  }

  // Recent-runs restore: the run panel was tab-local, so leaving the page
  // "lost" a running benchmark. This re-attaches: lists the latest runs and
  // offers Open (loads it into the run panel + resumes polling) / Cancel.
  // Gated endpoint: without the key the section silently stays hidden.
  function recentRuns(listEl, onOpen) {
    var box = document.getElementById(listEl);
    if (!box) return;
    api("/api/runs")
      .then(function (d) {
        var runs = (d.runs || []).slice(0, 6);
        if (!runs.length) return;
        var badge = statusBadge;
        var rows = runs
          .map(function (r) {
            return (
              '<tr><td class="mono">' + esc(r.run_id.slice(0, 19)) + "</td>" +
              "<td>" + esc(r.kind) + "</td>" +
              '<td class="mono" style="max-width:280px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(r.target_url) + "</td>" +
              "<td>" + badge(r.status) + "</td>" +
              '<td><a href="#" data-open="' + esc(r.run_id) + '">open</a></td></tr>'
            );
          })
          .join("");
        box.innerHTML =
          '<div class="panel"><h2 style="margin-top:0">Recent runs</h2>' +
          '<table><thead><tr><th>Run</th><th>Kind</th><th>Target</th><th>Status</th><th></th></tr></thead>' +
          "<tbody>" + rows + "</tbody></table></div>";
        box.querySelectorAll("a[data-open]").forEach(function (a) {
          a.addEventListener("click", function (ev) {
            ev.preventDefault();
            onOpen(a.getAttribute("data-open"));
          });
        });
      })
      .catch(function () {
        /* no key (or none yet): keep the section hidden */
      });
  }

    // Public recent-results strip for the memory page: keyless (the runs read path
  // is public), last 5 runs, deep-links into the /results detail views.
  function recentResults(listEl, max) {
    var box = document.getElementById(listEl);
    if (!box) return;
    fetch("/api/results")
      .then(function (r) { return r.ok ? r.json() : Promise.reject(new Error("unavailable")); })
      .then(function (d) {
        var runs = (d.runs || []).slice(0, max || 5);
        if (!runs.length) { box.innerHTML = ""; return; }
        var badge = statusBadge;
        var rows = runs
          .map(function (r) {
            // a run that never started has no start time: show when it WILL
            // start, marked so it is never read as a real start time
            var iso = r.started_utc || r.scheduled_for || "";
            var when = (r.started_utc ? "" : "\u23F0 ") + iso.replace("T", " ").slice(0, 16);
            return (
              '<tr><td>' + esc(r.kind) + "</td>" +
              '<td class="mono" style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">' + esc(r.target_url) + "</td>" +
              "<td>" + badge(r.status) + "</td>" +
              '<td class="muted">' + esc(when) + "</td>" +
              '<td><a href="/results?run=' + encodeURIComponent(r.run_id) + '">open</a></td></tr>'
            );
          })
          .join("");
        box.innerHTML =
          '<div class="panel"><h2 style="margin-top:0">Recent results</h2>' +
          '<table><thead><tr><th>Kind</th><th>Target</th><th>Status</th><th>Started / planned</th><th></th></tr></thead>' +
          "<tbody>" + rows + "</tbody></table>" +
          '<p style="margin:8px 0 0"><a href="/results">All results \u2192</a></p></div>';
      })
      .catch(function () { box.innerHTML = ""; });
  }

  // --- run-log view state ------------------------------------------------------
  // renderRun() replaces the panel's innerHTML on every 3s poll, which snaps
  // the log back to the top and re-opens a collapsed <details>. MB.logView
  // captures that state BEFORE the swap and .apply() restores it AFTER; while
  // the viewer is parked at the bottom it stays pinned there (log-follower).
  function logView(runBoxId) {
    var box = document.getElementById(runBoxId);
    var det = box ? box.querySelector("details") : null;
    var pre = box ? box.querySelector("pre.log") : null;
    return {
      open: det ? det.open : true,
      expanded: !!(det && det.classList.contains("log-full")),
      atBottom: pre ? pre.scrollHeight - pre.scrollTop - pre.clientHeight < 8 : true,
      top: pre ? pre.scrollTop : 0,
      apply: function () {
        var b = document.getElementById(runBoxId);
        var d = b ? b.querySelector("details") : null;
        var p = b ? b.querySelector("pre.log") : null;
        if (d) { d.open = this.open; d.classList.toggle("log-full", this.expanded); }
        if (p) p.scrollTop = this.atBottom ? p.scrollHeight : this.top;
      },
    };
  }

  function setLogFull(runBoxId, on) {
    var box = document.getElementById(runBoxId);
    var det = box ? box.querySelector("details") : null;
    if (!det) return;
    det.classList.toggle("log-full", !!on);
    var btn = det.querySelector(".log-fs");
    if (btn) btn.textContent = on ? "\u2715 exit full screen" : "\u26F6 full screen";
  }

  // one-time wiring per page: delegated click on the full-screen button (the
  // click must not toggle the surrounding <summary>) + Escape exits.
  function wireLogFullscreen(runBoxId) {
    document.addEventListener("click", function (ev) {
      var btn = ev.target.closest("#" + runBoxId + " .log-fs");
      if (!btn) return;
      ev.preventDefault();
      ev.stopPropagation();
      var det = btn.closest("details");
      setLogFull(runBoxId, !det.classList.contains("log-full"));
    });
    document.addEventListener("keydown", function (ev) {
      if (ev.key !== "Escape") return;
      var det = document.querySelector("#" + runBoxId + " details.log-full");
      if (det) setLogFull(runBoxId, false);
    });
  }

  window.MB = { recentRuns: recentRuns, recentResults: recentResults,
    combobox: combobox,
    scheduleField: scheduleField,
    api: api, esc: esc, header: header, getKey: getKey, setKey: setKey,
    fmtBytes: fmtBytes, fmtNum: fmtNum, downloadArtifact: downloadArtifact, applyTheme: applyTheme,
    fmtLocal: fmtLocal, fmtUtc: fmtUtc, fmtWhen: fmtWhen, fmtDelta: fmtDelta,
    statusClass: statusClass, statusBadge: statusBadge,
    logView: logView, setLogFull: setLogFull, wireLogFullscreen: wireLogFullscreen,
  };
})();
