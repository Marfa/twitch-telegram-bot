/**
 * Floating Twitch preview for any live Premium channel (config promo + paid).
 * Pattern from Marfa/Blogtheme partials/twitch-live.hbs:
 * keep the player laid out (not display:none) so ONLINE/OFFLINE fire on mobile;
 * mobile covers the player with a live thumbnail; desktop shows the muted embed.
 */
(function () {
  var API = "/api/site/live-premium";
  var POLL_MS = 60000;
  var DISMISS_PREFIX = "twitch-live-dismissed:";
  var widget = document.getElementById("twitch-live");
  var inlineMount = document.getElementById("twitch-live-inline");
  if (!widget && !inlineMount) return;

  var closeBtn = widget ? document.getElementById("twitch-live-close") : null;
  var thumb = widget ? document.getElementById("twitch-live-thumb") : null;
  var linkEls = widget
    ? widget.querySelectorAll("[data-twitch-live-link]")
    : [];
  var labelEl = widget ? document.getElementById("twitch-live-label") : null;
  var playerHost = widget ? document.getElementById("twitch-live-player") : null;
  var inlineThumb = inlineMount
    ? inlineMount.querySelector("[data-twitch-live-thumb]")
    : null;
  var inlineLabel = inlineMount
    ? inlineMount.querySelector("[data-twitch-live-label]")
    : null;
  var inlineLink = inlineMount
    ? inlineMount.querySelector("[data-twitch-live-link]")
    : null;
  var inlinePlayer = inlineMount
    ? inlineMount.querySelector("[data-twitch-live-player]")
    : null;

  var channel = "";
  var player = null;
  var inlinePlayerInst = null;
  var embedReady = false;
  var pollTimer = null;

  function previewUrl(login) {
    return (
      "https://static-cdn.jtvnw.net/previews-ttv/live_user_" +
      login +
      "-440x248.jpg?t=" +
      Date.now()
    );
  }

  function channelUrl(login) {
    return "https://www.twitch.tv/" + encodeURIComponent(login);
  }

  function dismissed(login) {
    try {
      return sessionStorage.getItem(DISMISS_PREFIX + login) === "1";
    } catch (e) {
      return false;
    }
  }

  function hideFloating() {
    if (!widget) return;
    widget.classList.remove("is-live");
    widget.setAttribute("hidden", "");
  }

  function showFloating() {
    if (!widget || !channel || dismissed(channel)) return;
    if (thumb) thumb.src = previewUrl(channel);
    widget.removeAttribute("hidden");
    widget.classList.add("is-live");
  }

  function hideInline() {
    if (!inlineMount) return;
    inlineMount.classList.remove("is-live");
    inlineMount.setAttribute("hidden", "");
  }

  function showInline() {
    if (!inlineMount || !channel) return;
    if (inlineThumb) inlineThumb.src = previewUrl(channel);
    if (inlineLabel) inlineLabel.textContent = "LIVE · " + channel;
    if (inlineLink) inlineLink.href = channelUrl(channel);
    inlineMount.removeAttribute("hidden");
    inlineMount.classList.add("is-live");
  }

  function applyChannel(login) {
    var next = String(login || "")
      .trim()
      .toLowerCase();
    if (!next || next === channel) {
      if (next && channel === next) {
        showFloating();
        showInline();
      }
      return;
    }
    channel = next;
    var href = channelUrl(channel);
    linkEls.forEach(function (a) {
      a.href = href;
    });
    if (labelEl) labelEl.textContent = "LIVE · " + channel;
    if (thumb) {
      thumb.alt = channel + " live";
      thumb.src = previewUrl(channel);
    }
    if (inlineThumb) {
      inlineThumb.alt = channel + " live";
      inlineThumb.src = previewUrl(channel);
    }
    if (inlineLabel) inlineLabel.textContent = "LIVE · " + channel;
    if (inlineLink) inlineLink.href = href;

    if (dismissed(channel)) {
      hideFloating();
    } else {
      showFloating();
    }
    showInline();
    bootPlayers();
  }

  function clearChannel() {
    channel = "";
    hideFloating();
    hideInline();
  }

  function handleClose() {
    if (!channel) return;
    try {
      sessionStorage.setItem(DISMISS_PREFIX + channel, "1");
    } catch (e) {}
    hideFloating();
  }

  if (closeBtn) closeBtn.addEventListener("click", handleClose);

  function makePlayer(hostId, onOnline, onOffline) {
    if (typeof Twitch === "undefined" || !Twitch.Player || !channel) return null;
    var host = document.getElementById(hostId);
    if (!host) return null;
    host.innerHTML = "";
    var inst = new Twitch.Player(hostId, {
      width: 400,
      height: 300,
      channel: channel,
      parent: [window.location.hostname],
      autoplay: true,
      muted: true,
    });
    inst.addEventListener(Twitch.Player.ONLINE, onOnline);
    inst.addEventListener(Twitch.Player.OFFLINE, onOffline);
    return inst;
  }

  function bootPlayers() {
    if (!embedReady || !channel) return;
    if (playerHost && !dismissed(channel)) {
      player = makePlayer(
        "twitch-live-player",
        function () {
          showFloating();
        },
        function () {
          hideFloating();
          schedulePoll(5000);
        }
      );
    }
    if (inlinePlayer) {
      inlinePlayerInst = makePlayer(
        inlinePlayer.id,
        function () {
          showInline();
        },
        function () {
          hideInline();
          schedulePoll(5000);
        }
      );
    }
  }

  function loadEmbedScript(cb) {
    if (typeof Twitch !== "undefined" && Twitch.Player) {
      embedReady = true;
      cb();
      return;
    }
    var existing = document.querySelector('script[data-twitch-embed="1"]');
    if (existing) {
      existing.addEventListener("load", function () {
        embedReady = true;
        cb();
      });
      return;
    }
    var script = document.createElement("script");
    script.src = "https://player.twitch.tv/js/embed/v1.js";
    script.async = true;
    script.setAttribute("data-twitch-embed", "1");
    script.onload = function () {
      embedReady = true;
      cb();
    };
    document.body.appendChild(script);
  }

  function fetchLive() {
    fetch(API, { credentials: "omit", cache: "no-store" })
      .then(function (res) {
        if (!res.ok) throw new Error("live-premium " + res.status);
        return res.json();
      })
      .then(function (data) {
        var login = data && data.login ? String(data.login) : "";
        if (login) applyChannel(login);
        else clearChannel();
      })
      .catch(function () {
        /* keep last channel if any */
      });
  }

  function schedulePoll(ms) {
    if (pollTimer) clearTimeout(pollTimer);
    pollTimer = setTimeout(function () {
      fetchLive();
      schedulePoll(POLL_MS);
    }, ms || POLL_MS);
  }

  loadEmbedScript(function () {
    fetchLive();
    schedulePoll(POLL_MS);
  });
})();
