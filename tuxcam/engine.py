"""GStreamer camera engine for Tuxcam.

One always-running pipeline:

    v4l2src -> caps -> (jpegdec) -> videoconvert -> videocrop (zoom)
        -> videoscale -> videobalance -> textoverlay -> tee
            -> queue -> videoconvert -> appsink          (preview)
            -> [record bin attached on demand]           (recording)

    pulsesrc -> audioconvert -> audioresample -> tee
            -> queue -> level -> fakesink                (meter)
            -> [record bin audio chain]

Recording attaches a fresh bin (queue->x264->mp4mux->filesink plus an optional
AAC audio chain) to the tees, and detaches it after a clean EOS so the
container is always finalized properly.
"""

from __future__ import annotations

import datetime
import os
import sys
import time
from dataclasses import dataclass

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst, GLib

from PySide6.QtCore import QObject, Signal, QTimer, QEventLoop
from PySide6.QtGui import QImage

from . import backend

Gst.init(None)

FPS_CANDIDATES = (60, 50, 30, 25, 24, 20, 15, 10, 5)


def _venc_desc(kbps: int) -> str:
    """H.264 encoder launch fragment, hardware first, x264 last resort.

    ``bitrate`` (kbit/sec) exists on every encoder here. Vendor-specific
    properties (gop-size, rc-mode…) are set opportunistically on the
    element after parsing since they are conditionally available.
    """
    x264 = (
        f"x264enc tune=zerolatency speed-preset=veryfast "
        f"bitrate={kbps} key-int-max=60"
    )
    if sys.platform == "win32":
        # mfh264enc wraps whatever hardware MFT the GPU driver provides
        # (Intel QSV / NVENC / AMD AMF); Windows ships a software MFT
        # as fallback so it is nearly always present.
        candidates = (
            f"mfh264enc bitrate={kbps}",
            f"amfh264enc bitrate={kbps}",
            x264,
        )
    elif os.path.isdir("/dev/dri"):
        # va-api/va only work with a real drm render node
        candidates = (
            f"vaapih264enc bitrate={kbps}",
            f"vah264enc bitrate={kbps}",
            x264,
        )
    else:
        candidates = (x264,)
    for desc in candidates:
        if Gst.ElementFactory.find(desc.split()[0]):
            return desc
    return x264


def _encoder_label(venc: Gst.Element) -> str:
    """Human label for the picked video encoder.

    ``mfh264enc`` can wrap either a vendor hardware MFT or Microsoft's
    software MFT — the factory long-name carries the vendor, so the
    "GPU" tag is only added when a vendor string is actually present.
    """
    name = venc.get_factory().get_name()
    long_name = (venc.get_factory().get_metadata("long-name") or "").lower()
    if name == "x264enc":
        return "x264enc (CPU)"
    hw = ("intel", "amd", "nvidia", "quick sync", "nvenc", "amf",
          "va-api", "vaapi", "qsv", "vce")
    return f"{name} (GPU)" if any(k in long_name for k in hw) else name


@dataclass(frozen=True)
class Mode:
    width: int
    height: int
    fps_num: int
    fps_den: int
    format: str = "video/x-raw"

    @property
    def fps(self) -> float:
        return self.fps_num / self.fps_den

    @property
    def caps(self) -> str:
        if not self.width:
            return self.format
        return (
            f"{self.format},width={self.width},height={self.height},"
            f"framerate={self.fps_num}/{self.fps_den}"
        )

    @property
    def label(self) -> str:
        if not self.width:
            return "Auto (device default)"
        s = f"{self.width}x{self.height} @ {self.fps:g} fps"
        if self.format == "image/jpeg":
            s += " (MJPG)"
        return s


@dataclass
class Device:
    name: str
    path: str
    modes: list
    gst_device: object = None

    @property
    def label(self) -> str:
        return f"{self.name} ({self.path})"


def _framerates(st) -> list:
    """Supported framerates for a caps structure.

    PyGObject can't unbox GstValueList / GstFractionRange fields, so for
    non-scalar fields we fixate a copy toward each candidate fps — fixation
    always yields a value the device actually supports.
    """
    if not st.has_field("framerate"):
        return [(30, 1)]
    ok, n, d = st.get_fraction("framerate")
    if ok and d:
        return [(n, d)]
    out = set()
    for f in FPS_CANDIDATES:
        c = st.copy()
        if c.fixate_field_nearest_fraction("framerate", f, 1):
            ok2, n2, d2 = c.get_fraction("framerate")
            if ok2 and d2:
                out.add((n2, d2))
    return sorted(out) or [(30, 1)]


def _int_field(st, name):
    ok, v = st.get_int(name)
    return v if ok else None


def list_devices() -> list:
    """Enumerate video capture devices and their supported modes.

    On Windows the ks/mf/dshow providers each report the same physical
    camera, so results are deduped by PnP instance id (best provider wins).
    """
    mon = Gst.DeviceMonitor()
    mon.start()
    if backend.WINDOWS:
        # providers probe asynchronously — give them a moment to populate
        time.sleep(0.8)
    devs = []
    seen = {}  # backend.device_key -> index into devs
    for d in mon.get_devices():
        if not d.has_classes("Video/Source"):
            continue
        path = backend.device_path(d)
        caps = d.get_caps()
        modes = set()
        if caps:
            for i in range(caps.get_size()):
                st = caps.get_structure(i)
                name = st.get_name()
                if name not in ("video/x-raw", "image/jpeg"):
                    continue
                w = _int_field(st, "width")
                h = _int_field(st, "height")
                if w is None or h is None:
                    # range/list dims — offer an unconstrained mode
                    modes.add(Mode(0, 0, 30, 1, name))
                    continue
                for n, dn in _framerates(st):
                    modes.add(Mode(w, h, n, dn, name))
        if not path or not modes:
            continue
        dev = Device(
            name=d.get_display_name(),
            path=path,
            modes=sorted(modes, key=lambda m: (-m.width * m.height, -m.fps)),
            gst_device=d,
        )
        key = backend.device_key(d, path)
        if key in seen:
            # a better provider for the same physical device wins
            if backend.device_priority(d) < backend.device_priority(
                devs[seen[key]].gst_device
            ):
                devs[seen[key]] = dev
            continue
        seen[key] = len(devs)
        devs.append(dev)
    mon.stop()
    return devs


def _bitrate_kbps(mode: Mode) -> int:
    px = mode.width * mode.height
    if px >= 1920 * 1080:
        return 8000
    if px >= 1280 * 720:
        return 5000
    return 3000


class CameraEngine(QObject):
    frame_ready = Signal(QImage)
    level_changed = Signal(float)  # 0.0 - 1.0
    error = Signal(str)
    recording_started = Signal(str)  # video encoder label, e.g. "mfh264enc (GPU)"
    recording_finished = Signal(str)  # saved file path
    rec_stats = Signal(float, int)  # elapsed seconds, file bytes

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pipeline = None
        self._bus = None
        self.device = None
        self.mode = None
        self.audio_device = None
        self.last_frame = None
        self.zoom = 1.0
        self._focus = None      # (x, y) in source pixels, or None = center
        self._crop_rect = None  # (left, top, w, h) of current crop
        self._pending_crop = None  # (l, r, t, b) applied by the pad probe
        self._applied_crop = None  # last rect the probe pushed to videocrop
        self._crop_pad = None
        self.timestamp_on = True

        self._rec = None
        self._rec_t0 = 0.0

        self._frame_timer = QTimer(self)
        self._frame_timer.setInterval(10)
        self._frame_timer.timeout.connect(self._pull_frame)

        self._pump_timer = QTimer(self)
        self._pump_timer.setInterval(5)
        self._pump_timer.timeout.connect(self._pump_recording)

        self._bus_timer = QTimer(self)
        self._bus_timer.setInterval(30)
        self._bus_timer.timeout.connect(self._poll_bus)

        self._ts_timer = QTimer(self)
        self._ts_timer.setInterval(500)
        self._ts_timer.timeout.connect(self._tick_ts)

        self._stats_timer = QTimer(self)
        self._stats_timer.setInterval(500)
        self._stats_timer.timeout.connect(self._tick_stats)

    # ------------------------------------------------------------------
    # pipeline lifecycle
    # ------------------------------------------------------------------

    def start(self, device: Device, mode: Mode, audio_device) -> bool:
        self.stop()
        self.device, self.mode, self.audio_device = device, mode, audio_device

        decoder = "jpegdec ! " if mode.format == "image/jpeg" else ""
        if mode.width:
            scale = (
                "videoscale ! "
                f"video/x-raw,width={mode.width},height={mode.height} ! "
            )
        else:
            scale = "videoscale ! "
        # The source element is not in this string — it is created per
        # platform by the backend and linked onto the "capf" capsfilter.
        desc = (
            f"capsfilter name=capf ! {decoder}"
            "videoconvert ! "
            "videocrop name=crop ! "
            f"{scale}"
            "videobalance name=balance ! "
            'textoverlay name=ts text="" valignment=bottom halignment=right '
            'font-desc="Sans, 18" shaded-background=true ! '
            'textoverlay name=meta text="" valignment=top halignment=left '
            'font-desc="Sans, 18" shaded-background=true ! '
            "tee name=vtee allow-not-linked=true "
            "vtee. ! queue leaky=downstream max-size-buffers=3 ! videoconvert ! "
            "video/x-raw,format=RGB ! "
            "appsink name=preview max-buffers=2 drop=true "
            "sync=false "
            # permanent record tap (leaky — can never stall the preview)
            "vtee. ! queue name=rvq leaky=downstream max-size-buffers=90 ! "
            "appsink name=rvsink max-buffers=90 drop=true sync=false"
        )
        if audio_device is not None:
            desc += (
                " audioconvert name=aud_in ! audioresample ! "
                "tee name=atee allow-not-linked=true "
                "atee. ! queue leaky=downstream max-size-buffers=10 ! "
                "audioconvert ! audioresample ! "
                "level name=level interval=100000000 post-messages=true ! "
                "fakesink sync=false "
                # permanent record tap for audio
                "atee. ! queue name=raq leaky=downstream max-size-buffers=400 ! "
                "appsink name=rasink max-buffers=400 drop=true sync=false"
            )

        try:
            self.pipeline = Gst.parse_launch(desc)
        except GLib.Error as e:
            self.pipeline = None
            self.error.emit(f"Could not build pipeline: {e}")
            return False

        capf = self.pipeline.get_by_name("capf")
        capf.set_property("caps", Gst.Caps.from_string(mode.caps))
        self._src = backend.create_video_source(device)
        if self._src is None or not (
            self.pipeline.add(self._src) and self._src.link(capf)
        ):
            self.error.emit(f"Could not open camera source for {device.name}")
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
            self._src = None
            return False

        self._asrc = None
        if audio_device is not None:
            ahead = self.pipeline.get_by_name("aud_in")
            asrc = backend.create_audio_source(audio_device)
            if asrc and self.pipeline.add(asrc) and asrc.link(ahead):
                self._asrc = asrc
            else:
                if asrc:
                    self.pipeline.remove(asrc)
                self.error.emit("warning: could not open the audio source")

        self._ts = self.pipeline.get_by_name("ts")
        self._meta = self.pipeline.get_by_name("meta")
        self._crop = self.pipeline.get_by_name("crop")
        # Mutating videocrop properties from the UI thread races the
        # streaming thread (known basetransform bug: each property set is
        # non-atomic, so a burst can push half-updated caps and crash or
        # post "Internal data stream error"). Instead, queue the rect and
        # apply all four props inside a sink-pad probe — a safe point
        # between buffers on the streaming thread — and let one probe
        # firing per frame naturally coalesce rapid wheel events.
        self._crop_pad = self._crop.get_static_pad("sink")
        self._crop_pad.add_probe(
            Gst.PadProbeType.BUFFER, self._on_crop_buffer
        )
        self._balance = self.pipeline.get_by_name("balance")
        self._vtee = self.pipeline.get_by_name("vtee")
        self._atee = self.pipeline.get_by_name("atee")

        self._appsink = self.pipeline.get_by_name("preview")

        self._bus = self.pipeline.get_bus()
        self._bus_timer.start()
        self._frame_timer.start()
        self._ts_timer.start()
        self._tick_ts()

        ret = self.pipeline.set_state(Gst.State.PLAYING)
        if ret == Gst.StateChangeReturn.FAILURE:
            self.error.emit("Could not start camera (device busy or removed?)")
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline = None
            return False
        self._apply_zoom()
        return True

    def stop(self):
        if self._rec:
            self.stop_recording()
            # wait for the container to finalize (max ~3 s)
            loop = QEventLoop()
            self.recording_finished.connect(loop.quit)
            QTimer.singleShot(3000, loop.quit)
            loop.exec()
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline.get_state(2 * Gst.SECOND)
            self.pipeline = None
            # drop element refs so GC never disposes a PLAYING element
            self._src = self._asrc = None
            self._appsink = self._rvsink = self._rasink = None
            self._ts = self._meta = self._crop = self._balance = None
            self._vtee = self._atee = None
            self._crop_pad = None
            self._pending_crop = None
            self._applied_crop = None
            self._bus = None
        self._bus_timer.stop()
        self._frame_timer.stop()
        self._pump_timer.stop()
        self._ts_timer.stop()
        self._stats_timer.stop()
        self.last_frame = None

    # ------------------------------------------------------------------
    # live controls
    # ------------------------------------------------------------------

    def set_zoom(self, z: float):
        self.zoom = max(1.0, z)
        self._apply_zoom()

    def set_zoom_at(self, z: float, fx: float, fy: float):
        """Zoom toward a point. The anchor is set from the pointer on the
        first step of a gesture and kept until zoom returns to 1x."""
        if not self.mode or not self.mode.width:
            return
        if self._focus is None:
            w, h = self.mode.width, self.mode.height
            if self._crop_rect:
                l, t, cw, ch = self._crop_rect
                self._focus = (l + fx * cw, t + fy * ch)
            else:
                self._focus = (fx * w, fy * h)
        self.zoom = max(1.0, z)
        self._apply_zoom()

    def _apply_zoom(self):
        if not getattr(self, "_crop", None) or not self.mode or not self.mode.width:
            return
        w, h = self.mode.width, self.mode.height
        keep_w = int(w / self.zoom) & ~1
        keep_h = int(h / self.zoom) & ~1
        cx, cy = self._focus if self._focus else (w / 2, h / 2)
        left = max(0, min(w - keep_w, int(round(cx - keep_w / 2))))
        top = max(0, min(h - keep_h, int(round(cy - keep_h / 2))))
        self._pending_crop = (
            left, w - keep_w - left, top, h - keep_h - top
        )
        self._crop_rect = (left, top, keep_w, keep_h)
        if self.zoom <= 1.0:
            self._focus = None

    def _on_crop_buffer(self, _pad, _info):
        """videocrop sink-pad probe (streaming thread): apply the queued
        crop rect so all four properties change at a safe point."""
        # Never cleared — the UI thread may write a newer rect at any
        # moment; dedupe against the last applied one instead.
        pending = self._pending_crop
        if pending is None or pending == self._applied_crop:
            return Gst.PadProbeReturn.OK
        self._applied_crop = pending
        for prop, val in zip(("left", "right", "top", "bottom"), pending):
            self._crop.set_property(prop, val)
        return Gst.PadProbeReturn.OK

    def set_balance(self, prop: str, value: float):
        if getattr(self, "_balance", None):
            self._balance.set_property(prop, value)

    def set_label(self, name: str, order: str, on: bool):
        if getattr(self, "_meta", None):
            parts = [p for p in (name.strip(), order.strip()) if p]
            self._meta.set_property(
                "text", "\n".join(parts) if on and parts else ""
            )

    def set_timestamp(self, on: bool):
        self.timestamp_on = on
        self._tick_ts()

    def _tick_ts(self):
        if getattr(self, "_ts", None):
            text = (
                datetime.datetime.now().strftime("%Y-%m-%d  %H:%M:%S")
                if self.timestamp_on
                else ""
            )
            self._ts.set_property("text", text)

    # ------------------------------------------------------------------
    # recording
    # ------------------------------------------------------------------

    @property
    def recording(self) -> bool:
        return self._rec is not None

    def start_recording(self, path: str, container: str = "mp4"):
        if self._rec or not self.pipeline:
            return
        mux_name = "mp4mux" if container == "mp4" else "matroskamux"
        aac = next(
            (e for e in ("avenc_aac", "fdkaacenc", "voaacenc")
             if Gst.ElementFactory.find(e)),
            None,
        )
        with_audio = (
            self.audio_device is not None
            and self._atee is not None
            and aac is not None
        )
        kbps = _bitrate_kbps(self.mode)

        # Separate encoder pipeline fed via appsrc — avoids fragile dynamic
        # pad linking and EOS injection on the live camera pipeline.
        desc = (
            "appsrc name=vasrc is-live=true format=time do-timestamp=true "
            "block=false ! videoconvert ! "
            f"{_venc_desc(kbps)} name=venc ! h264parse ! rmux. "
        )
        if with_audio:
            desc += (
                "appsrc name=aasrc is-live=true format=time do-timestamp=true "
                "block=false ! audioconvert ! audioresample ! "
                f"{aac} bitrate=192000 ! aacparse ! rmux. "
            )
        # filesink location is set as a property after parsing — embedding
        # the path in the launch string breaks on Windows backslashes and
        # on any platform when the directory contains spaces.
        if container == "mp4":
            desc += 'mp4mux name=rmux faststart=true ! filesink name=fsink'
        else:
            desc += 'matroskamux name=rmux writing-app="Tuxcam" ! filesink name=fsink'
        try:
            rp = Gst.parse_launch(desc)
        except GLib.Error as e:
            self.error.emit(f"Could not build recorder: {e}")
            return
        rp.get_by_name("fsink").set_property("location", path)
        venc = rp.get_by_name("venc")
        # ~2 s keyframe interval, matching x264enc's key-int-max=60
        for prop in ("gop-size", "keyframe-period", "intra-period"):
            if venc.find_property(prop):
                venc.set_property(prop, 60)
                break

        self._rvsink = self.pipeline.get_by_name("rvsink")
        vasrc = rp.get_by_name("vasrc")
        aasrc = rp.get_by_name("aasrc") if with_audio else None
        self._rasink = self.pipeline.get_by_name("rasink") if with_audio else None

        # drop stale buffered samples — the file should start at "now"
        for s in (self._rvsink, self._rasink):
            if s:
                while s.emit("try-pull-sample", 0):
                    pass

        self._rec = {
            "pipeline": rp,
            "bus": rp.get_bus(),
            "path": path,
            "stopping": False,
            "taps": [[self._rvsink, vasrc, False]],
        }
        if aasrc and self._rasink:
            self._rec["taps"].append([self._rasink, aasrc, False])

        rp.set_state(Gst.State.PLAYING)
        self._rec_t0 = time.monotonic()
        self._pump_timer.start()
        self._stats_timer.start()
        self.recording_started.emit(_encoder_label(venc))

    def _pump_recording(self):
        rec = self._rec
        if not rec or rec["stopping"]:
            return
        for tap in rec["taps"]:
            sink, asrc, caps_done = tap
            for _ in range(200):
                sample = sink.emit("try-pull-sample", 0)
                if not sample:
                    break
                if not caps_done:
                    asrc.set_property("caps", sample.get_caps())
                    caps_done = tap[2] = True
                asrc.emit("push-buffer", sample.get_buffer())

    def stop_recording(self):
        rec = self._rec
        if not rec or rec["stopping"]:
            return
        rec["stopping"] = True
        self._pump_recording()
        self._pump_timer.stop()
        for tap in rec["taps"]:
            tap[1].emit("end-of-stream")
        QTimer.singleShot(8000, self._teardown_guard)

    def _teardown_guard(self):
        if self._rec and self._rec["stopping"]:
            self._finish_recording()

    def _finish_recording(self):
        rec = self._rec
        if not rec:
            return
        rec["pipeline"].set_state(Gst.State.NULL)
        rec["pipeline"].get_state(500 * Gst.MSECOND)
        self._rec = None
        self._stats_timer.stop()
        self.recording_finished.emit(rec["path"])

    def _tick_stats(self):
        if self._rec:
            try:
                size = os.path.getsize(self._rec["path"])
            except OSError:
                size = 0
            self.rec_stats.emit(time.monotonic() - self._rec_t0, size)

    # ------------------------------------------------------------------
    # frames + bus
    # ------------------------------------------------------------------

    def _pull_frame(self):
        if not getattr(self, "_appsink", None):
            return
        sample = self._appsink.emit("try-pull-sample", 0)
        if not sample:
            return
        buf = sample.get_buffer()
        st = sample.get_caps().get_structure(0)
        ok_w, w = st.get_int("width")
        ok_h, h = st.get_int("height")
        if not (ok_w and ok_h) or not w or not h:
            return
        ok, mapinfo = buf.map(Gst.MapFlags.READ)
        if not ok:
            return
        try:
            # guard against a stale buffer delivered with newer caps
            # during a renegotiation — QImage would read out of bounds
            if mapinfo.size < w * h * 3:
                return
            # RGB is a single plane; stride is size/height when tightly packed
            stride = mapinfo.size // h if mapinfo.size % h == 0 else w * 3
            img = QImage(
                mapinfo.data, w, h, stride, QImage.Format_RGB888
            ).copy()
            self.last_frame = img
            self.frame_ready.emit(img)
        finally:
            buf.unmap(mapinfo)

    def _poll_bus(self):
        self._drain_bus(self._bus)
        if self._rec:
            self._drain_bus(self._rec["bus"])

    def _drain_bus(self, bus):
        while bus:
            msg = bus.timed_pop_filtered(0, Gst.MessageType.ANY)
            if msg is None:
                break
            t = msg.type
            if t == Gst.MessageType.ERROR:
                err, dbg = msg.parse_error()
                self.error.emit(f"{err.message}")
            elif t == Gst.MessageType.WARNING:
                err, _ = msg.parse_warning()
                self.error.emit(f"warning: {err.message}")
            elif t == Gst.MessageType.EOS:
                if self._rec and msg.src is self._rec["pipeline"]:
                    self._finish_recording()
            elif t == Gst.MessageType.ELEMENT:
                s = msg.get_structure()
                if s and s.get_name() == "level":
                    rms = s.get_value("rms")
                    peak = s.get_value("peak")
                    val = None
                    if peak:
                        val = max(peak)
                    elif rms:
                        val = max(rms)
                    if val is not None:
                        self.level_changed.emit(max(0.0, min(1.0, (val + 60) / 60)))
