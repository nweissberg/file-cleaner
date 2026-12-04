"""The Store edition uses its preview web view exclusively for Imaginy."""


class ChromiumBrowserWidget:
    @staticmethod
    def is_available():
        return False


BrowserPanel = None
LocalHtmlPreviewWidget = None
HTML_WEB_EXTENSIONS = frozenset({".html", ".htm", ".xhtml", ".mhtml", ".mht"})
