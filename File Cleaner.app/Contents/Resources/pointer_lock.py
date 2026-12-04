"""FPS pointer lock for the embedded browser on macOS.

Qt WebEngine's built-in pointer lock warps the cursor back to center and then
counts that warp as mouse movement. The camera keeps turning after the mouse
stops, and the next requestPointerLock never captures again.

This bridge leaves the page's Pointer Lock API in place, but fulfills it with
CoreGraphics: the cursor stays put, each mouse event's real delta is forwarded
as movementX/movementY, and Esc or leaving the page releases the capture.
"""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication

try:
    from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineScript
except ImportError:
    QWebEnginePage = None
    QWebEngineScript = None

try:
    from PySide6.QtWebEngineWidgets import QWebEngineView
except ImportError:
    QWebEngineView = None

_LOCK_SIGNAL = "__FC_PL_LOCK__"
_UNLOCK_SIGNAL = "__FC_PL_UNLOCK__"
_SCRIPT_NAME = "file_cleaner_pointer_lock"

# NSEventType: moved=5, leftDragged=6, rightDragged=7, otherDragged=27
# Mouse moved/dragged plus keyDown so Escape can drop the capture.
_CAPTURE_EVENT_MASK = (1 << 5) | (1 << 6) | (1 << 7) | (1 << 27) | (1 << 10)
_KEY_DOWN = 10
_ESCAPE_KEY_CODE = 53

POINTER_LOCK_JS = r"""
(() => {
  if (window.__fcPL) return;
  const nativeRequest = Element.prototype.requestPointerLock;
  const state = { el: null, target: null, waiters: [], arming: false };

  function styleOn() {
    if (document.getElementById("__fc_pl_style")) return;
    const style = document.createElement("style");
    style.id = "__fc_pl_style";
    style.textContent = "html, html * { cursor: none !important; }";
    (document.head || document.documentElement).appendChild(style);
  }
  function styleOff() {
    const style = document.getElementById("__fc_pl_style");
    if (style) style.remove();
  }
  function lockChanged() {
    document.dispatchEvent(new Event("pointerlockchange"));
  }
  function stamp(ev, dx, dy) {
    try { Object.defineProperty(ev, "movementX", { value: dx }); } catch (e) {}
    try { Object.defineProperty(ev, "movementY", { value: dy }); } catch (e) {}
    try { ev.__fcPL = 1; } catch (e) {}
    return ev;
  }
  function finishWaiters(ok) {
    const waiters = state.waiters;
    state.waiters = [];
    state.arming = false;
    for (let i = 0; i < waiters.length; i++) {
      try {
        if (ok) waiters[i].resolve();
        else waiters[i].reject(new DOMException("Pointer lock failed", "NotAllowedError"));
      } catch (e) {}
    }
  }

  const api = {
    confirmLock() {
      if (!state.target) return;
      const changed = state.el !== state.target;
      state.el = state.target;
      styleOn();
      finishWaiters(true);
      if (changed) lockChanged();
    },
    failLock() {
      state.target = null;
      finishWaiters(false);
      document.dispatchEvent(new Event("pointerlockerror"));
    },
    forceUnlock() {
      if (!state.el && !state.target) return;
      state.el = null;
      state.target = null;
      styleOff();
      finishWaiters(false);
      lockChanged();
    },
    move(dx, dy) {
      if (!state.el) return;
      dx = +dx || 0;
      dy = +dy || 0;
      if (!dx && !dy) return;
      const rect = state.el.getBoundingClientRect();
      const cx = rect.left + rect.width / 2;
      const cy = rect.top + rect.height / 2;
      const common = {
        bubbles: true,
        cancelable: true,
        view: window,
        clientX: cx,
        clientY: cy,
        screenX: (window.screenX || 0) + cx,
        screenY: (window.screenY || 0) + cy,
        movementX: dx,
        movementY: dy
      };
      state.el.dispatchEvent(stamp(new MouseEvent("mousemove", common), dx, dy));
      try {
        state.el.dispatchEvent(stamp(new PointerEvent("pointermove", Object.assign({
          pointerId: 1,
          pointerType: "mouse",
          isPrimary: true
        }, common)), dx, dy));
      } catch (e) {}
    }
  };
  window.__fcPL = api;

  function requestLock() {
    const el = this;
    if (state.el === el) return Promise.resolve();
    return new Promise((resolve, reject) => {
      state.target = el;
      state.waiters.push({ resolve: resolve, reject: reject });
      if (!state.arming) {
        state.arming = true;
        console.log("__FC_PL_LOCK__");
      }
    });
  }
  function exitLock() {
    if (!state.el && !state.target) return;
    state.el = null;
    state.target = null;
    styleOff();
    finishWaiters(false);
    lockChanged();
    console.log("__FC_PL_UNLOCK__");
  }

  function own(obj, name, value) {
    try {
      Object.defineProperty(obj, name, { configurable: true, writable: true, value: value });
    } catch (e) {
      try { obj[name] = value; } catch (e2) {}
    }
  }
  own(Element.prototype, "requestPointerLock", requestLock);
  own(Element.prototype, "webkitRequestPointerLock", requestLock);
  own(Document.prototype, "exitPointerLock", exitLock);
  own(Document.prototype, "webkitExitPointerLock", exitLock);
  own(document, "exitPointerLock", exitLock);
  own(document, "webkitExitPointerLock", exitLock);
  try {
    Object.defineProperty(Document.prototype, "pointerLockElement", {
      configurable: true,
      get() { return state.el; }
    });
  } catch (e) {}
  try {
    Object.defineProperty(document, "pointerLockElement", {
      configurable: true,
      get() { return state.el; }
    });
  } catch (e) {}
  try {
    Object.defineProperty(Document.prototype, "webkitPointerLockElement", {
      configurable: true,
      get() { return state.el; }
    });
  } catch (e) {}

  window.addEventListener("mousemove", (event) => {
    if (state.el && !event.__fcPL) event.stopImmediatePropagation();
  }, true);
  window.addEventListener("pointermove", (event) => {
    if (state.el && !event.__fcPL) event.stopImmediatePropagation();
  }, true);
  window.addEventListener("keydown", (event) => {
    if ((event.key === "Escape" || event.key === "Esc") && (state.el || state.target)) exitLock();
  }, true);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden && (state.el || state.target)) exitLock();
  });

  window.__fcPLDispatch = function (name, dx, dy) {
    const visit = (win) => {
      try {
        const bridge = win.__fcPL;
        if (bridge && typeof bridge[name] === "function") bridge[name](dx, dy);
      } catch (e) {}
      let count = 0;
      try { count = win.frames.length; } catch (e) { return; }
      for (let i = 0; i < count; i++) {
        try { visit(win.frames[i]); } catch (e) {}
      }
    };
    visit(window);
  };
  void nativeRequest;
})();
"""


def _load_appkit():
    try:
        import AppKit
        return AppKit.NSEvent, AppKit.NSCursor
    except Exception:
        pass
    import objc
    try:
        objc.lookUpClass("NSEvent")
    except Exception:
        objc.loadBundle(
            "AppKit",
            bundle_path="/System/Library/Frameworks/AppKit.framework",
            module_globals={},
        )
    objc.registerMetaDataForSelector(
        b"NSEvent",
        b"addLocalMonitorForEventsMatchingMask:handler:",
        {
            "arguments": {
                3: {
                    "callable": {
                        "retval": {"type": b"@"},
                        "arguments": {
                            0: {"type": b"^v"},
                            1: {"type": b"@"},
                        },
                    }
                }
            }
        },
    )
    return objc.lookUpClass("NSEvent"), objc.lookUpClass("NSCursor")


def _load_core_graphics():
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    # boolean_t is a 32-bit int. 0 disconnects the cursor from the mouse.
    cg.CGAssociateMouseAndMouseCursorPosition.argtypes = [ctypes.c_int]
    cg.CGAssociateMouseAndMouseCursorPosition.restype = ctypes.c_int32
    return cg


class MacPointerLock(QObject):
    """Process-wide FPS mouse capture. Only one page can hold it."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._page = None
        self._watched = None
        self._locked = False
        self._dissociated = False
        self._cursor_hidden = False
        self._blank_cursor = False
        self._monitor = None
        self._acc_x = 0.0
        self._acc_y = 0.0
        self._flush_pending = False
        self._cg = None
        self._ns_event = None
        self._ns_cursor = None
        self._state_hooked = False

    def _ensure_state_hook(self) -> None:
        # An application-wide event filter crashes PySide while the main window
        # is being shown: Shiboken tries to wrap the focus target and dies in
        # dynamic_cast. A state signal only runs when we actually hold the mouse.
        if self._state_hooked:
            return
        app = QApplication.instance()
        if app is None:
            return
        app.applicationStateChanged.connect(self._on_app_state)
        self._state_hooked = True

    def _on_app_state(self, state) -> None:
        if self._locked and state != Qt.ApplicationState.ApplicationActive:
            self.unlock()

    def request_lock(self, page) -> None:
        if sys.platform != "darwin" or page is None:
            self._js(page, "failLock")
            return
        if self._locked and self._page is page:
            self._js(page, "confirmLock")
            return
        self._ensure_state_hook()
        self._release_native()
        self._locked = False
        self._page = None
        if not self._capture():
            self._release_native()
            self._js(page, "failLock")
            return
        self._locked = True
        self._page = page
        self._watch(page)
        self._focus(page)
        self._js(page, "confirmLock")

    def release_from_page(self, page) -> None:
        """Page already dropped pointerLockElement and is asking to free the mouse."""
        if self._page is not None and page is not self._page:
            return
        self._locked = False
        self._page = None
        self._release_native()

    def unlock(self) -> None:
        page = self._page
        locked = self._locked
        self._locked = False
        self._page = None
        self._release_native()
        if locked and page is not None:
            self._js(page, "forceUnlock")

    def unlock_if_held(self) -> bool:
        if not self._locked:
            return False
        self.unlock()
        return True

    def unlock_if_page(self, page) -> None:
        if page is not None and page is self._page:
            self.unlock()

    def unlock_unless_page(self, page) -> None:
        if self._locked and page is not self._page:
            self.unlock()

    def _capture(self) -> bool:
        try:
            if self._cg is None:
                self._cg = _load_core_graphics()
            if self._ns_event is None or self._ns_cursor is None:
                self._ns_event, self._ns_cursor = _load_appkit()
        except Exception:
            return False
        if not self._install_monitor():
            return False
        if not self._associate(False):
            self._remove_monitor()
            return False
        self._hide_cursor()
        self._acc_x = 0.0
        self._acc_y = 0.0
        return True

    def _release_native(self) -> None:
        self._flush_pending = False
        self._acc_x = 0.0
        self._acc_y = 0.0
        self._remove_monitor()
        self._show_cursor()
        if self._dissociated:
            self._associate(True)
            self._dissociated = False

    def _associate(self, connected: bool) -> bool:
        if self._cg is None:
            return False
        try:
            err = int(self._cg.CGAssociateMouseAndMouseCursorPosition(1 if connected else 0))
        except Exception:
            return False
        if not connected and err == 0:
            self._dissociated = True
        return err == 0

    def _hide_cursor(self) -> None:
        if self._ns_cursor is not None and not self._cursor_hidden:
            try:
                self._ns_cursor.hide()
                self._cursor_hidden = True
            except Exception:
                self._cursor_hidden = False
        if not self._blank_cursor:
            QApplication.setOverrideCursor(Qt.CursorShape.BlankCursor)
            self._blank_cursor = True

    def _show_cursor(self) -> None:
        if self._cursor_hidden and self._ns_cursor is not None:
            try:
                self._ns_cursor.unhide()
            except Exception:
                pass
            self._cursor_hidden = False
        if self._blank_cursor:
            QApplication.restoreOverrideCursor()
            self._blank_cursor = False

    def _install_monitor(self) -> bool:
        if self._monitor is not None or self._ns_event is None:
            return self._monitor is not None
        try:
            self._monitor = self._ns_event.addLocalMonitorForEventsMatchingMask_handler_(
                _CAPTURE_EVENT_MASK,
                self._on_mouse,
            )
        except Exception:
            self._monitor = None
        return self._monitor is not None

    def _remove_monitor(self) -> None:
        monitor = self._monitor
        self._monitor = None
        if monitor is None or self._ns_event is None:
            return
        try:
            self._ns_event.removeMonitor_(monitor)
        except Exception:
            pass

    def _on_mouse(self, event):
        try:
            if int(event.type()) == _KEY_DOWN:
                if self._locked and int(event.keyCode()) == _ESCAPE_KEY_CODE:
                    QTimer.singleShot(0, self.unlock)
                return event
            if self._locked:
                dx = float(event.deltaX())
                dy = float(event.deltaY())
                if dx or dy:
                    self._acc_x += dx
                    self._acc_y += dy
                    if not self._flush_pending:
                        self._flush_pending = True
                        QTimer.singleShot(0, self._flush)
        except Exception:
            pass
        return event

    def _flush(self) -> None:
        self._flush_pending = False
        if not self._locked or self._page is None:
            self._acc_x = 0.0
            self._acc_y = 0.0
            return
        dx = self._acc_x
        dy = self._acc_y
        self._acc_x = 0.0
        self._acc_y = 0.0
        if not dx and not dy:
            return
        if dx != dx or dy != dy:
            return
        self._js(self._page, "move", dx, dy)

    def _js(self, page, name: str, dx: float | None = None, dy: float | None = None) -> None:
        if page is None:
            return
        if dx is None:
            script = f'window.__fcPLDispatch&&window.__fcPLDispatch("{name}")'
        else:
            script = f'window.__fcPLDispatch&&window.__fcPLDispatch("{name}",{dx:.5f},{dy:.5f})'
        try:
            page.runJavaScript(script)
        except Exception:
            pass

    def _focus(self, page) -> None:
        if QWebEngineView is None:
            return
        try:
            view = QWebEngineView.forPage(page)
        except Exception:
            view = None
        if view is None:
            return
        view.setFocus(Qt.FocusReason.OtherFocusReason)
        proxy = view.focusProxy()
        if proxy is not None:
            proxy.setFocus(Qt.FocusReason.OtherFocusReason)

    def _watch(self, page) -> None:
        if self._watched is page:
            return
        if self._watched is not None:
            try:
                self._watched.destroyed.disconnect(self._on_page_destroyed)
            except Exception:
                pass
        self._watched = page
        try:
            page.destroyed.connect(self._on_page_destroyed)
        except Exception:
            pass

    def _on_page_destroyed(self, *_args) -> None:
        self._watched = None
        self._page = None
        self._locked = False
        self._release_native()


_controller: MacPointerLock | None = None


def pointer_lock_controller() -> MacPointerLock:
    global _controller
    if _controller is None:
        _controller = MacPointerLock(QApplication.instance())
    return _controller


def handle_pointer_lock_console(page, message: str) -> bool:
    if message == _LOCK_SIGNAL:
        QTimer.singleShot(0, lambda p=page: pointer_lock_controller().request_lock(p))
        return True
    if message == _UNLOCK_SIGNAL:
        QTimer.singleShot(0, lambda p=page: pointer_lock_controller().release_from_page(p))
        return True
    return False


def install_pointer_lock_script(collection) -> None:
    """Install the Pointer Lock shim. No-op outside macOS, where Qt's lock is left alone."""
    if sys.platform != "darwin" or collection is None or QWebEngineScript is None:
        return
    try:
        if collection.find(_SCRIPT_NAME):
            return
    except Exception:
        return
    script = QWebEngineScript()
    script.setName(_SCRIPT_NAME)
    script.setSourceCode(POINTER_LOCK_JS)
    script.setInjectionPoint(QWebEngineScript.InjectionPoint.DocumentCreation)
    script.setWorldId(QWebEngineScript.ScriptWorldId.MainWorld)
    script.setRunsOnSubFrames(True)
    try:
        collection.insert(script)
    except Exception:
        pass


def install_pointer_lock_on_view(view):
    """Use a page that can see pointer-lock requests. Returns the page to configure."""
    if view is None:
        return None
    page = view.page()
    if sys.platform != "darwin" or QWebEnginePage is None or PointerLockPage is None:
        return page
    if page is not None and not isinstance(page, PointerLockPage):
        profile = page.profile()
        replacement = PointerLockPage(profile, view)
        view.setPage(replacement)
        page = replacement
    if page is not None:
        install_pointer_lock_script(page.scripts())
    return page


if QWebEnginePage is not None:
    class PointerLockPage(QWebEnginePage):
        def javaScriptConsoleMessage(self, level, message, lineNumber, sourceID):
            if isinstance(message, str) and handle_pointer_lock_console(self, message):
                return
            super().javaScriptConsoleMessage(level, message, lineNumber, sourceID)
else:
    PointerLockPage = None
