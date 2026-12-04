"""Apple WebKit bridge for File Cleaner's loopback-only Imaginy views."""

import ctypes
import weakref

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QWidget

_result = ctypes.CFUNCTYPE(None, ctypes.c_int)
_native = ctypes.PyDLL(None)
_native.createStorePreview.argtypes = [ctypes.c_void_p, _result]
_native.createStorePreview.restype = ctypes.c_void_p
_native.closeStorePreview.argtypes = [ctypes.c_void_p]
_native.closeStorePreview.restype = None
_native.loadStorePreview.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_native.loadStorePreview.restype = None
_native.scriptStorePreview.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
_native.scriptStorePreview.restype = None


class StoreWebView(QWidget):
    loadFinished = Signal(bool)

    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DontCreateNativeAncestors)
        self.setAttribute(Qt.WidgetAttribute.WA_NativeWindow)
        self.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        view = weakref.ref(self)

        @_result
        def loaded(ok):
            widget = view()
            if widget is not None:
                widget.loadFinished.emit(bool(ok))

        self._handle = _native.createStorePreview(int(self.winId()), loaded)
        handle = self._handle

        def close(*_):
            # Keep the callback alive until WebKit's delegate has been disconnected.
            _native.closeStorePreview(handle)
            return loaded

        self.destroyed.connect(close)

    def setUrl(self, url):
        _native.loadStorePreview(self._handle, bytes(url.toEncoded()))

    def runJavaScript(self, source):
        _native.scriptStorePreview(self._handle, source.encode("utf-8"))
