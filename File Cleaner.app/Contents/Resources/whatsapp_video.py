"""Play WhatsApp clips in File Cleaner's Qt media player when Chromium cannot."""

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout


PREVIEW_FILENAME = "file-cleaner-whatsapp-preview.mp4"


WHATSAPP_VIDEO_INJECT_JS = r"""
(() => {
    if (location.origin !== "https://web.whatsapp.com") return;
    const nativeMp4Needed = !document.createElement("video").canPlayType('video/mp4; codecs="avc1.42E01E, mp4a.40.2"');
    const pending = new WeakSet();

    function module(name) {
        try { return window.require(name); } catch (_) { return null; }
    }

    async function videoBytes(msg) {
        const hash = msg.mediaObject?.filehash || msg.mediaData?.filehash;
        const cache = module("WAWebMediaInMemoryBlobCache")?.InMemoryMediaBlobCache;
        const cached = hash && cache?.has(hash) && cache.get(hash);
        if (cached instanceof Blob && cached.size) return cached;
        const attachment = msg.mediaObject?.mediaBlob || msg.mediaData?.mediaBlob;
        try {
            const blob = await attachment?.forceToBlob?.();
            if (blob?.size) return blob;
        } catch (_) { /* A discarded attachment can still have a renderable URL. */ }
        const url = msg.mediaData?.renderableUrl;
        if (typeof url === "string" && url.startsWith("blob:https://web.whatsapp.com/")) {
            try { return await (await fetch(url)).blob(); } catch (_) {}
        }
        return null;
    }

    function playBlobUrl(url) {
        const link = document.createElement("a");
        link.href = url;
        link.download = "file-cleaner-whatsapp-preview.mp4";
        document.body.append(link);
        link.click();
        link.remove();
    }

    function messageForRow(row, collection, byId) {
        const key = row.dataset.id;
        const direct = collection.get(key);
        if (direct) return direct;

        // The DOM key may include a participant or a different chat identifier.
        // Prefer the model React bound to this row.
        const parts = key.split("_");
        let fiber = row[Object.keys(row).find(name => name.startsWith("__reactFiber$"))];
        for (let depth = 0; fiber && depth < 32; depth++, fiber = fiber.return) {
            const props = fiber.memoizedProps;
            const msg = props?.msg || props?.message;
            if (msg?.id?.id && parts.includes(msg.id.id)) return msg;
        }
        for (const part of parts) {
            const msg = byId.get(part);
            if (msg) return msg;
        }
        return null;
    }

    function regularVideo(msg) {
        return msg?.type === "video" && !msg.isViewOnce && !msg.mediaData?.isViewOnce && !msg.mediaObject?.isViewOnce;
    }

    function rowModels() {
        const collection = module("WAWebCollections")?.Msg || module("WAWebMsgCollection")?.MsgCollection;
        if (!collection) return null;
        const byId = new Map();
        for (const msg of collection.getModelsArray()) {
            if (!regularVideo(msg)) continue;
            const id = msg.id.id;
            byId.set(id, byId.has(id) ? null : msg);
        }
        return { collection, byId };
    }

    function playControl(row) {
        let play = row.querySelector("[data-fc-video-play]");
        if (play) return play;
        play = document.createElement("button");
        play.type = "button";
        play.dataset.fcVideoPlay = "";
        play.textContent = "▶  Play video";
        play.style.cssText = "display:block;margin:4px 8px;padding:5px 12px;border:0;" +
            "border-radius:14px;background:#00785f;color:white;font:600 13px system-ui;cursor:pointer";
        row.append(play);
        return play;
    }

    // The unsupported-codec layout can contain a thumbnail and no video element.
    // Only decorate ordinary video messages that WhatsApp has already rendered.
    let scheduled = false;
    function decorate() {
        scheduled = false;
        const models = rowModels();
        if (!models) return;
        for (const row of document.querySelectorAll("[data-id]")) {
            const msg = messageForRow(row, models.collection, models.byId);
            if (regularVideo(msg)) playControl(row);
            else row.querySelector(":scope > [data-fc-video-play]")?.remove();
        }
    }
    if (nativeMp4Needed) {
        const schedule = () => {
            if (!scheduled) {
                scheduled = true;
                requestAnimationFrame(decorate);
            }
        };
        new MutationObserver(records => {
            if (records.some(record => record.type === "attributes" || [...record.addedNodes].some(node =>
                node.nodeType === 1 && (node.closest("[data-id]") || node.querySelector("[data-id]"))
            ))) schedule();
        }).observe(document, { childList: true, subtree: true, attributes: true, attributeFilter: ["data-id"] });
        document.addEventListener("DOMContentLoaded", schedule, { once: true });
        schedule();
    }

    document.addEventListener("click", async event => {
        const target = event.target;
        if (!event.isTrusted || event.button !== 0 || !(target instanceof Element)) return;
        const row = target.closest("[data-id]");
        if (!row || target.closest('a, [role="menu"], [aria-haspopup="menu"]')) return;
        const control = target.closest('button, [role="button"]') || target;
        const icon = target.closest("[data-icon]") || control.querySelector("[data-icon]");
        const name = [icon?.dataset.icon, control.getAttribute("aria-label"), control.title].join(" ");
        const explicitPlay = !!target.closest("[data-fc-video-play]");
        if (!explicitPlay && !/download|baixar/i.test(name) &&
            !(nativeMp4Needed && (target.closest("img, video") || /play/i.test(name)))) return;
        const models = rowModels();
        if (!models) return;
        const msg = messageForRow(row, models.collection, models.byId);
        if (!regularVideo(msg)) return;
        event.preventDefault();
        event.stopImmediatePropagation();
        if (pending.has(msg)) return;
        pending.add(msg);
        const play = playControl(row);
        play.disabled = true;
        play.textContent = "Loading video…";
        try {
            let blob = await videoBytes(msg);
            if (!blob?.size) {
                await msg.downloadMedia({ downloadEvenIfExpensive: true, isUserInitiated: true, rmrReason: 1 });
                blob = await videoBytes(msg);
            }
            if (!(blob instanceof Blob) || !blob.size) throw new Error("Video unavailable");
            const url = URL.createObjectURL(blob);
            playBlobUrl(url);
            setTimeout(() => URL.revokeObjectURL(url), 60000);
            play.textContent = "▶  Play video";
        } catch (_) {
            play.textContent = "Video unavailable · Retry";
            if (!explicitPlay && target.isConnected) control.click?.();
        } finally {
            play.disabled = false;
            pending.delete(msg);
        }
    }, true);
    let button;
    let failedVideo;
    const observer = new MutationObserver(() => {
        if (failedVideo && !failedVideo.isConnected) clear();
    });

    function clear() {
        observer.disconnect();
        button?.remove();
        button = null;
        failedVideo = null;
    }

    document.addEventListener("playing", event => {
        if (event.target === failedVideo) clear();
    }, true);

    document.addEventListener("error", event => {
        const video = event.target instanceof HTMLSourceElement ? event.target.parentElement : event.target;
        if (!(video instanceof HTMLVideoElement) || !video.isConnected || !video.getClientRects().length) return;

        const prefix = "blob:https://web.whatsapp.com/";
        const url = [video.currentSrc, video.src, ...Array.from(video.querySelectorAll("source"), source => source.src)]
            .find(src => src.startsWith(prefix));
        if (!url) return;

        clear();
        failedVideo = video;
        button = document.createElement("button");
        button.type = "button";
        button.textContent = "Play in File Cleaner";
        button.style.cssText = "position:fixed;left:50%;bottom:42px;transform:translateX(-50%);" +
            "z-index:2147483647;padding:9px 16px;border:0;border-radius:18px;background:#00785f;" +
            "color:#fff;font:600 14px system-ui;cursor:pointer;";
        button.addEventListener("click", event => {
            if (!event.isTrusted || !video.isConnected || !video.getClientRects().length) return;
            event.stopPropagation();
            playBlobUrl(url);
        });
        document.body.append(button);
        observer.observe(document.body, { childList: true, subtree: true });
    }, true);

    document.addEventListener("emptied", event => {
        if (event.target === failedVideo) clear();
    }, true);
})();
"""


class WhatsAppVideoDialog(QDialog):
    def __init__(self, path, parent, scratch=None):
        super().__init__(parent)
        self.scratch = scratch
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setWindowTitle("WhatsApp Video")
        self.resize(680, 440)

        layout = QVBoxLayout(self)
        video = QVideoWidget(self)
        layout.addWidget(video, 1)
        status = QLabel(self)
        status.setWordWrap(True)
        status.hide()
        layout.addWidget(status)

        controls = QHBoxLayout()
        play = QPushButton("Play", self)
        seek = QSlider(Qt.Orientation.Horizontal, self)
        seek.setAccessibleName("Video position")
        seek.setRange(0, 0)
        controls.addWidget(play)
        controls.addWidget(seek, 1)
        layout.addLayout(controls)

        self.player = QMediaPlayer(self)
        self.audio = QAudioOutput(self)
        self.player.setAudioOutput(self.audio)
        self.player.setVideoOutput(video)
        playing = QMediaPlayer.PlaybackState.PlayingState
        self.quicklook = None
        self.first_frame = QTimer(self)
        self.first_frame.setSingleShot(True)
        self.first_frame.setInterval(6000)

        def toggle():
            if self.player.playbackState() == playing:
                self.player.pause()
            else:
                self.player.play()

        def native_preview(message):
            if self.quicklook is not None:
                return
            from preview_panel import _QuickLookPreview
            self.first_frame.stop()
            self.quicklook = _QuickLookPreview(self)
            layout.insertWidget(0, self.quicklook, 1)
            if self.quicklook.show_item(path, autoplay=True):
                self.player.stop()
                video.hide()
                play.hide()
                seek.hide()
                return
            self.quicklook.hide()
            status.setTextFormat(Qt.TextFormat.PlainText)
            status.setText("Could not play this clip. " + message)
            status.show()

        play.clicked.connect(toggle)
        seek.sliderMoved.connect(self.player.setPosition)
        self.player.durationChanged.connect(lambda duration: seek.setRange(0, duration))
        self.player.positionChanged.connect(lambda position: seek.setValue(position) if not seek.isSliderDown() else None)
        self.player.playbackStateChanged.connect(lambda state: play.setText("Pause" if state == playing else "Play"))
        self.player.errorOccurred.connect(lambda _error, message: native_preview(message))
        video.videoSink().videoFrameChanged.connect(
            lambda frame: self.first_frame.stop() if frame.isValid() else None
        )
        self.first_frame.timeout.connect(lambda: native_preview("The decoder did not produce a video frame."))
        self.finished.connect(self._release)
        self.player.setSource(QUrl.fromLocalFile(str(path)))
        if self.quicklook is None:
            self.first_frame.start()
            self.player.play()

    def _release(self, _result):
        self.first_frame.stop()
        if self.quicklook is not None:
            self.quicklook.clear_item()
        self.player.stop()
        self.player.setSource(QUrl())
        if self.scratch is not None:
            self.scratch.cleanup()
            self.scratch = None
