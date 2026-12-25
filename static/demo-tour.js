/* Guided tour for the public live demo: an on-screen pointer glides to each part of the
   viewer and explains it. It only points and highlights; it never clicks for the visitor.
   It starts every time the demo opens. Any click, key press or scroll by the visitor stops it,
   and "Show me around" replays it. People who ask for reduced motion get the same tour without the glide. */
(function () {
  "use strict";
  var STEPS = [
    {sel: "#flight-dates-toggle", text: "Pick a capture date to see the flights from that day."},
    {sel: ".viewer-route-start", text: "Each route is one drone flight. Click it to see the path and open its video."},
    {sel: "#viewer-utility-toggle", text: "Turn the underground utility lines on or off."},
    {sel: "#compare-toggle", text: "Compare two capture dates side by side."},
    {sel: "#flight-library-toggle", text: "Open the Flight Library to play every video from this date."},
    {sel: ".viewer-topnav-tabs a[href*='tab=media']", text: "Site photos and files are under Media."},
    {sel: ".viewer-demo-cta", text: "Ready for your own project? Start here."}
  ];
  var reduce = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var cursor, bubble, ring, bar, replay, timer = null, running = false, index = 0;

  function el(tag, cls, html) {
    var e = document.createElement(tag);
    e.className = cls;
    if (html) e.innerHTML = html;
    return e;
  }

  function visible(node) {
    if (!node) return false;
    var r = node.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0 &&
      r.top < window.innerHeight && r.left < window.innerWidth &&
      getComputedStyle(node).visibility !== "hidden";
  }

  function steps() {
    return STEPS.map(function (s) { return {node: document.querySelector(s.sel), text: s.text}; })
      .filter(function (s) { return visible(s.node); });
  }

  function build() {
    cursor = el("div", "demo-tour-cursor",
      '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 2.5v17.2l4.6-4.3 2.9 6.6 3.1-1.4-2.9-6.5h6.4z"/></svg>');
    ring = el("div", "demo-tour-ring");
    bubble = el("div", "demo-tour-bubble");
    bubble.setAttribute("role", "status");
    bubble.setAttribute("aria-live", "polite");
    bar = el("div", "demo-tour-bar",
      '<span class="demo-tour-label">Guided tour <span class="demo-tour-count"></span></span>' +
      '<button type="button" class="demo-tour-skip">Skip tour</button>');
    replay = el("button", "demo-tour-replay", "Show me around");
    replay.type = "button";
    [ring, cursor, bubble, bar, replay].forEach(function (n) { document.body.appendChild(n); });
    bar.querySelector(".demo-tour-skip").addEventListener("click", function (e) { e.stopPropagation(); stop(); });
    replay.addEventListener("click", function (e) { e.stopPropagation(); start(); });
    cursor.style.transform = "translate(" + (window.innerWidth * 0.55) + "px," + (window.innerHeight * 0.6) + "px)";
  }

  function place(step) {
    var r = step.node.getBoundingClientRect();
    var x = r.left + Math.min(r.width * 0.5, 60), y = r.top + r.height * 0.55;
    cursor.style.transform = "translate(" + x + "px," + y + "px)";
    ring.style.width = r.width + 12 + "px";
    ring.style.height = r.height + 12 + "px";
    ring.style.transform = "translate(" + (r.left - 6) + "px," + (r.top - 6) + "px)";
    bubble.textContent = step.text;
    var bw = Math.min(280, window.innerWidth - 24);
    bubble.style.width = bw + "px";
    var bx = Math.max(12, Math.min(x + 18, window.innerWidth - bw - 12));
    var by = y + 30;
    if (by + 90 > window.innerHeight) by = Math.max(12, r.top - 96);
    bubble.style.transform = "translate(" + bx + "px," + by + "px)";
  }

  function show(i) {
    var list = steps();
    if (!running || i >= list.length) { finish(); return; }
    index = i;
    bar.querySelector(".demo-tour-count").textContent = "· " + (i + 1) + " of " + list.length;
    bubble.classList.remove("is-on");
    ring.classList.remove("is-on");
    place(list[i]);
    timer = setTimeout(function () {
      if (!running) return;
      ring.classList.add("is-on");
      bubble.classList.add("is-on");
      cursor.classList.add("is-press");
      setTimeout(function () { cursor.classList.remove("is-press"); }, 260);
      timer = setTimeout(function () { show(i + 1); }, 3200);
    }, reduce ? 50 : 900);
  }

  function start() {
    if (running) return;
    if (!steps().length) return;
    running = true;
    document.body.classList.add("demo-tour-running");
    replay.classList.remove("is-on");
    setTimeout(function () {
      document.addEventListener("pointerdown", onUser, true);
      document.addEventListener("keydown", onUser, true);
      window.addEventListener("wheel", onUser, {capture: true, passive: true});
      window.addEventListener("touchmove", onUser, {capture: true, passive: true});
    }, 0);
    show(0);
  }

  function stop() {
    running = false;
    clearTimeout(timer);
    document.removeEventListener("pointerdown", onUser, true);
    document.removeEventListener("keydown", onUser, true);
    window.removeEventListener("wheel", onUser, true);
    window.removeEventListener("touchmove", onUser, true);
    document.body.classList.remove("demo-tour-running");
    bubble.classList.remove("is-on");
    ring.classList.remove("is-on");
    replay.classList.add("is-on");
  }

  function finish() { stop(); }

  function onUser(e) {
    if (e.target && e.target.closest && e.target.closest(".demo-tour-bar")) return;
    stop();
  }

  window.addEventListener("resize", function () {
    if (!running) return;
    var list = steps();
    if (list[index]) place(list[index]);
  });

  function init() {
    build();
    // Start as soon as the viewer's controls are on screen; don't wait for videos or the site image.
    var waited = 0;
    (function ready() {
      if (steps().length >= 3 || waited >= 8000) { setTimeout(start, 700); return; }
      waited += 200;
      setTimeout(ready, 200);
    })();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
