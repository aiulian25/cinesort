/* Apply the saved theme before first paint, so the page never flashes the
   wrong one. Its own file, loaded in <head>: the page's policy allows no
   inline script. Only "dark" and "light" ship; anything else keeps the default. */
try {
    var _p = JSON.parse(localStorage.getItem("cinesort.prefs.v1") || "{}");
    if (_p && ["dark", "light"].indexOf(_p.theme) !== -1)
        document.documentElement.setAttribute("data-theme", _p.theme);
} catch (e) {}
