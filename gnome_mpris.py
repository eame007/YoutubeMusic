"""GNOME media controls over the session D-Bus; no network or audio extraction."""
from gi.repository import Gio, GLib
import hashlib
import math
import logging

ROOT = "org.mpris.MediaPlayer2"
PLAYER = ROOT + ".Player"
PATH = "/org/mpris/MediaPlayer2"
BUS = ROOT + ".ytmusic_gtk"
NO_TRACK = PATH + "/TrackList/NoTrack"
TYPES = {
    "PlaybackStatus":"s", "LoopStatus":"s", "Rate":"d", "Shuffle":"b",
    "Metadata":"a{sv}", "Volume":"d", "Position":"x", "MinimumRate":"d",
    "MaximumRate":"d", "CanGoNext":"b", "CanGoPrevious":"b", "CanPlay":"b",
    "CanPause":"b", "CanSeek":"b", "CanControl":"b"
}
ROOT_VALUES = {
    "CanQuit":("b", True), "CanRaise":("b", True), "HasTrackList":("b", False),
    "Identity":("s", "YTMusic GTK"), "DesktopEntry":("s", "com.github.local.ytmusic_gtk"),
    "SupportedUriSchemes":("as", []), "SupportedMimeTypes":("as", [])
}
WRITABLE = {"LoopStatus", "Rate", "Shuffle", "Volume"}
METHODS = ["Next", "Previous", "Pause", "PlayPause", "Stop", "Play"]
XML = (
    f'<node><interface name="{ROOT}"><method name="Raise"/><method name="Quit"/>'
    + "".join(f'<property name="{p}" type="{t}" access="read"/>' for p,(t,v) in ROOT_VALUES.items())
    + f'</interface><interface name="{PLAYER}">'
    + "".join(f'<method name="{m}"/>' for m in METHODS)
    + '<method name="Seek"><arg direction="in" type="x" name="Offset"/></method>'
      '<method name="SetPosition"><arg direction="in" type="o" name="TrackId"/><arg direction="in" type="x" name="Position"/></method>'
      '<method name="OpenUri"><arg direction="in" type="s" name="Uri"/></method>'
      '<signal name="Seeked"><arg type="x" name="Position"/></signal>'
    + "".join(f'<property name="{p}" type="{t}" access="{"readwrite" if p in WRITABLE else "read"}"/>' for p,t in TYPES.items())
    + '</interface></node>'
)

class MediaControls:
    def __init__(self, window, gst):
        self.w = window
        self.gst = gst
        self.node = Gio.DBusNodeInfo.new_for_xml(XML)
        self.conn = None
        self.ids = []
        self.last = {}
        self.owner = Gio.bus_own_name(Gio.BusType.SESSION, BUS,
            Gio.BusNameOwnerFlags.DO_NOT_QUEUE, self._on_bus, None, self._lost)
        self.timer = GLib.timeout_add(450, self.refresh)

    def _on_bus(self, conn, name):
        self.conn = conn
        try:
            for iface in self.node.interfaces:
                self.ids.append(conn.register_object(PATH, iface, self._call, self._get, self._set))
        except Exception:
            logging.exception("No se pudo registrar MPRIS")
            for oid in self.ids:
                conn.unregister_object(oid)
            self.ids.clear()
            self.conn = None

    def _lost(self, conn, name):
        logging.warning("MPRIS: nombre D-Bus no disponible: %s", name)

    def close(self):
        if self.timer:
            GLib.source_remove(self.timer)
            self.timer = 0
        if self.conn:
            for oid in self.ids:
                self.conn.unregister_object(oid)
        self.ids.clear()
        self.conn = None
        if self.owner:
            Gio.bus_unown_name(self.owner)
            self.owner = 0

    def _duration(self):
        if self.w._media_ready:
            ok, ns = self.w.player.query_duration(self.gst.Format.TIME)
            if ok and ns > 0:
                return ns // 1000
        t = self.w.active_track or {}
        try:
            parts = [int(p) for p in str(t.get("duration", "")).split(":")]
            if any(p < 0 for p in parts): return 0
            return sum(p * 60**i for i,p in enumerate(reversed(parts))) * 1_000_000
        except ValueError:
            return 0

    def _position(self):
        if not self.w._media_ready:
            return 0
        ok, ns = self.w.player.query_position(self.gst.Format.TIME)
        return max(0, ns // 1000) if ok else 0

    def _can_seek(self):
        if not self.w._media_ready:
            return False
        q = self.gst.Query.new_seeking(self.gst.Format.TIME)
        return bool(self.w.player.query(q) and q.parse_seeking()[1])

    def _track_id(self):
        t = self.w.active_track
        if not t: return NO_TRACK
        token = str(t.get("videoId", "")) + ":" + str(self.w._play_token)
        return PATH + "/track/id_" + hashlib.sha256(token.encode()).hexdigest()

    def _metadata(self):
        t = self.w.active_track
        if not t:
            return {"mpris:trackid": GLib.Variant("o", NO_TRACK)}
        data = {
            "mpris:trackid": GLib.Variant("o", self._track_id()),
            "xesam:title": GLib.Variant("s", t.get("title") or ""),
            "xesam:artist": GLib.Variant("as", [t.get("artist") or ""]),
            "xesam:album": GLib.Variant("s", t.get("album") or ""),
        }
        if self._duration():
            data["mpris:length"] = GLib.Variant("x", self._duration())
        if t.get("cover"):
            data["mpris:artUrl"] = GLib.Variant("s", t["cover"])
        return data

    def _values(self):
        w = self.w
        n = len(w.play_queue)
        i = w.current_index
        ready = w._media_ready
        return {
            "PlaybackStatus": ("Playing" if w.is_playing else "Paused") if ready else "Stopped",
            "LoopStatus": ("None","Playlist","Track")[w.repeat_mode],
            "Rate": 1.0, "Shuffle": w.shuffle_enabled,
            "Metadata": self._metadata(), "Volume": float(w.vol_scale.get_value()),
            "Position": self._position(), "MinimumRate": 1.0, "MaximumRate": 1.0,
            "CanGoNext": n > 0 and (i + 1 < n or w.repeat_mode == 1 or (w.shuffle_enabled and n > 1)),
            "CanGoPrevious": n > 0 and (i > 0 or w.repeat_mode == 1),
            "CanPlay": bool(w.play_queue or w.tracks) and not w._media_loading,
            "CanPause": ready, "CanSeek": self._can_seek(), "CanControl": True,
        }

    def _get(self, conn, sender, path, interface, prop):
        if interface == ROOT:
            t,v = ROOT_VALUES[prop]
            return GLib.Variant(t,v)
        return GLib.Variant(TYPES[prop], self._values()[prop])

    def _set(self, conn, sender, path, interface, prop, value):
        if interface != PLAYER: return False
        v = value.unpack()
        w = self.w
        if prop == "Volume" and math.isfinite(v) and v >= 0:
            w.vol_scale.set_value(min(1.0,v))
        elif prop == "Shuffle":
            w.shuffle_btn.set_active(v)
        elif prop == "LoopStatus" and v in ("None","Playlist","Track"):
            desired = ("None","Playlist","Track").index(v)
            while w.repeat_mode != desired:
                w.on_repeat_clicked(None)
        elif prop == "Rate" and v == 1.0:
            pass
        else:
            return False
        self.refresh()
        return True

    def _seek(self, target):
        if not self._can_seek(): return
        length = self._duration()
        if length and target > length:
            return
        target = max(0, target)
        if self.w.player.seek_simple(self.gst.Format.TIME,
                self.gst.SeekFlags.FLUSH | self.gst.SeekFlags.KEY_UNIT, target*1000):
            if self.conn:
                self.conn.emit_signal(None, PATH, PLAYER, "Seeked", GLib.Variant("(x)", (target,)))

    def _call(self, conn, sender, path, interface, method, params, inv):
        w = self.w
        args = params.unpack()
        try:
            if interface == ROOT:
                if method == "Raise":
                    w.app.activate()
                elif method == "Quit":
                    inv.return_value(None)
                    w.on_quit_clicked(None)
                    return
            elif method == "Next":
                w.on_next_clicked(None)
            elif method == "Previous":
                w.on_prev_clicked(None)
            elif method == "PlayPause":
                w.on_play_pause_clicked(None)
            elif method == "Play":
                if not w.is_playing:
                    w.on_play_pause_clicked(None)
            elif method == "Pause":
                if w.is_playing:
                    w.on_play_pause_clicked(None)
            elif method == "Stop":
                w._stop_media()
            elif method == "Seek":
                self._seek(self._position()+args[0])
            elif method == "SetPosition":
                if args[0] == self._track_id() and args[1] >= 0:
                    self._seek(args[1])
            elif method == "OpenUri":
                inv.return_dbus_error("org.freedesktop.DBus.Error.NotSupported", "OpenUri no disponible")
                return
            inv.return_value(None)
            self.refresh()
        except Exception as exc:
            logging.exception("Error en control MPRIS")
            inv.return_dbus_error("org.freedesktop.DBus.Error.Failed", str(exc))

    def refresh(self):
        if not self.conn or not self.ids: return True
        now = {k:GLib.Variant(TYPES[k],v) for k,v in self._values().items()
               if k not in ("Position","CanControl")}
        changed = {k:v for k,v in now.items() if self.last.get(k) != v}
        if changed:
            self.conn.emit_signal(None, PATH, "org.freedesktop.DBus.Properties",
                "PropertiesChanged", GLib.Variant("(sa{sv}as)", (PLAYER,changed,[])))
            self.last = now
        return True
