(function () {
    var section = document.getElementById("sw-comments");
    if (!section) return;

    var opened = false;
    var ARTALK_ORIGIN = "https://comments.themarfa.name";

    function artalkOrigin(raw) {
        try {
            if (new URL(String(raw || ARTALK_ORIGIN)).origin === ARTALK_ORIGIN) {
                return ARTALK_ORIGIN;
            }
        } catch (e) {}
        return ARTALK_ORIGIN;
    }

    var server = artalkOrigin(section.getAttribute("data-artalk-server"));
    var site = section.getAttribute("data-artalk-site") || "Twitch X Telegram";
    var pageKey = section.getAttribute("data-page-key") || window.location.href;
    var pageTitle = section.getAttribute("data-page-title") || document.title;
    var locale = section.getAttribute("data-locale") || "ru";

    function isDark() {
        var stored = document.documentElement.getAttribute("data-theme");
        if (stored === "dark") return true;
        if (stored === "light") return false;
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    }

    function loadCss() {
        if (document.getElementById("sw-artalk-css")) return;
        var link = document.createElement("link");
        link.id = "sw-artalk-css";
        link.rel = "stylesheet";
        link.href = server + "/dist/Artalk.css";
        document.head.appendChild(link);
    }

    function loadJs(cb) {
        if (window.Artalk) { cb(); return; }
        var s = document.createElement("script");
        s.src = server + "/dist/Artalk.js";
        s.onload = cb;
        document.body.appendChild(s);
    }

    function mount() {
        if (opened) return;
        opened = true;
        var box = document.getElementById("artalk-comments");
        var btn = document.getElementById("sw-comments-open");
        if (btn) btn.hidden = true;
        if (box) box.hidden = false;
        loadCss();
        loadJs(function () {
            var artalk = Artalk.init({
                el: "#artalk-comments",
                pageKey: pageKey,
                pageTitle: pageTitle,
                server: server,
                site: site,
                locale: locale,
                darkMode: isDark()
            });
            new MutationObserver(function () {
                artalk.setDarkMode(isDark());
            }).observe(document.documentElement, {
                attributes: true,
                attributeFilter: ["data-theme"]
            });
        });
    }

    var btn = document.getElementById("sw-comments-open");
    if (btn) btn.addEventListener("click", mount);
    if ("IntersectionObserver" in window) {
        var io = new IntersectionObserver(function (entries) {
            if (entries.some(function (e) { return e.isIntersecting; })) {
                mount();
                io.disconnect();
            }
        }, { rootMargin: "200px" });
        io.observe(section);
    }
})();
