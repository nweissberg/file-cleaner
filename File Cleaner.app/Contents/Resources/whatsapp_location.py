"""Display a WhatsApp location share in File Cleaner and follow updates to that message."""

from __future__ import annotations

import json
import math
from pathlib import Path

from PySide6.QtCore import Qt, QTime, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QApplication, QDialog, QHBoxLayout, QLabel, QPushButton, QStackedWidget, QToolButton, QVBoxLayout

WHATSAPP_LIVE_LOCATION_INJECT_JS = r"""
(() => {
  if (typeof location === "undefined" || !location || location.hostname !== "web.whatsapp.com") {
    return;
  }
  if (window.__fcWhatsAppLiveLocInstalled) {
    return;
  }
  window.__fcWhatsAppLiveLocInstalled = true;

  function safeRequire(modName) {
    try {
      if (typeof window.require === "function") {
        return window.require(modName);
      }
    } catch (_) {}
    return null;
  }

  function getMsgCollection() {
    const mod = safeRequire("WAWebMsgCollection");
    return (mod && mod.MsgCollection) ? mod.MsgCollection : null;
  }

  function getMsgByKey(key) {
    if (!key) return null;
    const mc = getMsgCollection();
    if (!mc) return null;

    try {
      const direct = mc.get(key);
      if (direct) return direct;
    } catch (_) {}

    const s = String(key);
    try {
      const byStr = mc.get(s);
      if (byStr) return byStr;
    } catch (_) {}

    try {
      const models = typeof mc.getModelsArray === "function" ? mc.getModelsArray() : [];
      for (let i = models.length - 1; i >= 0; i--) {
        const m = models[i];
        if (!m || !m.isLive) continue;
        const mid = m.id ? String(m.id) : "";
        const shortId = m.id && m.id.id ? String(m.id.id) : "";
        if (mid === s || shortId === s || (s && mid.endsWith("_" + s))) {
          return m;
        }
      }
    } catch (_) {}

    return null;
  }

  function isFiniteNum(v) {
    return typeof v === "number" && Number.isFinite(v);
  }

  function extractCoords(msg) {
    if (!msg) return null;
    const hasFinal = isFiniteNum(msg.finalLat) && isFiniteNum(msg.finalLng);
    const hasInitial = isFiniteNum(msg.lat) && isFiniteNum(msg.lng);
    if (hasFinal) {
      return {
        lat: msg.finalLat,
        lng: msg.finalLng,
        isFinal: true,
        accuracy: isFiniteNum(msg.finalAccuracy) ? msg.finalAccuracy : (isFiniteNum(msg.accuracy) ? msg.accuracy : null),
        speed: isFiniteNum(msg.finalSpeed) ? msg.finalSpeed : (isFiniteNum(msg.speed) ? msg.speed : null),
      };
    }
    if (hasInitial) {
      return {
        lat: msg.lat,
        lng: msg.lng,
        isFinal: false,
        accuracy: isFiniteNum(msg.accuracy) ? msg.accuracy : null,
        speed: isFiniteNum(msg.speed) ? msg.speed : null,
      };
    }
    return null;
  }

  function getSenderLabel(msg) {
    try {
      if (msg && msg.id && msg.id.fromMe) return "You";
      const s = msg && msg.senderObj;
      if (s) {
        return s.pushname || s.name || s.verifiedName || msg.notifyName || "Live Location";
      }
      if (msg && msg.notifyName) return msg.notifyName;
    } catch (_) {}
    return "Live Location";
  }

  function findReactLiveLocationMsg(targetEl) {
    let el = targetEl;
    let fiber = null;
    for (let hop = 0; hop < 4 && el && !fiber; hop++) {
      const fk = Object.keys(el).find((k) => k.startsWith("__reactFiber$"));
      if (fk) {
        fiber = el[fk];
        break;
      }
      el = el.parentElement;
    }
    if (!fiber) return null;

    let sawClickableDiv = false;
    let cur = fiber;
    for (let i = 0; i < 40 && cur; i++) {
      const props = cur.memoizedProps;
      const typeName = cur.type && typeof cur.type !== "string"
        ? (cur.type.displayName || cur.type.name || "")
        : "";

      if (typeName && /Author|Quoted|Meta|Caption|Reaction|ContextMenu|Menu|Reply|Forward/i.test(typeName)) {
        return null;
      }

      if (cur.type === "div" && props && typeof props.onClick === "function") {
        sawClickableDiv = true;
      }

      if (props && props.msgKey) {
        if (!sawClickableDiv) return null;
        const msg = getMsgByKey(props.msgKey);
        if (msg && msg.isLive && extractCoords(msg)) {
          return msg;
        }
        return null;
      }
      cur = cur.return;
    }
    return null;
  }

  function findFallbackLiveLocationMsg(targetEl) {
    const bubble = targetEl.closest ? targetEl.closest("[data-id]") : null;
    if (!bubble) return null;
    const dataId = bubble.getAttribute("data-id");
    if (!dataId) return null;
    const msg = getMsgByKey(dataId);
    if (!msg || !msg.isLive || !extractCoords(msg)) return null;

    const isMapImg = Boolean(
      targetEl.closest('[data-testid="shared_location_map_image"]') ||
      targetEl.closest('img[src*="maps.googleapis.com"]')
    );
    if (isMapImg) return msg;

    let cur = targetEl;
    while (cur && cur !== bubble) {
      const txt = cur.textContent || "";
      if (txt.length < 180 && /indispon[ií]vel|unavailable|tempo real|live location/i.test(txt)) {
        return msg;
      }
      cur = cur.parentElement;
    }
    return null;
  }

  let selected = null;
  const fields = ["lat", "lng", "finalLat", "finalLng", "accuracy", "finalAccuracy", "speed", "finalSpeed"];
  const changed = () => console.info("__FC_WA_PIN_CHANGED__");

  function watch(msg) {
    if (msg === selected) return;
    if (selected && typeof selected.off === "function") {
      for (const field of fields) selected.off("change:" + field, changed);
    }
    selected = msg;
    if (selected && typeof selected.on === "function") {
      for (const field of fields) selected.on("change:" + field, changed);
    }
  }

  window.__fcCloseLocation = () => watch(null);
  window.__fcReadLocation = () => {
    if (!selected) return "";
    // The collection can replace the model without emitting a change on the old instance.
    const latest = getMsgByKey(selected.id);
    if (latest && latest !== selected && extractCoords(latest)) watch(latest);
    const coords = extractCoords(selected);
    return coords ? JSON.stringify({
      ...coords, sender: getSenderLabel(selected), comment: selected.comment || "",
      sharedAt: selected.t ? new Date(selected.t * 1000).toLocaleString() : ""
    }) : "";
  };

  function onDocClick(e) {
    if (!e || e.button !== 0) return;
    const rawTarget = e.target;
    if (!rawTarget) return;
    const el = rawTarget.nodeType === 3 ? rawTarget.parentElement : rawTarget;
    if (!el || typeof el.closest !== "function") return;

    if (el.closest("a[href], button, input, textarea, [role='menu'], [role='menuitem']")) return;

    const msg = findReactLiveLocationMsg(el) || findFallbackLiveLocationMsg(el);
    if (!msg) return;

    const coords = extractCoords(msg);
    if (!coords) return;

    e.preventDefault();
    e.stopPropagation();
    if (typeof e.stopImmediatePropagation === "function") {
      e.stopImmediatePropagation();
    }

    if (e.metaKey || e.ctrlKey || e.shiftKey) {
      window.open("https://www.openstreetmap.org/?mlat=" + coords.lat + "&mlon=" + coords.lng +
        "#map=16/" + coords.lat + "/" + coords.lng, "_blank", "noopener,noreferrer");
      return;
    }
    watch(msg);
    console.info("__FC_WA_PIN_OPEN__");
  }

  document.addEventListener("click", onDocClick, true);
})();
"""

class LocationDialog(QDialog):
    def __init__(self, source, parent):
        from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineProfile, QWebEngineSettings
        from PySide6.QtWebEngineWidgets import QWebEngineView

        super().__init__(parent)
        self.source = source
        self.active = True
        self.pending = False
        self.map_ready = False
        self.preview = None
        self.snapshot = {}
        self.updated_at = ""
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("Shared location")
        self.resize(580, 470)
        layout = QVBoxLayout(self)
        self.status = QLabel("Loading shared pin…")
        header = QHBoxLayout()
        layout.addLayout(header)
        header.addWidget(self.status, 1)
        close = QToolButton(self)
        close.setText("×")
        close.setAccessibleName("Close location viewer")
        close.setToolTip("Close (Esc)")
        close.setFixedSize(28, 28)
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet("""
            QToolButton {
                background: transparent;
                border: 1px solid transparent;
                border-radius: 14px;
                color: palette(text);
                font-size: 18px;
                padding: 0;
            }
            QToolButton:hover { background: palette(midlight); }
            QToolButton:pressed { background: palette(mid); }
            QToolButton:focus { border-color: palette(highlight); }
        """)
        close.clicked.connect(self.reject)
        header.addWidget(close)

        class MapPage(QWebEnginePage):
            def acceptNavigationRequest(self, url, kind, main_frame):
                if url.toString() == "https://www.openstreetmap.org/copyright":
                    QDesktopServices.openUrl(url)
                    return False
                return url.scheme() == "data" or (url.isLocalFile() and url.toLocalFile() == str(map_file))

            def javaScriptConsoleMessage(page, level, message, line, source_id):
                if message == "FC_PIN_MAP_VISIBLE":
                    self.map_timeout.stop()
                elif message == "FC_PIN_MAP_UNAVAILABLE":
                    self._use_preview()
                else:
                    super().javaScriptConsoleMessage(level, message, line, source_id)

        map_file = Path(__file__).resolve().parent / "location_map" / "index.html"
        profile_owner = source.profile()
        if not hasattr(profile_owner, "_location_map_profile"):
            profile = QWebEngineProfile("FileCleanerLocationMap", profile_owner)
            profile.setHttpUserAgent(profile.httpUserAgent() + " FileCleaner/1.0")
            profile_owner._location_map_profile = profile
        self.view = QWebEngineView(self)
        map_page = MapPage(profile_owner._location_map_profile, self.view)
        try:
            import browser_privacy
            browser_privacy.attach_direct_proxy_auth(map_page)
        except Exception:
            pass
        self.view.setPage(map_page)
        self.view.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        self.view.loadFinished.connect(self._map_loaded)
        self.map_box = QStackedWidget()
        waiting = QLabel("Waiting for coordinates from WhatsApp…")
        waiting.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.map_box.addWidget(waiting)
        self.map_box.addWidget(self.view)
        layout.addWidget(self.map_box, 1)
        self.map_timeout = QTimer(self)
        self.map_timeout.setSingleShot(True)
        self.map_timeout.setInterval(8000)
        self.map_timeout.timeout.connect(self._use_preview)
        self.view.renderProcessTerminated.connect(self._use_preview)

        self.coords = QLabel()
        self.coords.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.coords)
        self.details = QLabel()
        self.details.setTextFormat(Qt.TextFormat.PlainText)
        self.details.setWordWrap(True)
        layout.addWidget(self.details)
        self.location_hint = QLabel("For live tracking, open this share on your primary phone.")
        self.location_hint.setWordWrap(True)
        layout.addWidget(self.location_hint)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.copy = QPushButton("Copy coordinates")
        self.copy.clicked.connect(lambda: QApplication.clipboard().setText(self.coords.text()))
        actions.addWidget(self.copy)
        self.directions = QPushButton("Directions")
        self.directions.clicked.connect(self._open_directions)
        actions.addWidget(self.directions)
        self.directions.setEnabled(False)
        self.copy.setEnabled(False)

        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self.refresh)
        self.finished.connect(self._finished)
        source.loadStarted.connect(self.reject)
        # Keep Chromium's map scripts and styles in one document. Local-file origins
        # can otherwise prevent sibling resources from loading under the page policy.
        try:
            document = map_file.read_text(encoding="utf-8")
            for filename in ("leaflet.css", "leaflet.js", "map.js"):
                asset = (map_file.parent / filename).read_text(encoding="utf-8")
                document = document.replace("/* " + filename + " */", asset)
            self.view.setHtml(document, QUrl.fromLocalFile(str(map_file)))
        except OSError:
            self._use_preview()
        self.timer.start()
        self.refresh()

    def refresh(self):
        if self.active and not self.pending:
            self.pending = True
            self.source.runJavaScript("window.__fcReadLocation?.()", 0, self._received)

    def _received(self, result):
        self.pending = False
        if not self.active or not isinstance(result, str) or not result:
            return
        try:
            pin = json.loads(result)
            lat, lng = pin["lat"], pin["lng"]
            if not (-90 <= lat <= 90 and -180 <= lng <= 180):
                return
        except (KeyError, TypeError, ValueError):
            return
        if self.snapshot == pin:
            return
        if self.snapshot and (lat, lng) != (self.snapshot["lat"], self.snapshot["lng"]):
            self.updated_at = QTime.currentTime().toString("HH:mm:ss")
        if not self.snapshot and self.preview is None:
            self.map_box.setCurrentWidget(self.view)
            self.map_timeout.start()
        self.snapshot = pin
        self.setWindowTitle(str(pin.get("sender") or "Shared location"))
        if pin.get("isFinal"):
            status = "Final pin"
        elif self.updated_at:
            status = "Last pin received by WhatsApp Web"
        else:
            status = "Shared pin from WhatsApp Web"
        self.status.setText(f"{status} · Updated {self.updated_at}" if self.updated_at else status)
        self.location_hint.setVisible(not pin.get("isFinal"))
        self.coords.setText(f"{lat:.6f}, {lng:.6f}")
        metadata = []
        if pin.get("sharedAt"):
            metadata.append(f"Shared {pin['sharedAt']}")
        accuracy, speed = pin.get("accuracy"), pin.get("speed")
        if isinstance(accuracy, (float, int)) and math.isfinite(accuracy) and accuracy > 0:
            metadata.append(f"Accuracy ±{accuracy:.0f} m")
        if isinstance(speed, (float, int)) and math.isfinite(speed) and speed >= 0:
            metadata.append(f"Speed {speed * 3.6:.1f} km/h")
        self.details.setText("\n".join(filter(None, [" · ".join(metadata), str(pin.get("comment") or "")])))
        self.copy.setEnabled(True)
        self.directions.setEnabled(True)
        self._show_pin()

    def _map_loaded(self, ok):
        self.map_ready = ok
        if ok:
            self._show_pin()
        else:
            self._use_preview()

    def _use_preview(self, *_args):
        if not self.active or self.preview is not None:
            return
        from pin_map_preview import PinMapPreview
        self.map_timeout.stop()
        self.preview = PinMapPreview(self)
        self.map_box.addWidget(self.preview)
        self.map_box.setCurrentWidget(self.preview)
        self.view.stop()
        self._show_pin()

    def _show_pin(self):
        if not self.snapshot:
            return
        lat, lng = self.snapshot["lat"], self.snapshot["lng"]
        if self.preview is not None:
            self.preview.set_pin(lat, lng)
        elif self.map_ready:
            self.view.page().runJavaScript(f"window.showPin({lat}, {lng})")

    def _open_directions(self):
        pin = self.snapshot
        QDesktopServices.openUrl(QUrl(f"https://www.openstreetmap.org/directions?to={pin['lat']},{pin['lng']}"))

    def _finished(self, _result):
        self.active = False
        self.timer.stop()
        self.map_timeout.stop()
        self.source.runJavaScript("window.__fcCloseLocation?.()")
