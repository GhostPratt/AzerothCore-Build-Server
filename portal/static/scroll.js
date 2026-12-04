// A second horizontal scrollbar above every wide table, kept in step with the
// real one underneath, so a long list can be scrolled sideways without first
// scrolling to its bottom. Does nothing for a table that fits its wrapper.
(function () {
  "use strict";
  function attach(wrap) {
    var top = document.createElement("div");
    top.className = "scroll-top";
    var inner = document.createElement("div");
    top.appendChild(inner);
    wrap.parentNode.insertBefore(top, wrap);
    var lock = false;
    function size() {
      inner.style.width = wrap.scrollWidth + "px";
      top.style.display = wrap.scrollWidth > wrap.clientWidth + 1 ? "" : "none";
    }
    top.addEventListener("scroll", function () {
      if (lock) { return; }
      lock = true; wrap.scrollLeft = top.scrollLeft; lock = false;
    });
    wrap.addEventListener("scroll", function () {
      if (lock) { return; }
      lock = true; top.scrollLeft = wrap.scrollLeft; lock = false;
    });
    window.addEventListener("resize", size);
    size();
  }
  function init() {
    var wraps = document.querySelectorAll(".tablewrap");
    for (var i = 0; i < wraps.length; i++) { attach(wraps[i]); }
  }
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
