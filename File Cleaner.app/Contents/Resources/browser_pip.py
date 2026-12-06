"""Standalone floating Multi-Tab Picture-in-Picture (PiP) windows.

Each PiP window is a headless, always-on-top Qt window hosting a live Chromium
QWebEngineView reparented directly out of its _BrowserTab so video, audio,
WebAudio, and interactive web apps keep running and stay visible anywhere on
screen even when leaving File Cleaner.
"""

from __future__ import annotations

import time

from PySide6.QtCore import QEvent, QPoint, QSize, QTimer
from PySide6.QtWidgets import QHBoxLayout, QWidget

from floating_pip import FloatingPiPWindow
from ui_widgets import make_ui_icon

_VIDEO_SPOTLIGHT_JS = r"""
(() => {
  const STYLE_ID = "__fc_pip_spotlight_style__";
  const ATTR = "data-fc-pip-video";
  const ANC_ATTR = "data-fc-pip-anc";
  const enabled = __ENABLED__;
  const host = location.hostname;
  const isYouTube = ["youtube.com", "youtube-nocookie.com"].some(
    domain => host === domain || host.endsWith("." + domain)
  );
  const controlsSheet = window.__fcPiPYouTubeControlsSheet;
  if (enabled && isYouTube && !controlsSheet) {
    // Keep the rule active when YouTube replaces the player during navigation.
    const sheet = new CSSStyleSheet();
    sheet.replaceSync(`
      .html5-video-player :is(
        .ytp-chrome-top, .ytp-chrome-bottom, .ytp-gradient-top, .ytp-gradient-bottom,
        .ytp-large-play-button, .ytp-bezel, .ytp-tooltip, .ytp-settings-menu
      ),
      ytd-shorts-player-controls,
      ytd-reel-player-overlay-renderer #actions,
      ytmusic-app-layout :is(ytmusic-player-bar, ytmusic-wiz-player-controls, #player-bar-background),
      ytmusic-player-page ytmusic-av-toggle,
      ytmusic-app-layout:has(video[${ATTR}]) ytmusic-miniplayer:not([${ANC_ATTR}]),
      video[controls]::-webkit-media-controls {
        display: none !important;
      }
    `);
    document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
    window.__fcPiPYouTubeControlsSheet = sheet;
  } else if (!enabled && controlsSheet) {
    document.adoptedStyleSheets = document.adoptedStyleSheets.filter(sheet => sheet !== controlsSheet);
    delete window.__fcPiPYouTubeControlsSheet;
  }

  const isPlaying = media => !media.paused && !media.ended;
  const videos = enabled ? Array.from(document.querySelectorAll("video")) : [];
  const current = document.querySelector(`video[${ATTR}]`);
  const ready = videos.filter(video => {
    if (!video.videoWidth || !video.videoHeight) return false;
    const box = video.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && getComputedStyle(video).visibility === "visible";
  });
  let best = ready.includes(current) && isPlaying(current) ? current : ready.find(isPlaying);
  if (!best && ready.length && !Array.from(document.querySelectorAll("audio")).some(isPlaying)) {
    best = ready.includes(current) ? current : ready.sort(
      (a, b) => (b.videoWidth * b.videoHeight) - (a.videoWidth * a.videoHeight)
    )[0];
  }

  let style = document.getElementById(STYLE_ID);
  if (best && best === current && style && best.parentElement?.hasAttribute(ANC_ATTR)) return;
  if (!best && !style && !current) return;

  document.querySelectorAll("[" + ATTR + "]").forEach(el => el.removeAttribute(ATTR));
  document.querySelectorAll("[" + ANC_ATTR + "]").forEach(el => el.removeAttribute(ANC_ATTR));
  if (!best) {
    if (style) style.remove();
    return;
  }

  best.setAttribute(ATTR, "1");
  let node = best.parentElement;
  while (node && node !== document.documentElement) {
    node.setAttribute(ANC_ATTR, "1");
    node = node.parentElement;
  }

  if (!style) {
    style = document.createElement("style");
    style.id = STYLE_ID;
    (document.head || document.documentElement).appendChild(style);
  }
  style.textContent = `
    html, body {
      overflow: hidden !important;
      background: #000 !important;
    }
    [${ANC_ATTR}="1"] {
      transform: none !important;
      contain: none !important;
      filter: none !important;
      clip-path: none !important;
      overflow: visible !important;
      z-index: 2147483646 !important;
    }
    video[${ATTR}="1"] {
      position: fixed !important;
      inset: 0 !important;
      top: 0 !important;
      left: 0 !important;
      width: 100vw !important;
      height: 100vh !important;
      min-width: 0 !important;
      min-height: 0 !important;
      max-width: 100vw !important;
      max-height: 100vh !important;
      object-fit: contain !important;
      object-position: center !important;
      background: #000 !important;
      z-index: 2147483647 !important;
      margin: 0 !important;
      padding: 0 !important;
      border: none !important;
      visibility: visible !important;
      opacity: 1 !important;
    }
  `;
})();
"""

_SYNC_SPOTLIGHT_JS = _VIDEO_SPOTLIGHT_JS.replace("__ENABLED__", "true")
_CLEAR_SPOTLIGHT_JS = _VIDEO_SPOTLIGHT_JS.replace("__ENABLED__", "false")

_TOGGLE_PLAY_JS = r"""
(() => {
  const seen = new Set();
  const media = [];
  const addMedia = (el) => {
    if (!el || seen.has(el)) return;
    seen.add(el);
    media.push(el);
  };
  const collectMedia = (root) => {
    if (!root || typeof root.querySelectorAll !== "function") return;
    try {
      root.querySelectorAll("video, audio").forEach(addMedia);
      root.querySelectorAll("iframe").forEach(frame => {
        try {
          if (frame.contentDocument) collectMedia(frame.contentDocument);
        } catch (e) {}
      });
      root.querySelectorAll("*").forEach(el => {
        if (el.shadowRoot) collectMedia(el.shadowRoot);
      });
    } catch (e) {}
  };
  collectMedia(document);
  if (typeof window.__fcGetTrackedMedia === "function") {
    try {
      window.__fcGetTrackedMedia().forEach(addMedia);
    } catch (e) {}
  }
  const playing = media.filter(el => !el.paused && !el.ended);
  if (playing.length > 0) {
    window.__fcLastPausedMedia = playing.slice();
    playing.forEach(el => { try { el.pause(); } catch (e) {} });
    return "paused";
  }
  const prev = Array.isArray(window.__fcLastPausedMedia)
    ? window.__fcLastPausedMedia.filter(el => el && (el.readyState >= 1 || el.currentSrc || el.src))
    : [];
  if (prev.length > 0) {
    let started = false;
    prev.forEach(el => {
      try {
        const p = el.play();
        if (p && typeof p.catch === "function") p.catch(() => {});
        started = true;
      } catch (e) {}
    });
    if (started) return "playing";
  }
  const candidate =
    media.find(el => (el.readyState >= 2 || el.currentTime > 0) && (el.currentSrc || el.src)) ||
    media.find(el => el.readyState >= 1 || el.currentSrc || el.src) ||
    media[0];
  if (candidate) {
    try {
      const p = candidate.play();
      if (p && typeof p.catch === "function") p.catch(() => {});
      return "playing";
    } catch (e) {}
  }
  const btn = document.querySelector(
    '#play-pause-button, [aria-label*="Pause" i], [aria-label*="Play" i], .ytp-play-button, [data-testid="control-button-playpause"]'
  );
  if (btn) { btn.click(); return "toggled"; }
  return "none";
})();
"""
TOGGLE_PLAY_JS = _TOGGLE_PLAY_JS

AUDIO_MIXER_INJECT_JS = r"""
(() => {
  if (window.__fcAudioMixerInstalled) return;
  window.__fcAudioMixerInstalled = true;

  let masterGain = 1.0;
  const logicalVolumes = new WeakMap();
  const trackedMedia = new Set();
  const trackedGains = new Set();

  const clamp01 = (v) => {
    const n = Number(v);
    if (!Number.isFinite(n)) return 1.0;
    return Math.max(0, Math.min(1, n));
  };

  const volDesc = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "volume");
  const origGetVol = volDesc && volDesc.get;
  const origSetVol = volDesc && volDesc.set;

  const applyMediaVolume = (el) => {
    if (!el || !origGetVol || !origSetVol) return;
    try {
      let siteVol = logicalVolumes.get(el);
      if (typeof siteVol !== "number") {
        siteVol = clamp01(origGetVol.call(el));
        logicalVolumes.set(el, siteVol);
      }
      origSetVol.call(el, clamp01(siteVol * masterGain));
    } catch (e) {}
  };

  const trackMedia = (el) => {
    if (!el || typeof el !== "object") return;
    if (!trackedMedia.has(el)) {
      trackedMedia.add(el);
      if (origGetVol && !logicalVolumes.has(el)) {
        try {
          logicalVolumes.set(el, clamp01(origGetVol.call(el)));
        } catch (e) {}
      }
    }
    applyMediaVolume(el);
  };

  if (origGetVol && origSetVol) {
    try {
      Object.defineProperty(HTMLMediaElement.prototype, "volume", {
        configurable: true,
        enumerable: true,
        get() {
          const v = logicalVolumes.get(this);
          return typeof v === "number" ? v : origGetVol.call(this);
        },
        set(val) {
          const siteVol = clamp01(val);
          logicalVolumes.set(this, siteVol);
          trackedMedia.add(this);
          origSetVol.call(this, clamp01(siteVol * masterGain));
        },
      });
    } catch (e) {}
  }

  const origPlay = HTMLMediaElement.prototype.play;
  if (typeof origPlay === "function") {
    HTMLMediaElement.prototype.play = function (...args) {
      trackMedia(this);
      return origPlay.apply(this, args);
    };
  }

  if (typeof window.Audio === "function") {
    const OrigAudio = window.Audio;
    const WrappedAudio = function (...args) {
      const el = new OrigAudio(...args);
      trackMedia(el);
      return el;
    };
    WrappedAudio.prototype = OrigAudio.prototype;
    try {
      Object.setPrototypeOf(WrappedAudio, OrigAudio);
      window.Audio = WrappedAudio;
    } catch (e) {}
  }

  const origConnect = window.AudioNode && AudioNode.prototype && AudioNode.prototype.connect;
  const origDisconnect = window.AudioNode && AudioNode.prototype && AudioNode.prototype.disconnect;

  const getMasterGainNode = (ctx) => {
    if (!ctx || typeof ctx.createGain !== "function" || typeof origConnect !== "function") return null;
    if (ctx.__fcMasterGainNode) return ctx.__fcMasterGainNode;
    try {
      const gainNode = ctx.createGain();
      gainNode.gain.value = masterGain;
      origConnect.call(gainNode, ctx.destination);
      ctx.__fcMasterGainNode = gainNode;
      trackedGains.add({ ctx, gainNode });
      return gainNode;
    } catch (e) {
      return null;
    }
  };

  if (typeof origConnect === "function") {
    AudioNode.prototype.connect = function (dest, ...rest) {
      try {
        const ctx = this.context;
        if (ctx && dest === ctx.destination && this !== ctx.__fcMasterGainNode) {
          const master = getMasterGainNode(ctx);
          if (master) {
            return origConnect.call(this, master, ...rest);
          }
        }
      } catch (e) {}
      return origConnect.call(this, dest, ...rest);
    };
  }

  if (typeof origDisconnect === "function") {
    AudioNode.prototype.disconnect = function (dest, ...rest) {
      try {
        const ctx = this.context;
        if (ctx && dest === ctx.destination && ctx.__fcMasterGainNode && this !== ctx.__fcMasterGainNode) {
          return origDisconnect.call(this, ctx.__fcMasterGainNode, ...rest);
        }
      } catch (e) {}
      return origDisconnect.call(this, dest, ...rest);
    };
  }

  const collectDomMedia = (root) => {
    if (!root || typeof root.querySelectorAll !== "function") return;
    try {
      root.querySelectorAll("video, audio").forEach(trackMedia);
      root.querySelectorAll("*").forEach((el) => {
        if (el.shadowRoot) collectDomMedia(el.shadowRoot);
      });
    } catch (e) {}
  };

  const setMasterVolume = (val, broadcast = true) => {
    masterGain = clamp01(val);
    window.__fcMasterGain = masterGain;
    collectDomMedia(document);
    trackedMedia.forEach((el) => applyMediaVolume(el));
    trackedGains.forEach((entry) => {
      try {
        const { ctx, gainNode } = entry;
        if (ctx.state === "closed") {
          trackedGains.delete(entry);
          return;
        }
        gainNode.gain.setTargetAtTime(masterGain, ctx.currentTime, 0.01);
      } catch (e) {}
    });
    if (broadcast) {
      try {
        for (let i = 0; i < window.frames.length; i++) {
          try {
            window.frames[i].postMessage({ __fcPiPMasterGain: masterGain }, "*");
          } catch (e) {}
        }
      } catch (e) {}
    }
    return masterGain;
  };

  window.__fcSetMasterVolume = (val) => setMasterVolume(val, true);
  window.__fcGetMasterVolume = () => masterGain;
  window.__fcGetTrackedMedia = () => Array.from(trackedMedia);

  window.addEventListener("message", (ev) => {
    const d = ev && ev.data;
    if (d && typeof d === "object" && typeof d.__fcPiPMasterGain === "number") {
      setMasterVolume(d.__fcPiPMasterGain, true);
    }
  });

  document.addEventListener("play", (ev) => {
    if (ev && ev.target && (ev.target.tagName === "VIDEO" || ev.target.tagName === "AUDIO")) {
      trackMedia(ev.target);
    }
  }, true);
})();
"""

_SET_MASTER_VOLUME_JS = r"""
(() => {
  const target = __GAIN__;
  if (typeof window.__fcSetMasterVolume === "function") {
    return window.__fcSetMasterVolume(target);
  }
  const collectMedia = (root, out) => {
    if (!root) return;
    try {
      root.querySelectorAll("video, audio").forEach(el => out.push(el));
      root.querySelectorAll("*").forEach(el => {
        if (el.shadowRoot) collectMedia(el.shadowRoot, out);
      });
    } catch (e) {}
  };
  const els = [];
  collectMedia(document, els);
  els.forEach(el => { try { el.volume = target; } catch (e) {} });
  try {
    for (let i = 0; i < window.frames.length; i++) {
      try { window.frames[i].postMessage({ __fcPiPMasterGain: target }, "*"); } catch (e) {}
    }
  } catch (e) {}
  return target;
})();
"""
SET_MASTER_VOLUME_JS = _SET_MASTER_VOLUME_JS


def wheel_volume_step(event) -> float:
    """Convert a QWheelEvent vertical scroll gesture into a clamped [-0.12, 0.12] gain delta."""
    pixel_dy = event.pixelDelta().y()
    angle_dy = event.angleDelta().y()
    if pixel_dy != 0:
        dy = -pixel_dy if event.inverted() else pixel_dy
        return max(-0.12, min(0.12, dy / 140.0))
    if angle_dy != 0:
        dy = -angle_dy if event.inverted() else angle_dy
        return max(-0.12, min(0.12, (dy / 120.0) * 0.05))
    return 0.0


def volume_icon_name(volume: float, *, muted: bool = False) -> str:
    """Return the flat vector icon name for the given gain and mute state."""
    pct = int(round(max(0.0, min(1.0, float(volume))) * 100))
    if muted or pct <= 0:
        return "volume_muted"
    if pct <= 33:
        return "volume_low"
    if pct <= 66:
        return "volume_med"
    return "volume_high"


class BrowserPiPWindow(FloatingPiPWindow):
    """Floating draggable & resizable Picture-in-Picture window for live Browser tabs."""

    DEFAULT_W = 356
    DEFAULT_H = 232
    MIN_W = 236
    MIN_H = 148
    MINI_W = 316
    MINI_H = 36

    def __init__(
        self,
        host_parent: QWidget,
        app,
        tab,
        *,
        on_dock_back,
        on_close_pip,
        slot_index: int = 0,
        anchor_global_pos: QPoint | None = None,
        on_state_changed=None,
    ):
        self.tab = tab
        self._on_dock_back = on_dock_back
        self._on_close_pip = on_close_pip
        self._view = None
        self._volume: float = max(0.0, min(1.0, float(getattr(tab, "master_volume", 1.0))))
        self._last_nonzero_volume: float = max(
            0.05,
            min(1.0, float(getattr(tab, "last_nonzero_volume", self._volume if self._volume > 0.01 else 1.0))),
        )

        super().__init__(
            host_parent,
            app,
            title="Picture in Picture",
            icon_name="web",
            on_dock_back=lambda: self._on_dock_back(self.tab),
            on_close_pip=lambda: self._on_close_pip(self.tab),
            slot_index=slot_index,
            anchor_global_pos=anchor_global_pos,
            default_size=(self.DEFAULT_W, self.DEFAULT_H),
            min_size=(self.MIN_W, self.MIN_H),
            mini_size=(self.MINI_W, self.MINI_H),
            dock_tooltip="Return to Browser Tab",
            close_tooltip="Close Picture in Picture & pause media",
            mini_tooltip="Collapse to compact audio pill / Expand",
            expand_tooltip="Expand Picture in Picture view",
            keep_alive_when_mini=True,
            body_bg="#000000",
            on_state_changed=on_state_changed,
        )
        self.vol_lbl = self.badge_lbl

        self._vol_flush_timer = QTimer(self)
        self._vol_flush_timer.setSingleShot(True)
        self._vol_flush_timer.setInterval(16)
        self._vol_flush_timer.timeout.connect(self._flush_master_volume)
        self._vol_hud_timer = QTimer(self)
        self._vol_hud_timer.setSingleShot(True)
        self._vol_hud_timer.setInterval(1100)
        self._vol_hud_timer.timeout.connect(self._hide_volume_indicator)

        self.mute_btn.installEventFilter(self)

    def _build_extra_controls(self, controls_parent: QWidget, controls_row: QHBoxLayout) -> None:
        self.play_btn = self._make_bar_btn("", "Play / Pause media", controls_parent, self.toggle_play_pause)
        self.play_btn.setIconSize(QSize(13, 13))
        self.mute_btn = self._make_bar_btn(
            "",
            "Click to Mute / Unmute · Scroll up/down to adjust volume",
            controls_parent,
            self.toggle_mute,
        )
        self.mute_btn.setIconSize(QSize(13, 13))
        controls_row.addWidget(self.play_btn)
        controls_row.addWidget(self.mute_btn)

    def _is_media_playing(self) -> bool:
        if getattr(self.tab, "has_playing_dom_media", False):
            return True
        if time.monotonic() < float(getattr(self.tab, "_pause_grace_until", 0.0)):
            return False
        if self._view is not None and self._view.page() is not None:
            page = self._view.page()
            if hasattr(page, "recentlyAudible") and page.recentlyAudible():
                return True
        return False

    def _refresh_media_button_icons(self) -> None:
        c = self.app.colors
        playing = self._is_media_playing()
        if hasattr(self, "play_btn"):
            self.play_btn.setIcon(make_ui_icon("pause" if playing else "play", c["text"], size=13))
            self.play_btn.setToolTip("Pause media" if playing else "Play media")
        if hasattr(self, "mute_btn"):
            page = self._view.page() if self._view is not None else None
            muted = bool(page is not None and hasattr(page, "isAudioMuted") and page.isAudioMuted())
            pct = int(round(self._volume * 100))
            icon_name = volume_icon_name(self._volume, muted=muted)
            icon_color = c["muted"] if (muted or pct <= 0) else (c["accent"] if playing else c["text"])
            self.mute_btn.setIcon(make_ui_icon(icon_name, icon_color, size=13))
            state_lbl = "Muted" if muted else f"{pct}%"
            self.mute_btn.setToolTip(f"Volume: {state_lbl} · Click to Mute / Unmute · Scroll to adjust")

    def apply_theme(self) -> None:
        super().apply_theme()
        self.refresh_site_icon()
        self._refresh_media_button_icons()

    # ------------------------------------------------------------------
    # View Attachment & Media Controls
    # ------------------------------------------------------------------

    def window_state(self) -> dict:
        state = super().window_state()
        state["volume"] = round(float(self._volume), 4)
        return state

    def restore_window_state(self, state: dict | None, *, apply_mini: bool = True) -> bool:
        ok = super().restore_window_state(state, apply_mini=apply_mini)
        if isinstance(state, dict):
            vol = state.get("volume")
            if type(vol) in (int, float):
                self._volume = max(0.0, min(1.0, float(vol)))
                if self._volume > 0.01:
                    self._last_nonzero_volume = self._volume
                if hasattr(self.tab, "master_volume"):
                    self.tab.master_volume = self._volume
                    self.tab.last_nonzero_volume = self._last_nonzero_volume
                if self._view is not None:
                    self.refresh_info()
                    if self._volume < 0.999:
                        self._push_master_volume(self._volume)
        return ok

    def attach_view(self, view) -> None:
        self._view = view
        self.attach_content(view)
        try:
            view.loadFinished.connect(self._on_view_load_finished)
        except Exception:
            pass
        # Install the audio mixer if the tab was loaded without the profile script.
        if view.page() is not None:
            try:
                view.page().runJavaScript(AUDIO_MIXER_INJECT_JS)
            except Exception:
                pass
            if self._volume < 0.999:
                self._push_master_volume(self._volume)
        self.refresh_site_icon()
        self.refresh_info()
        self.sync_video_spotlight()

    def _on_view_load_finished(self, _ok: bool) -> None:
        if self._view is not None and self._view.page() is not None:
            try:
                self._view.page().runJavaScript(AUDIO_MIXER_INJECT_JS)
            except Exception:
                pass
            if self._volume < 0.999:
                self._push_master_volume(self._volume)
            self.sync_video_spotlight()

    def detach_view(self):
        view = self._view
        self._view = None
        if view is not None:
            try:
                view.loadFinished.disconnect(self._on_view_load_finished)
            except Exception:
                pass
            if view.page() is not None:
                try:
                    view.page().runJavaScript(_CLEAR_SPOTLIGHT_JS)
                except RuntimeError:
                    pass
            self.detach_content()
        return view

    def refresh_site_icon(self) -> None:
        icon = self.tab.site_icon
        if icon.isNull():
            icon = make_ui_icon("web", self.app.colors["muted"], size=16)
        self.set_icon(icon)

    def refresh_info(self) -> None:
        view = self._view
        if view is None:
            return
        media_title = getattr(self.tab, "media_title", "") or ""
        raw_title = media_title or view.title().strip() or view.url().host() or "Picture in Picture"
        self.set_title(
            raw_title,
            tooltip=f"{raw_title}\n{view.url().toString()}\nDrag to move · Double-click to return to tab",
        )
        self._refresh_media_button_icons()

    def _show_volume_indicator(self, pct: int, *, muted: bool = False) -> None:
        self.vol_lbl.setText("Muted" if muted else f"{pct}%")
        self.vol_lbl.show()
        self._vol_hud_timer.start()

    def _hide_volume_indicator(self) -> None:
        self.vol_lbl.hide()

    def _push_master_volume(self, gain: float) -> None:
        if self._view is None or self._view.page() is None:
            return
        clamped = max(0.0, min(1.0, float(gain)))
        js = _SET_MASTER_VOLUME_JS.replace("__GAIN__", f"{clamped:.4f}")
        try:
            self._view.page().runJavaScript(js)
        except Exception:
            pass

    def _flush_master_volume(self) -> None:
        self._push_master_volume(self._volume)

    def set_master_volume(self, volume: float, *, show_hud: bool = True) -> None:
        clamped = max(0.0, min(1.0, float(volume)))
        self._volume = clamped
        if clamped > 0.01:
            self._last_nonzero_volume = clamped
        if hasattr(self.tab, "master_volume"):
            self.tab.master_volume = clamped
            self.tab.last_nonzero_volume = self._last_nonzero_volume
        muted = False
        if self._view is not None and self._view.page() is not None:
            page = self._view.page()
            if clamped > 0.0 and hasattr(page, "isAudioMuted") and page.isAudioMuted():
                if hasattr(page, "setAudioMuted"):
                    page.setAudioMuted(False)
            muted = bool(hasattr(page, "isAudioMuted") and page.isAudioMuted())
        self.refresh_info()
        if show_hud:
            self._show_volume_indicator(int(round(clamped * 100)), muted=muted)
        if not self._vol_flush_timer.isActive():
            self._push_master_volume(clamped)
            self._vol_flush_timer.start()
        self._notify_state_changed()

    def adjust_volume_by_wheel(self, event) -> None:
        step = wheel_volume_step(event)
        if step == 0.0:
            return
        self.set_master_volume(self._volume + step, show_hud=True)

    def toggle_play_pause(self) -> None:
        if self._view is not None and self._view.page() is not None:
            def _after_toggle(res):
                if res == "paused":
                    self.tab.has_playing_dom_media = False
                    self.tab._pause_grace_until = time.monotonic() + 2.5
                elif res == "playing":
                    self.tab.has_playing_dom_media = True
                    self.tab._pause_grace_until = 0.0
                self.refresh_info()

            self._view.page().runJavaScript(_TOGGLE_PLAY_JS, _after_toggle)

    def toggle_mute(self) -> None:
        if self._view is not None and self._view.page() is not None:
            page = self._view.page()
            if hasattr(page, "setAudioMuted"):
                currently_muted = bool(page.isAudioMuted())
                if currently_muted or self._volume <= 0.005:
                    page.setAudioMuted(False)
                    if self._volume <= 0.005:
                        restore = self._last_nonzero_volume if self._last_nonzero_volume > 0.05 else 0.5
                        self.set_master_volume(restore, show_hud=True)
                        return
                    self.refresh_info()
                    self._show_volume_indicator(int(round(self._volume * 100)), muted=False)
                else:
                    page.setAudioMuted(True)
                    self.refresh_info()
                    self._show_volume_indicator(0, muted=True)

    def sync_video_spotlight(self) -> None:
        if self._view is not None and self._view.page() is not None:
            try:
                self._view.page().runJavaScript(_SYNC_SPOTLIGHT_JS)
            except RuntimeError:
                pass

    def eventFilter(self, obj, event) -> bool:
        etype = event.type()
        mute_btn = getattr(self, "mute_btn", None)
        header = getattr(self, "header", None)

        if mute_btn is not None and obj is mute_btn and etype == QEvent.Type.Wheel:
            self.adjust_volume_by_wheel(event)
            event.accept()
            return True

        if header is not None and obj is header and etype == QEvent.Type.Wheel:
            self.adjust_volume_by_wheel(event)
            event.accept()
            return True

        return super().eventFilter(obj, event)

    def wheelEvent(self, event) -> None:
        if self._mini_mode or self.header.geometry().contains(event.position().toPoint()):
            self.adjust_volume_by_wheel(event)
            event.accept()
            return
        super().wheelEvent(event)

    def cleanup_pip(self) -> None:
        self._vol_flush_timer.stop()
        self._vol_hud_timer.stop()
        mute_btn = getattr(self, "mute_btn", None)
        if mute_btn is not None:
            try:
                mute_btn.removeEventFilter(self)
            except Exception:
                pass
        self.detach_view()
        super().cleanup_pip()
