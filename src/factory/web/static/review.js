/* Review page: Split / Unified toggle, expand/collapse all, and opening a collapsed file when it is linked to.
   Everything degrades gracefully: without JS the page shows the split view on wide screens and unified on phones. */
(function () {
  var rv = document.querySelector(".rv");
  if (!rv) return;
  var KEY = "factory.review.view";
  var tools = document.querySelector(".section .tools");

  function load() { try { return localStorage.getItem(KEY); } catch (e) { return null; } }
  function save(v) { try { localStorage.setItem(KEY, v); } catch (e) { /* storage unavailable: choice is per-visit */ } }

  function paint() {
    var v = rv.getAttribute("data-view");
    document.querySelectorAll("[data-view][aria-pressed]").forEach(function (b) {
      b.setAttribute("aria-pressed", String(b.getAttribute("data-view") === (v === "unified" ? "unified" : "split")));
    });
  }

  var stored = load();
  rv.setAttribute("data-view", stored === "unified" ? "unified" : "split");
  paint();

  if (tools) {
    tools.querySelectorAll("[hidden]").forEach(function (el) { el.removeAttribute("hidden"); });
    tools.addEventListener("click", function (ev) {
      var b = ev.target.closest("button");
      if (!b) return;
      var view = b.getAttribute("data-view"), ex = b.getAttribute("data-expand");
      if (view) { rv.setAttribute("data-view", view); save(view); paint(); }
      if (ex) rv.querySelectorAll("details.file").forEach(function (d) { d.open = ex === "all"; });
    });
  }

  function reveal() {
    var id = decodeURIComponent((location.hash || "").slice(1));
    var el = id && document.getElementById(id);
    if (el && el.tagName === "DETAILS") el.open = true;
  }
  window.addEventListener("hashchange", reveal);
  document.querySelectorAll(".files-nav a").forEach(function (a) {
    a.addEventListener("click", function () {
      var d = document.getElementById((a.getAttribute("href") || "").slice(1));
      if (d && d.tagName === "DETAILS") d.open = true;
    });
  });
  reveal();
})();
