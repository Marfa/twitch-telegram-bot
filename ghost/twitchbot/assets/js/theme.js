(function () {
    var KEY = "twitchbot-color-scheme";
    var root = document.documentElement;
    var btn = document.getElementById("sw-theme-toggle");

    function stored() {
        try { return localStorage.getItem(KEY); } catch (e) { return null; }
    }

    function systemDark() {
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
    }

    function current() {
        var value = stored();
        if (value === "light" || value === "dark") return value;
        return systemDark() ? "dark" : "light";
    }

    function apply(theme) {
        if (theme === "light" || theme === "dark") {
            root.setAttribute("data-theme", theme);
        } else {
            root.removeAttribute("data-theme");
        }
    }

    apply(stored());

    if (btn) {
        btn.addEventListener("click", function () {
            var next = current() === "dark" ? "light" : "dark";
            try { localStorage.setItem(KEY, next); } catch (e) {}
            apply(next);
        });
    }

    if (window.matchMedia) {
        window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function () {
            if (!stored()) apply(null);
        });
    }
})();
