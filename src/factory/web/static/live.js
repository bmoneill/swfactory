/* Live fragments: <div data-live-src="/path/fragment" data-live-every="4000"> is re-fetched on an interval and its
   innerHTML swapped in when it changed. Polling pauses in background tabs, never clobbers a focused form field or a
   text selection, keeps <details id=…> open state, and stops when the server answers with `X-Live-Done: 1`
   (nothing in progress any more) or the session has expired. */
(function () {
  function start(el) {
    var url = el.getAttribute("data-live-src");
    var every = parseInt(el.getAttribute("data-live-every") || "4000", 10);
    var busy = false, stopped = false, last = el.innerHTML.trim();
    function editing() {
      var a = document.activeElement;
      if (a && el.contains(a) && /^(INPUT|TEXTAREA|SELECT)$/.test(a.tagName)) return true;
      var s = window.getSelection && window.getSelection();
      return !!(s && !s.isCollapsed && el.contains(s.anchorNode));
    }
    function openIds() {
      var ids = [];
      el.querySelectorAll("details[id][open]").forEach(function (d) { ids.push(d.id); });
      return ids;
    }
    async function tick() {
      if (stopped || busy || document.hidden || editing()) return;
      busy = true;
      try {
        var r = await fetch(url, { credentials: "same-origin", headers: { "X-Requested-With": "live" } });
        if (r.redirected && /\/login/.test(r.url)) { stopped = true; return; }
        if (r.ok) {
          var html = (await r.text()).trim();
          if (html !== last && !editing()) {
            var open = openIds();
            el.innerHTML = html; last = html;
            open.forEach(function (id) { var d = document.getElementById(id); if (d) d.open = true; });
            el.dispatchEvent(new CustomEvent("live:update", { bubbles: true }));
          }
          if (r.headers.get("X-Live-Done") === "1") stopped = true;
        }
      } catch (e) { /* offline or restarting: try again next tick */ }
      finally { busy = false; }
    }
    setInterval(tick, every);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) tick(); });
  }
  document.querySelectorAll("[data-live-src]").forEach(start);
})();
