#!/usr/bin/env python3
"""
YTMusic GTK — Reproductor nativo de YouTube Music para GNOME
Construido con GTK4, Libadwaita y GStreamer.
Usa WebKitGTK 6.0 únicamente para el inicio de sesión con Google en un clic;
la reproducción de audio va 100 % por GStreamer (sin lag ni bloqueos MSE).
Incluye panel de letra obtenido directamente desde YouTube Music.
"""

import glob
import hashlib
import json
import os
import random
import sys
import threading
import time
import urllib.request

# Cargar ytmusicapi y yt-dlp desde el entorno virtual local si existe
for _site in glob.glob(
    os.path.expanduser("~/.config/rb-ytmusic/venv/lib*/python*/site-packages")
):
    if _site not in sys.path:
        sys.path.insert(0, _site)

import gi

gi.require_version("Gtk", "4.0")
gi.require_version("Adw", "1")
gi.require_version("Gdk", "4.0")
gi.require_version("Gst", "1.0")
from gi.repository import Adw, Gdk, Gio, GLib, Gst, Gtk, Pango
from gnome_mpris import MediaControls
from music_library import LibraryActions

try:
    gi.require_version("WebKit", "6.0")
    from gi.repository import WebKit

    HAS_WEBKIT = True
except Exception:
    WebKit = None
    HAS_WEBKIT = False

try:
    from ytmusicapi import YTMusic, setup as ytm_setup
    import yt_dlp
except ImportError as exc:
    sys.stderr.write(
        f"Faltan dependencias de Python ({exc}).\n"
        "Instálalas con:\n"
        "  python3 -m venv ~/.config/rb-ytmusic/venv\n"
        "  ~/.config/rb-ytmusic/venv/bin/pip install ytmusicapi yt-dlp\n"
    )
    sys.exit(1)

APP_ID = "com.github.local.ytmusic_gtk"
CONFIG_DIR = os.path.expanduser("~/.config/rb-ytmusic")
AUTH_FILE = os.path.join(CONFIG_DIR, "browser.json")
WEBKIT_COOKIES_FILE = os.path.join(CONFIG_DIR, "webkit-cookies.txt")
COVER_CACHE_DIR = os.path.expanduser("~/.cache/ytmusic-gtk/covers")
YTM_ORIGIN = "https://music.youtube.com"
YTM_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

APP_CSS = """
window {
    background-color: @window_bg_color;
}

.sidebar-pane {
    background-color: alpha(@card_bg_color, 0.55);
    border-right: 1px solid alpha(@borders, 0.5);
}

.lyrics-pane {
    background-color: alpha(@card_bg_color, 0.65);
    border-left: 1px solid alpha(@borders, 0.5);
}

.lyrics-text {
    font-size: 16px;
    line-height: 1.65;
    padding: 4px 2px;
}

.sidebar-section-label {
    font-size: 11px;
    font-weight: 700;
    letter-spacing: 0.6px;
    opacity: 0.6;
}

.track-row {
    border-radius: 10px;
    margin: 2px 6px;
    padding: 4px 6px;
    transition: background-color 150ms ease;
}

.track-row:hover {
    background-color: alpha(@accent_color, 0.08);
}

.track-row:selected {
    background-color: alpha(@accent_color, 0.18);
}

.cover-thumb {
    border-radius: 8px;
    background-color: alpha(@card_bg_color, 0.8);
}

.cover-player {
    border-radius: 10px;
    background-color: alpha(@card_bg_color, 0.9);
    box-shadow: 0 2px 8px rgba(0, 0, 0, 0.25);
}

.player-bar {
    background-color: @headerbar_bg_color;
    border-top: 1px solid alpha(@borders, 0.65);
    padding: 10px 18px 12px 18px;
}

.hero-card {
    border-radius: 16px;
    background: linear-gradient(135deg, alpha(#e62117, 0.18), alpha(@accent_bg_color, 0.10));
    border: 1px solid alpha(@borders, 0.35);
    padding: 20px 24px;
}

.yt-accent-btn {
    background-color: #e62117;
    color: #ffffff;
    font-weight: 600;
}

.yt-accent-btn:hover {
    background-color: #ff3328;
}

.play-fab {
    min-width: 44px;
    min-height: 44px;
    background-color: #e62117;
    color: #ffffff;
}

.play-fab:hover {
    background-color: #ff3328;
}

.slim-scale trough {
    min-height: 4px;
    border-radius: 2px;
}

.slim-scale highlight {
    background-color: #e62117;
    border-radius: 2px;
}

.slim-scale slider {
    min-width: 12px;
    min-height: 12px;
    border-radius: 99px;
}

.pill-badge {
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
    background-color: alpha(#2ec27e, 0.18);
    color: #2ec27e;
}

.pill-badge-warn {
    border-radius: 999px;
    padding: 2px 10px;
    font-size: 11px;
    font-weight: 600;
    background-color: alpha(#f5c211, 0.18);
    color: #e5a50a;
}

.login-hero {
    border-radius: 16px;
    background: linear-gradient(135deg, alpha(#e62117, 0.14), alpha(@card_bg_color, 0.8));
    border: 1px solid alpha(@borders, 0.4);
    padding: 24px;
}

.headers-input {
    font-family: monospace;
    font-size: 12px;
}
"""


def format_time(seconds: float) -> str:
    if seconds < 0:
        seconds = 0
    total = int(seconds)
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def best_thumbnail(thumbnails: list | None) -> str:
    if not thumbnails:
        return ""
    sorted_t = sorted(
        (t for t in thumbnails if isinstance(t, dict) and t.get("url")),
        key=lambda t: t.get("width", 0),
    )
    return sorted_t[-1]["url"] if sorted_t else ""


def build_auth_headers_from_cookies(cookie_dict: dict[str, str], user_agent: str = "") -> dict:
    """Construye browser.json compatible con ytmusicapi a partir de las cookies del navegador."""
    sapisid = (
        cookie_dict.get("SAPISID")
        or cookie_dict.get("__Secure-3PAPISID")
        or cookie_dict.get("__Secure-1PAPISID")
        or ""
    )
    ts = int(time.time())
    digest = hashlib.sha1(f"{ts} {sapisid} {YTM_ORIGIN}".encode("utf-8")).hexdigest()
    cookie_header = "; ".join(f"{k}={v}" for k, v in cookie_dict.items())
    return {
        "Accept": "*/*",
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Authorization": f"SAPISIDHASH {ts}_{digest}",
        "Content-Type": "application/json",
        "Cookie": cookie_header,
        "Origin": YTM_ORIGIN,
        "Referer": f"{YTM_ORIGIN}/",
        "User-Agent": user_agent or YTM_USER_AGENT,
        "X-Goog-AuthUser": "0",
        "X-Origin": YTM_ORIGIN,
    }


def load_cover_async(url: str, callback):
    """Descarga y cachea una carátula en segundo plano y llama callback(Gdk.Texture)."""
    if not url:
        return

    def worker():
        try:
            os.makedirs(COVER_CACHE_DIR, exist_ok=True)
            digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
            path = os.path.join(COVER_CACHE_DIR, f"{digest}.jpg")
            if not os.path.exists(path) or os.path.getsize(path) == 0:
                req = urllib.request.Request(
                    url,
                    headers={"User-Agent": YTM_USER_AGENT},
                )
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = resp.read()
                with open(path, "wb") as f:
                    f.write(data)
            GLib.idle_add(_apply_texture, path, callback)
        except Exception:
            pass

    threading.Thread(target=worker, daemon=True).start()


def _apply_texture(path: str, callback):
    try:
        texture = Gdk.Texture.new_from_filename(path)
        callback(texture)
    except Exception:
        pass
    return False


def clear_listbox(listbox: Gtk.ListBox):
    while (child := listbox.get_first_child()) is not None:
        listbox.remove(child)


def make_cover_widget(size: int, css_class: str = "cover-thumb") -> Gtk.Overlay:
    """Crea un contenedor cuadrado con ícono por defecto y Gtk.Picture encima."""
    overlay = Gtk.Overlay()
    overlay.set_size_request(size, size)
    overlay.set_overflow(Gtk.Overflow.HIDDEN)
    overlay.add_css_class(css_class)

    placeholder = Gtk.Image.new_from_icon_name("audio-x-generic-symbolic")
    placeholder.set_pixel_size(max(18, size // 2))
    placeholder.add_css_class("dim-label")
    overlay.set_child(placeholder)

    picture = Gtk.Picture()
    picture.set_content_fit(Gtk.ContentFit.COVER)
    picture.set_size_request(size, size)
    overlay.add_overlay(picture)
    overlay._picture = picture
    return overlay


class WebKitLoginWindow(Adw.Window):
    """Ventana de inicio de sesión real con Google usando WebKitGTK 6.0."""

    def __init__(self, parent: "AuthDialog", main_win: "YTMusicWindow"):
        super().__init__(
            title="Iniciar sesión en Google",
            transient_for=parent,
            modal=True,
            default_width=920,
            default_height=700,
        )
        self.parent_dialog = parent
        self.main_win = main_win
        self._saved = False
        self._poll_id = None

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()

        self.status_label = Gtk.Label(label="Inicia sesión en YouTube Music…")
        self.status_label.add_css_class("dim-label")
        header.set_title_widget(self.status_label)

        done_btn = Gtk.Button(label="Listo, guardar sesión")
        done_btn.add_css_class("yt-accent-btn")
        done_btn.add_css_class("pill")
        done_btn.connect("clicked", lambda _b: self._check_cookies(manual=True))
        header.pack_end(done_btn)

        toolbar.add_top_bar(header)

        os.makedirs(CONFIG_DIR, exist_ok=True)
        if not os.path.exists(WEBKIT_COOKIES_FILE):
            open(WEBKIT_COOKIES_FILE, "a").close()

        self.session = WebKit.NetworkSession.get_default()
        self.cookie_manager = self.session.get_cookie_manager()
        self.cookie_manager.set_persistent_storage(
            WEBKIT_COOKIES_FILE, WebKit.CookiePersistentStorage.TEXT
        )

        self.webview = WebKit.WebView(network_session=self.session)
        self.webview.set_hexpand(True)
        self.webview.set_vexpand(True)
        self.webview.load_uri(YTM_ORIGIN)
        self.webview.connect("load-changed", self._on_load_changed)

        toolbar.set_content(self.webview)
        self.set_content(toolbar)

        self.connect("close-request", self._on_close)
        self._poll_id = GLib.timeout_add(2000, self._poll_cookies)

    def _on_load_changed(self, _webview, load_event):
        if load_event == WebKit.LoadEvent.FINISHED:
            self._check_cookies(manual=False)

    def _poll_cookies(self) -> bool:
        if self._saved:
            return False
        self._check_cookies(manual=False)
        return True

    def _check_cookies(self, manual: bool = False):
        if self._saved:
            return
        self.cookie_manager.get_cookies(
            YTM_ORIGIN, None, self._on_cookies_ready, manual
        )

    def _on_cookies_ready(self, manager, result, manual):
        if self._saved:
            return
        try:
            cookies = manager.get_cookies_finish(result)
        except Exception as exc:
            if manual:
                self.status_label.set_text(f"No se pudieron leer las cookies: {exc}")
            return

        cookie_dict: dict[str, str] = {}
        for c in cookies:
            name = c.get_name()
            value = c.get_value()
            if name and value:
                cookie_dict[name] = value

        has_auth = any(
            k in cookie_dict for k in ("SAPISID", "__Secure-3PAPISID", "__Secure-1PAPISID")
        )
        if not has_auth:
            if manual:
                self.status_label.set_text(
                    "Aún no detecto tu sesión. Inicia sesión en tu cuenta de Google primero."
                )
            return

        self._saved = True
        if self._poll_id is not None:
            GLib.source_remove(self._poll_id)
            self._poll_id = None

        try:
            ua = self.webview.get_settings().get_user_agent() or YTM_USER_AGENT
        except Exception:
            ua = YTM_USER_AGENT

        headers = build_auth_headers_from_cookies(cookie_dict, user_agent=ua)
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(AUTH_FILE, "w", encoding="utf-8") as f:
            json.dump(headers, f, indent=2)

        self.main_win.toast("¡Sesión de Google conectada! Cargando tus playlists…")
        self.main_win.reload_account()
        self.close()
        self.parent_dialog.close()

    def _on_close(self, _win):
        if self._poll_id is not None:
            GLib.source_remove(self._poll_id)
            self._poll_id = None
        return False


class AuthDialog(Adw.Window):
    """Ventana modal limpia: inicio de sesión con un clic (y opción avanzada oculta)."""

    def __init__(self, parent: "YTMusicWindow", authenticated: bool):
        super().__init__(
            title="Tu cuenta de YouTube Music",
            transient_for=parent,
            modal=True,
            default_width=520,
            default_height=420,
        )
        self.parent_win = parent

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        toolbar.add_top_bar(header)

        scroll = Gtk.ScrolledWindow()
        scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(460)
        clamp.set_margin_top(20)
        clamp.set_margin_bottom(24)
        clamp.set_margin_start(18)
        clamp.set_margin_end(18)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)

        hero = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        hero.add_css_class("login-hero")

        icon_name = "emblem-ok-symbolic" if authenticated else "multimedia-audio-player-symbolic"
        hero_icon = Gtk.Image.new_from_icon_name(icon_name)
        hero_icon.set_pixel_size(44)
        hero.append(hero_icon)

        hero_title = Gtk.Label(
            label="Cuenta conectada" if authenticated else "Conecta tu YouTube Music"
        )
        hero_title.add_css_class("title-2")
        hero.append(hero_title)

        hero_desc = Gtk.Label(
            label=(
                "Tu sesión está guardada en este equipo. Puedes cambiar de cuenta o cerrar sesión cuando quieras."
                if authenticated
                else "Se abrirá la página oficial de Google para que inicies sesión normalmente. Sin copiar códigos ni abrir el inspector."
            )
        )
        hero_desc.set_wrap(True)
        hero_desc.set_justify(Gtk.Justification.CENTER)
        hero_desc.add_css_class("dim-label")
        hero.append(hero_desc)

        if HAS_WEBKIT:
            login_btn = Gtk.Button(
                label="Cambiar cuenta en el navegador" if authenticated else "Iniciar sesión con Google"
            )
            login_btn.add_css_class("yt-accent-btn")
            login_btn.add_css_class("pill")
            login_btn.set_halign(Gtk.Align.CENTER)
            login_btn.connect("clicked", self.on_open_browser_login)
            hero.append(login_btn)
        else:
            no_wk = Gtk.Label(
                label=(
                    "No se encontró WebKitGTK 6.0 en este sistema. "
                    "Instálalo con: sudo zypper install typelib-1_0-WebKit-6_0"
                )
            )
            no_wk.set_wrap(True)
            no_wk.add_css_class("dim-label")
            hero.append(no_wk)

        if authenticated:
            logout_btn = Gtk.Button(label="Cerrar sesión")
            logout_btn.add_css_class("destructive-action")
            logout_btn.add_css_class("pill")
            logout_btn.set_halign(Gtk.Align.CENTER)
            logout_btn.connect("clicked", self.on_logout)
            hero.append(logout_btn)

        content.append(hero)

        expander = Gtk.Expander(label="Opciones avanzadas (importar browser.json)")
        adv_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        adv_box.set_margin_top(10)

        text_frame = Gtk.Frame()
        text_scroll = Gtk.ScrolledWindow()
        text_scroll.set_min_content_height(110)
        self.text_view = Gtk.TextView()
        self.text_view.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
        self.text_view.set_top_margin(8)
        self.text_view.set_bottom_margin(8)
        self.text_view.set_left_margin(8)
        self.text_view.set_right_margin(8)
        self.text_view.add_css_class("headers-input")
        text_scroll.set_child(self.text_view)
        text_frame.set_child(text_scroll)
        adv_box.append(text_frame)

        btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_row.set_halign(Gtk.Align.END)

        import_btn = Gtk.Button(label="Importar archivo…")
        import_btn.connect("clicked", self.on_import_json)
        btn_row.append(import_btn)

        save_btn = Gtk.Button(label="Guardar encabezados")
        save_btn.connect("clicked", self.on_connect_manual)
        btn_row.append(save_btn)

        adv_box.append(btn_row)
        expander.set_child(adv_box)
        content.append(expander)

        self.error_label = Gtk.Label(label="")
        self.error_label.set_wrap(True)
        self.error_label.set_xalign(0)
        self.error_label.add_css_class("error")
        content.append(self.error_label)

        clamp.set_child(content)
        scroll.set_child(clamp)
        toolbar.set_content(scroll)
        self.set_content(toolbar)

    def on_open_browser_login(self, _btn):
        win = WebKitLoginWindow(self, self.parent_win)
        win.present()

    def on_connect_manual(self, _btn):
        buf = self.text_view.get_buffer()
        start, end = buf.get_bounds()
        raw = buf.get_text(start, end, True).strip()
        if not raw:
            self.error_label.set_text("Pega los encabezados o importa un archivo browser.json.")
            return

        os.makedirs(CONFIG_DIR, exist_ok=True)
        try:
            if raw.startswith("{"):
                parsed = json.loads(raw)
                with open(AUTH_FILE, "w", encoding="utf-8") as f:
                    json.dump(parsed, f, indent=2)
            else:
                ytm_setup(filepath=AUTH_FILE, headers_raw=raw)
        except Exception as exc:
            self.error_label.set_text(f"No se pudo guardar: {exc}")
            return

        self.parent_win.toast("Cuenta guardada. Cargando tus playlists…")
        self.parent_win.reload_account()
        self.close()

    def on_import_json(self, _btn):
        dialog = Gtk.FileDialog(title="Seleccionar browser.json")
        flt = Gtk.FileFilter()
        flt.set_name("Archivos JSON (*.json)")
        flt.add_pattern("*.json")
        filters = Gio.ListStore.new(Gtk.FileFilter)
        filters.append(flt)
        dialog.set_filters(filters)

        def on_done(dlg, res):
            try:
                gfile = dlg.open_finish(res)
                src_path = gfile.get_path()
                with open(src_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                os.makedirs(CONFIG_DIR, exist_ok=True)
                with open(AUTH_FILE, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                self.parent_win.toast("Archivo importado. Conectando…")
                self.parent_win.reload_account()
                self.close()
            except GLib.Error:
                pass
            except Exception as exc:
                self.error_label.set_text(f"Error al importar archivo: {exc}")

        dialog.open(self, None, on_done)

    def on_logout(self, _btn):
        for path in (AUTH_FILE, WEBKIT_COOKIES_FILE):
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass
        if HAS_WEBKIT:
            try:
                session = WebKit.NetworkSession.get_default()
                session.get_website_data_manager().clear(
                    WebKit.WebsiteDataTypes.COOKIES, 0, None, None
                )
            except Exception:
                pass
        self.parent_win.toast("Sesión cerrada.")
        self.parent_win.reload_account()
        self.close()


class YTMusicWindow(Adw.ApplicationWindow):
    def __init__(self, app: Adw.Application):
        super().__init__(application=app, title="YouTube Music")
        self.set_default_size(1240, 760)
        self.app = app

        # Estado
        self.yt = None
        self.authenticated = False
        self.tracks: list[dict] = []
        self.play_queue: list[dict] = []
        self.active_track: dict | None = None
        self._media_ready = False
        self._media_loading = False
        self.current_index: int = -1
        self.current_video_id: str = ""
        self.is_playing: bool = False
        self.shuffle_enabled: bool = False
        self.repeat_mode: int = 0  # 0=off, 1=lista, 2=una canción
        self._updating_seek: bool = False
        self._play_token: int = 0
        self._lyrics_cache: dict[str, tuple[str, str]] = {}
        self._visible_playlist_id = None
        self._account_generation = 0
        self.library_actions = LibraryActions(self)

        # GStreamer
        Gst.init(None)
        self.player = (
            Gst.ElementFactory.make("playbin3", "player")
            or Gst.ElementFactory.make("playbin", "player")
        )
        if self.player is None:
            raise RuntimeError(
                "No se pudo inicializar GStreamer. Instala gstreamer y gstreamer-plugins-base."
            )
        self.player.set_property("volume", 0.85)
        bus = self.player.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self.on_gst_message)

        self._load_css()
        self._build_ui()
        self._install_shortcuts()
        self.connect("close-request", self.on_close_request)

        GLib.timeout_add(450, self._update_progress)
        self.reload_account()
        self.media_controls = MediaControls(self, Gst)

    def _load_css(self):
        provider = Gtk.CssProvider()
        provider.load_from_data(APP_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            Gdk.Display.get_default(),
            provider,
            Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
        )

    def _build_ui(self):
        self.toast_overlay = Adw.ToastOverlay()
        root_toolbar = Adw.ToolbarView()

        # --- Header bar ---
        header = Adw.HeaderBar()

        brand_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        brand_icon = Gtk.Image.new_from_icon_name("multimedia-audio-player-symbolic")
        brand_title = Gtk.Label(label="Music")
        brand_title.add_css_class("title-4")
        brand_box.append(brand_icon)
        brand_box.append(brand_title)
        header.pack_start(brand_box)

        self.refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
        self.refresh_btn.set_tooltip_text("Recargar biblioteca")
        self.refresh_btn.connect("clicked", lambda _b: self.reload_account())
        header.pack_start(self.refresh_btn)

        self.search_entry = Gtk.SearchEntry()
        self.search_entry.set_placeholder_text("Buscar canciones, artistas o álbumes… (Ctrl+F)")
        self.search_entry.set_size_request(380, -1)
        self.search_entry.connect("activate", self.on_search_activate)
        header.set_title_widget(self.search_entry)

        theme_btn = Gtk.Button(icon_name="weather-clear-night-symbolic")
        theme_btn.set_tooltip_text("Cambiar tema claro / oscuro")
        theme_btn.connect("clicked", self.on_toggle_theme)
        header.pack_end(theme_btn)

        self.account_btn = Gtk.Button(label="Iniciar sesión")
        self.account_btn.add_css_class("yt-accent-btn")
        self.account_btn.add_css_class("pill")
        self.account_btn.connect("clicked", self.on_open_auth_dialog)
        header.pack_end(self.account_btn)

        root_toolbar.add_top_bar(header)

        # --- Contenedor principal: Sidebar | Centro | Panel de Letra ---
        outer_paned = Gtk.Paned(orientation=Gtk.Orientation.HORIZONTAL)
        outer_paned.set_position(255)
        outer_paned.set_shrink_start_child(False)
        outer_paned.set_shrink_end_child(False)

        # Sidebar izquierda
        sidebar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        sidebar.add_css_class("sidebar-pane")
        sidebar.set_margin_top(10)
        sidebar.set_margin_bottom(10)
        sidebar.set_margin_start(8)
        sidebar.set_margin_end(8)

        self.status_badge = Gtk.Label(label="Sin sesión")
        self.status_badge.set_xalign(0)
        self.status_badge.set_margin_start(8)
        self.status_badge.add_css_class("pill-badge-warn")
        badge_wrap = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        badge_wrap.append(self.status_badge)
        sidebar.append(badge_wrap)

        nav_label = Gtk.Label(label="EXPLORAR")
        nav_label.set_xalign(0)
        nav_label.set_margin_start(10)
        nav_label.set_margin_top(6)
        nav_label.add_css_class("sidebar-section-label")
        sidebar.append(nav_label)

        self.nav_list = Gtk.ListBox()
        self.nav_list.add_css_class("navigation-sidebar")
        self.nav_list.connect("row-activated", self.on_sidebar_activated)
        self.nav_list.append(
            self._make_sidebar_row("Inicio y tendencias", "go-home-symbolic", "__HOME__")
        )
        self.nav_list.append(
            self._make_sidebar_row("Top canciones", "starred-symbolic", "__CHARTS__")
        )
        sidebar.append(self.nav_list)

        pl_label = Gtk.Label(label="TU BIBLIOTECA")
        pl_label.set_xalign(0)
        pl_label.set_margin_top(10)
        pl_label.set_margin_start(10)
        pl_label.add_css_class("sidebar-section-label")
        library_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        pl_label.set_hexpand(True)
        library_header.append(pl_label)
        library_header.append(self.library_actions.make_new_button())
        sidebar.append(library_header)

        self.playlist_list = Gtk.ListBox()
        self.playlist_list.add_css_class("navigation-sidebar")
        self.playlist_list.connect("row-activated", self.on_sidebar_activated)

        pl_scroll = Gtk.ScrolledWindow()
        pl_scroll.set_vexpand(True)
        pl_scroll.set_child(self.playlist_list)
        sidebar.append(pl_scroll)

        outer_paned.set_start_child(sidebar)

        # Panel central + Panel derecho (Letra) usando Adw.OverlaySplitView-style Box
        center_and_lyrics = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
        center_and_lyrics.set_hexpand(True)

        # Área central
        content_scroll = Gtk.ScrolledWindow()
        content_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content_scroll.set_hexpand(True)

        clamp = Adw.Clamp()
        clamp.set_maximum_size(920)
        clamp.set_margin_top(16)
        clamp.set_margin_bottom(20)
        clamp.set_margin_start(20)
        clamp.set_margin_end(20)

        right_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)

        hero = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        hero.add_css_class("hero-card")

        hero_text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        hero_text.set_hexpand(True)
        self.section_title = Gtk.Label(label="Cargando música…")
        self.section_title.set_xalign(0)
        self.section_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.section_title.add_css_class("title-1")

        self.section_subtitle = Gtk.Label(label="Conectando con YouTube Music")
        self.section_subtitle.set_xalign(0)
        self.section_subtitle.add_css_class("dim-label")

        hero_text.append(self.section_title)
        hero_text.append(self.section_subtitle)
        hero.append(hero_text)

        hero_actions = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        hero_actions.set_valign(Gtk.Align.CENTER)

        self.spinner = Gtk.Spinner()
        hero_actions.append(self.spinner)

        play_all_btn = Gtk.Button(label="Reproducir")
        play_all_btn.add_css_class("yt-accent-btn")
        play_all_btn.add_css_class("pill")
        play_all_btn.connect("clicked", self.on_play_all)
        hero_actions.append(play_all_btn)

        shuffle_all_btn = Gtk.Button(icon_name="media-playlist-shuffle-symbolic")
        shuffle_all_btn.set_tooltip_text("Reproducir en aleatorio")
        shuffle_all_btn.add_css_class("circular")
        shuffle_all_btn.connect("clicked", self.on_shuffle_all)
        hero_actions.append(shuffle_all_btn)

        hero.append(hero_actions)
        right_box.append(hero)

        self.track_list = Gtk.ListBox()
        self.track_list.set_selection_mode(Gtk.SelectionMode.SINGLE)
        self.track_list.add_css_class("boxed-list")
        self.track_list.connect("row-activated", self.on_track_activated)
        right_box.append(self.track_list)

        clamp.set_child(right_box)
        content_scroll.set_child(clamp)
        center_and_lyrics.append(content_scroll)

        # Panel lateral derecho: Letra de YouTube Music (toggleable)
        self.lyrics_revealer = Gtk.Revealer()
        self.lyrics_revealer.set_transition_type(Gtk.RevealerTransitionType.SLIDE_LEFT)
        self.lyrics_revealer.set_transition_duration(220)
        self.lyrics_revealer.set_reveal_child(False)

        lyrics_pane = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
        lyrics_pane.add_css_class("lyrics-pane")
        lyrics_pane.set_size_request(350, -1)
        lyrics_pane.set_margin_top(14)
        lyrics_pane.set_margin_bottom(14)
        lyrics_pane.set_margin_start(16)
        lyrics_pane.set_margin_end(16)

        lyrics_header = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        lyrics_heading = Gtk.Label(label="Letra")
        lyrics_heading.set_xalign(0)
        lyrics_heading.set_hexpand(True)
        lyrics_heading.add_css_class("title-2")
        lyrics_header.append(lyrics_heading)

        self.lyrics_spinner = Gtk.Spinner()
        lyrics_header.append(self.lyrics_spinner)

        close_lyrics_btn = Gtk.Button(icon_name="window-close-symbolic")
        close_lyrics_btn.add_css_class("flat")
        close_lyrics_btn.add_css_class("circular")
        close_lyrics_btn.set_tooltip_text("Ocultar letra")
        close_lyrics_btn.connect("clicked", lambda _b: self.lyrics_btn.set_active(False))
        lyrics_header.append(close_lyrics_btn)
        lyrics_pane.append(lyrics_header)

        self.lyrics_track_label = Gtk.Label(label="Reproduce una canción")
        self.lyrics_track_label.set_xalign(0)
        self.lyrics_track_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.lyrics_track_label.add_css_class("dim-label")
        self.lyrics_track_label.add_css_class("caption")
        lyrics_pane.append(self.lyrics_track_label)

        lyrics_scroll = Gtk.ScrolledWindow()
        lyrics_scroll.set_vexpand(True)
        lyrics_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

        lyrics_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
        lyrics_inner.set_margin_top(6)
        lyrics_inner.set_margin_bottom(12)

        self.lyrics_label = Gtk.Label(
            label="Aquí aparecerá la letra obtenida directamente de YouTube Music."
        )
        self.lyrics_label.set_wrap(True)
        self.lyrics_label.set_xalign(0)
        self.lyrics_label.set_yalign(0)
        self.lyrics_label.set_selectable(True)
        self.lyrics_label.add_css_class("lyrics-text")
        lyrics_inner.append(self.lyrics_label)

        self.lyrics_source_label = Gtk.Label(label="")
        self.lyrics_source_label.set_xalign(0)
        self.lyrics_source_label.add_css_class("dim-label")
        self.lyrics_source_label.add_css_class("caption")
        lyrics_inner.append(self.lyrics_source_label)

        lyrics_scroll.set_child(lyrics_inner)
        lyrics_pane.append(lyrics_scroll)

        self.lyrics_revealer.set_child(lyrics_pane)
        center_and_lyrics.append(self.lyrics_revealer)

        outer_paned.set_end_child(center_and_lyrics)
        root_toolbar.set_content(outer_paned)

        # --- Barra inferior de reproducción ---
        player_bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        player_bar.add_css_class("player-bar")

        progress_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        self.elapsed_label = Gtk.Label(label="0:00")
        self.elapsed_label.add_css_class("numeric")
        self.elapsed_label.add_css_class("caption")

        self.seek_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 0.5)
        self.seek_scale.set_draw_value(False)
        self.seek_scale.set_hexpand(True)
        self.seek_scale.add_css_class("slim-scale")
        self.seek_scale.connect("value-changed", self.on_seek_changed)

        self.duration_label = Gtk.Label(label="0:00")
        self.duration_label.add_css_class("numeric")
        self.duration_label.add_css_class("caption")

        progress_row.append(self.elapsed_label)
        progress_row.append(self.seek_scale)
        progress_row.append(self.duration_label)
        player_bar.append(progress_row)

        controls_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=14)

        now_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        now_box.set_hexpand(True)
        self.now_cover = make_cover_widget(52, "cover-player")
        now_box.append(self.now_cover)

        info_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        info_box.set_valign(Gtk.Align.CENTER)
        info_box.set_hexpand(True)
        self.now_title = Gtk.Label(label="Elige una canción")
        self.now_title.set_xalign(0)
        self.now_title.set_ellipsize(Pango.EllipsizeMode.END)
        self.now_title.add_css_class("heading")

        self.now_artist = Gtk.Label(label="YouTube Music nativo para GNOME")
        self.now_artist.set_xalign(0)
        self.now_artist.set_ellipsize(Pango.EllipsizeMode.END)
        self.now_artist.add_css_class("dim-label")
        self.now_artist.add_css_class("caption")

        info_box.append(self.now_title)
        info_box.append(self.now_artist)
        now_box.append(info_box)
        controls_row.append(now_box)

        btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        btn_box.set_valign(Gtk.Align.CENTER)

        self.shuffle_btn = Gtk.ToggleButton(icon_name="media-playlist-shuffle-symbolic")
        self.shuffle_btn.set_tooltip_text("Aleatorio")
        self.shuffle_btn.add_css_class("flat")
        self.shuffle_btn.add_css_class("circular")
        self.shuffle_btn.connect("toggled", self.on_shuffle_toggled)

        self.prev_btn = Gtk.Button(icon_name="media-skip-backward-symbolic")
        self.prev_btn.add_css_class("flat")
        self.prev_btn.add_css_class("circular")
        self.prev_btn.connect("clicked", self.on_prev_clicked)

        self.play_btn = Gtk.Button(icon_name="media-playback-start-symbolic")
        self.play_btn.add_css_class("circular")
        self.play_btn.add_css_class("play-fab")
        self.play_btn.connect("clicked", self.on_play_pause_clicked)

        self.next_btn = Gtk.Button(icon_name="media-skip-forward-symbolic")
        self.next_btn.add_css_class("flat")
        self.next_btn.add_css_class("circular")
        self.next_btn.connect("clicked", self.on_next_clicked)

        self.repeat_btn = Gtk.Button(icon_name="media-playlist-repeat-symbolic")
        self.repeat_btn.set_tooltip_text("Repetir: desactivado")
        self.repeat_btn.add_css_class("flat")
        self.repeat_btn.add_css_class("circular")
        self.repeat_btn.connect("clicked", self.on_repeat_clicked)

        like_button, list_button = self.library_actions.make_player_buttons()
        btn_box.append(like_button)
        btn_box.append(list_button)
        btn_box.append(self.shuffle_btn)
        btn_box.append(self.prev_btn)
        btn_box.append(self.play_btn)
        btn_box.append(self.next_btn)
        btn_box.append(self.repeat_btn)
        controls_row.append(btn_box)

        right_ctrl = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        right_ctrl.set_valign(Gtk.Align.CENTER)

        # Botón para mostrar/ocultar la letra (Ctrl+L)
        self.lyrics_btn = Gtk.ToggleButton(label="Letra")
        self.lyrics_btn.set_tooltip_text("Mostrar / ocultar letra (Ctrl+L)")
        self.lyrics_btn.add_css_class("flat")
        self.lyrics_btn.add_css_class("pill")
        self.lyrics_btn.connect("toggled", self.on_lyrics_toggled)
        right_ctrl.append(self.lyrics_btn)

        vol_icon = Gtk.Image.new_from_icon_name("audio-volume-high-symbolic")
        self.vol_scale = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0.0, 1.0, 0.05)
        self.vol_scale.set_value(0.85)
        self.vol_scale.set_draw_value(False)
        self.vol_scale.set_size_request(96, -1)
        self.vol_scale.add_css_class("slim-scale")
        self.vol_scale.connect("value-changed", self.on_volume_changed)

        quit_btn = Gtk.Button(icon_name="application-exit-symbolic")
        quit_btn.set_tooltip_text("Cerrar por completo")
        quit_btn.add_css_class("flat")
        quit_btn.connect("clicked", self.on_quit_clicked)

        right_ctrl.append(vol_icon)
        right_ctrl.append(self.vol_scale)
        right_ctrl.append(quit_btn)
        controls_row.append(right_ctrl)

        player_bar.append(controls_row)
        root_toolbar.add_bottom_bar(player_bar)

        self.toast_overlay.set_child(root_toolbar)
        self.set_content(self.toast_overlay)

    def _install_shortcuts(self):
        ctrl = Gtk.EventControllerKey()
        ctrl.connect("key-pressed", self.on_key_pressed)
        self.add_controller(ctrl)

    def on_key_pressed(self, _ctrl, keyval, _keycode, state):
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval == Gdk.KEY_f:
            self.search_entry.grab_focus()
            return True
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval == Gdk.KEY_l:
            self.lyrics_btn.set_active(not self.lyrics_btn.get_active())
            return True
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval == Gdk.KEY_Right:
            self.on_next_clicked(None)
            return True
        if (state & Gdk.ModifierType.CONTROL_MASK) and keyval == Gdk.KEY_Left:
            self.on_prev_clicked(None)
            return True
        if keyval == Gdk.KEY_space and not self.search_entry.has_focus():
            self.on_play_pause_clicked(None)
            return True
        return False

    def toast(self, message: str):
        t = Adw.Toast(title=message)
        t.set_timeout(3)
        self.toast_overlay.add_toast(t)

    def _make_sidebar_row(self, title: str, icon_name: str, playlist_id: str) -> Gtk.ListBoxRow:
        row = Gtk.ListBoxRow()
        row.playlist_id = playlist_id
        row.playlist_title = title

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        box.set_margin_top(6)
        box.set_margin_bottom(6)
        box.set_margin_start(6)
        box.set_margin_end(6)

        icon = Gtk.Image.new_from_icon_name(icon_name)
        icon.add_css_class("dim-label")
        lbl = Gtk.Label(label=title)
        lbl.set_xalign(0)
        lbl.set_ellipsize(Pango.EllipsizeMode.END)
        lbl.set_hexpand(True)

        box.append(icon)
        box.append(lbl)
        row.set_child(box)
        return row

    def on_toggle_theme(self, _btn):
        mgr = Adw.StyleManager.get_default()
        if mgr.get_dark():
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_LIGHT)
        else:
            mgr.set_color_scheme(Adw.ColorScheme.FORCE_DARK)

    def on_open_auth_dialog(self, _btn):
        dlg = AuthDialog(self, self.authenticated)
        dlg.present()

    # --- Panel de Letra (desde YouTube Music) ---

    def on_lyrics_toggled(self, btn: Gtk.ToggleButton):
        show = btn.get_active()
        self.lyrics_revealer.set_reveal_child(show)
        if show and self.current_video_id:
            self._load_lyrics_for_current()

    def _load_lyrics_for_current(self):
        vid = self.current_video_id
        if not vid or self.yt is None:
            return
        if self.active_track:
            t = self.active_track
            self.lyrics_track_label.set_text(f"{t['title']} — {t['artist']}")

        if vid in self._lyrics_cache:
            text, source = self._lyrics_cache[vid]
            self._apply_lyrics(vid, text, source)
            return

        self.lyrics_spinner.start()
        self.lyrics_label.set_text("Buscando letra en YouTube Music…")
        self.lyrics_source_label.set_text("")
        threading.Thread(target=self._fetch_lyrics_worker, args=(vid,), daemon=True).start()

    def _fetch_lyrics_worker(self, video_id: str):
        text = ""
        source = ""
        try:
            watch = self.yt.get_watch_playlist(videoId=video_id)
            browse_id = watch.get("lyrics")
            if browse_id:
                data = self.yt.get_lyrics(browse_id)
                if isinstance(data, dict):
                    text = (data.get("lyrics") or "").strip()
                    source = (data.get("source") or "").strip()
        except Exception as exc:
            text = f"No se pudo cargar la letra: {exc}"

        if not text:
            text = "YouTube Music no tiene letra disponible para esta canción."

        self._lyrics_cache[video_id] = (text, source)
        GLib.idle_add(self._apply_lyrics, video_id, text, source)

    def _apply_lyrics(self, video_id: str, text: str, source: str):
        if video_id != self.current_video_id:
            return
        self.lyrics_spinner.stop()
        self.lyrics_label.set_text(text)
        self.lyrics_source_label.set_text(source if source else "")

    # --- Carga de cuenta, inicio y playlists ---

    def reload_account(self):
        self._account_generation += 1
        generation = self._account_generation
        self.authenticated = False
        self._visible_playlist_id = None
        self.library_actions.reset()
        self.spinner.start()
        threading.Thread(target=self._init_ytmusic, args=(generation,), daemon=True).start()

    def _init_ytmusic(self, generation):
        playlists = []
        auth_ok = False
        auth_error = None
        client = None
        try:
            if os.path.exists(AUTH_FILE):
                client = YTMusic(AUTH_FILE)
                playlists = client.get_library_playlists(limit=None)
                auth_ok = True
            else:
                client = YTMusic()
        except Exception:
            auth_error = "No se pudo conectar la cuenta."
            try:
                client = YTMusic()
            except Exception:
                pass
        GLib.idle_add(self._finish_account_reload, generation, client, auth_ok, playlists, auth_error)

    def _finish_account_reload(self, generation, client, auth_ok, playlists, auth_error):
        if generation != self._account_generation:
            return False
        self.yt = client
        self.authenticated = auth_ok
        self._update_account_ui(auth_ok, playlists, auth_error)
        if client is not None:
            threading.Thread(target=self._fetch_home_tracks, daemon=True).start()
        else:
            self.spinner.stop()
            self.toast("No se pudo iniciar el cliente de YouTube Music.")
        return False

    def _update_account_ui(self, auth_ok: bool, playlists: list, auth_error: str | None):
        clear_listbox(self.playlist_list)
        self.library_actions.set_playlists(playlists if auth_ok else [])

        if auth_ok:
            self.status_badge.set_text("Cuenta conectada")
            self.status_badge.remove_css_class("pill-badge-warn")
            self.status_badge.add_css_class("pill-badge")
            self.account_btn.set_label("Cuenta")

            self.playlist_list.append(
                self._make_sidebar_row(
                    "Música que me gusta", "emblem-favorite-symbolic", "__LIKED__"
                )
            )
            for pl in playlists:
                pl_id = pl.get("playlistId")
                title = pl.get("title", "Sin título")
                if not pl_id or pl_id == "LM":
                    continue
                self.playlist_list.append(
                    self._make_sidebar_row(title, "view-list-symbolic", pl_id)
                )
        else:
            self.status_badge.set_text("Sin sesión")
            self.status_badge.remove_css_class("pill-badge")
            self.status_badge.add_css_class("pill-badge-warn")
            self.account_btn.set_label("Iniciar sesión")

            hint_row = self._make_sidebar_row(
                "Iniciar sesión con Google", "avatar-default-symbolic", "__CONNECT__"
            )
            self.playlist_list.append(hint_row)

            if auth_error:
                self.toast("La sesión guardada expiró. Vuelve a iniciar sesión.")

    def on_sidebar_activated(self, _listbox, row):
        pl_id = row.playlist_id
        pl_title = row.playlist_title
        if pl_id == "__CONNECT__":
            self.on_open_auth_dialog(None)
            return

        self._visible_playlist_id = None
        self.spinner.start()
        self.section_title.set_text(pl_title)
        self.section_subtitle.set_text("Cargando canciones…")

        if pl_id == "__HOME__":
            threading.Thread(target=self._fetch_home_tracks, daemon=True).start()
        elif pl_id == "__CHARTS__":
            threading.Thread(target=self._fetch_charts, daemon=True).start()
        else:
            threading.Thread(
                target=self._fetch_playlist, args=(pl_id, pl_title), daemon=True
            ).start()

    def _fetch_home_tracks(self):
        try:
            sections = self.yt.get_home(limit=4)
            raw = []
            for sec in sections:
                for item in sec.get("contents", []):
                    if isinstance(item, dict) and item.get("videoId"):
                        raw.append(item)
            if not raw:
                raw = self.yt.search("top hits global", filter="songs", limit=25)
            parsed = self._normalize_tracks(raw)
            GLib.idle_add(
                self._populate_tracks,
                "Inicio",
                "Recomendaciones y tendencias de YouTube Music",
                parsed,
            )
        except Exception as exc:
            GLib.idle_add(self._on_list_error, f"No se pudo cargar Inicio: {exc}")

    def _fetch_charts(self):
        try:
            charts = self.yt.get_charts()
            videos = (charts.get("videos") or {}).get("items", [])
            trending = (charts.get("trending") or {}).get("items", [])
            raw = videos + trending
            if not raw:
                raw = self.yt.search("top music 2026", filter="songs", limit=25)
            parsed = self._normalize_tracks(raw)
            GLib.idle_add(
                self._populate_tracks,
                "Top canciones",
                "Lo más escuchado en YouTube Music",
                parsed,
            )
        except Exception as exc:
            GLib.idle_add(self._on_list_error, f"No se pudieron cargar los éxitos: {exc}")

    def _fetch_playlist(self, playlist_id: str, title: str):
        try:
            if playlist_id == "__LIKED__":
                data = self.yt.get_liked_songs(limit=100)
            else:
                data = self.yt.get_playlist(playlist_id, limit=100)
            raw = data.get("tracks", [])
            parsed = self._normalize_tracks(raw)
            if playlist_id == "__LIKED__":
                for track in parsed:
                    track["likeStatus"] = "LIKE"
            GLib.idle_add(
                self._populate_tracks,
                title,
                f"{len(parsed)} canciones en esta lista",
                parsed,
                playlist_id,
            )
        except Exception as exc:
            GLib.idle_add(self._on_list_error, f"Error cargando playlist: {exc}")

    def on_search_activate(self, entry: Gtk.SearchEntry):
        query = entry.get_text().strip()
        if not query or self.yt is None:
            return
        self._visible_playlist_id = None
        self.spinner.start()
        self.section_title.set_text(f"«{query}»")
        self.section_subtitle.set_text("Buscando en YouTube Music…")
        threading.Thread(target=self._run_search, args=(query,), daemon=True).start()

    def _run_search(self, query: str):
        try:
            results = self.yt.search(query, filter="songs", limit=30)
            parsed = self._normalize_tracks(results)
            GLib.idle_add(
                self._populate_tracks,
                f"Resultados para «{query}»",
                f"{len(parsed)} canciones encontradas",
                parsed,
            )
        except Exception as exc:
            GLib.idle_add(self._on_list_error, f"Error en búsqueda: {exc}")

    def _on_list_error(self, message: str):
        self.spinner.stop()
        self.section_subtitle.set_text(message)
        self.toast(message)

    def _normalize_tracks(self, raw_tracks: list[dict]) -> list[dict]:
        seen = set()
        items = []
        for t in raw_tracks:
            video_id = t.get("videoId")
            if not video_id or video_id in seen:
                continue
            seen.add(video_id)
            artists = ", ".join(
                a.get("name", "") for a in t.get("artists", []) if isinstance(a, dict) and a.get("name")
            )
            album = ""
            if isinstance(t.get("album"), dict):
                album = t["album"].get("name", "")
            items.append(
                {
                    "videoId": video_id,
                    "title": t.get("title", "Sin título"),
                    "artist": artists or "Artista desconocido",
                    "album": album,
                    "duration": t.get("duration", ""),
                    "likeStatus": t.get("likeStatus"),
                    "cover": best_thumbnail(t.get("thumbnails")),
                }
            )
        return items

    def _populate_tracks(self, heading: str, subtitle: str, tracks: list[dict], playlist_id=None):
        self.spinner.stop()
        self._visible_playlist_id = playlist_id
        self.tracks = tracks
        self.library_actions.reset_rows()
        self.library_actions.observe(tracks)
        self.section_title.set_text(heading)
        self.section_subtitle.set_text(subtitle)
        clear_listbox(self.track_list)

        for idx, track in enumerate(tracks):
            row = Gtk.ListBoxRow()
            row.track_index = idx
            row.add_css_class("track-row")

            hbox = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            hbox.set_margin_top(6)
            hbox.set_margin_bottom(6)
            hbox.set_margin_start(8)
            hbox.set_margin_end(10)

            cover = make_cover_widget(46, "cover-thumb")
            hbox.append(cover)
            if track["cover"]:
                load_cover_async(track["cover"], cover._picture.set_paintable)

            vbox = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            vbox.set_hexpand(True)
            vbox.set_valign(Gtk.Align.CENTER)

            t_lbl = Gtk.Label(label=track["title"])
            t_lbl.set_xalign(0)
            t_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            t_lbl.add_css_class("heading")

            sub_parts = [track["artist"]]
            if track["album"]:
                sub_parts.append(track["album"])
            a_lbl = Gtk.Label(label=" • ".join(sub_parts))
            a_lbl.set_xalign(0)
            a_lbl.set_ellipsize(Pango.EllipsizeMode.END)
            a_lbl.add_css_class("dim-label")
            a_lbl.add_css_class("caption")

            vbox.append(t_lbl)
            vbox.append(a_lbl)
            hbox.append(vbox)

            if track["duration"]:
                d_lbl = Gtk.Label(label=track["duration"])
                d_lbl.add_css_class("dim-label")
                d_lbl.add_css_class("numeric")
                d_lbl.add_css_class("caption")
                hbox.append(d_lbl)

            self.library_actions.add_row_buttons(hbox, track)
            row.set_child(hbox)
            self.track_list.append(row)
            if self.active_track and track["videoId"] == self.active_track.get("videoId"):
                self.track_list.select_row(row)

    # --- Reproducción con yt-dlp + GStreamer ---

    def on_play_all(self, _btn):
        if self.tracks:
            self.play_queue = list(self.tracks)
            self._play_index(0)

    def on_shuffle_all(self, _btn):
        if not self.tracks:
            return
        self.shuffle_enabled = True
        self.shuffle_btn.set_active(True)
        self.play_queue = list(self.tracks)
        self._play_index(random.randrange(len(self.play_queue)))

    def on_track_activated(self, _listbox, row):
        self.play_queue = list(self.tracks)
        self._play_index(row.track_index)

    def _play_index(self, index: int):
        if not (0 <= index < len(self.play_queue)):
            return
        self.current_index = index
        track = self.play_queue[index]
        self.active_track = track
        self.library_actions.refresh()
        self._media_ready = False
        self._media_loading = True
        self.current_video_id = track["videoId"]
        self._play_token += 1
        token = self._play_token

        self.player.set_state(Gst.State.NULL)
        self.is_playing = False
        self.play_btn.set_icon_name("media-playback-start-symbolic")
        self.now_title.set_text(track["title"])
        self.now_artist.set_text(f"{track['artist']} — Cargando audio…")
        self.elapsed_label.set_text("0:00")
        self.duration_label.set_text(track["duration"] or "0:00")
        self._updating_seek = True
        self.seek_scale.set_value(0)
        self._updating_seek = False
        self.spinner.start()

        if track["cover"]:
            load_cover_async(track["cover"], self.now_cover._picture.set_paintable)

        visible_index = next((i for i,t in enumerate(self.tracks)
                              if t["videoId"] == track["videoId"]), -1)
        if visible_index >= 0:
            row = self.track_list.get_row_at_index(visible_index)
            if row:
                self.track_list.select_row(row)
        else:
            self.track_list.unselect_all()

        if self.lyrics_revealer.get_reveal_child():
            self._load_lyrics_for_current()

        threading.Thread(
            target=self._resolve_and_play, args=(track, token), daemon=True
        ).start()

    def _resolve_and_play(self, track: dict, token: int):
        url = f"https://music.youtube.com/watch?v={track['videoId']}"
        ydl_opts = {
            "format": "bestaudio/best",
            "quiet": True,
            "no_warnings": True,
            "noplaylist": True,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)
                stream_url = info["url"]
            GLib.idle_add(self._start_playback, track, stream_url, token)
        except Exception as exc:
            GLib.idle_add(
                self._on_playback_error,
                f"No se pudo obtener el audio: {exc}",
                token,
            )

    def _start_playback(self, track: dict, stream_url: str, token: int):
        if token != self._play_token:
            return
        self.spinner.stop()
        self.player.set_state(Gst.State.NULL)
        self.player.set_property("uri", stream_url)
        self._media_loading = False
        result = self.player.set_state(Gst.State.PLAYING)
        if result == Gst.StateChangeReturn.FAILURE:
            self._on_playback_error("No se pudo iniciar la reproducción.", token)
            return
        self._media_ready = True
        self.is_playing = True
        self.play_btn.set_icon_name("media-playback-pause-symbolic")
        self.now_title.set_text(track["title"])
        self.now_artist.set_text(track["artist"])

    def _on_playback_error(self, message: str, token: int):
        if token != self._play_token:
            return
        self.spinner.stop()
        self._media_loading = False
        self._media_ready = False
        self.is_playing = False
        self.play_btn.set_icon_name("media-playback-start-symbolic")
        self.now_artist.set_text(message)
        self.toast(message)

    def on_play_pause_clicked(self, _btn):
        if self._media_loading:
            return
        if not self._media_ready:
            if not self.play_queue:
                self.play_queue = list(self.tracks)
            if self.play_queue:
                self._play_index(max(0, self.current_index))
            return
        if self.is_playing:
            self.player.set_state(Gst.State.PAUSED)
            self.is_playing = False
            self.play_btn.set_icon_name("media-playback-start-symbolic")
        else:
            self.player.set_state(Gst.State.PLAYING)
            self.is_playing = True
            self.play_btn.set_icon_name("media-playback-pause-symbolic")

    def on_prev_clicked(self, _btn):
        if not self.play_queue:
            return
        if self.current_index > 0:
            self._play_index(self.current_index - 1)
        elif self.repeat_mode == 1:
            self._play_index(len(self.play_queue) - 1)

    def on_next_clicked(self, _btn):
        if not self.play_queue:
            return
        if self.shuffle_enabled and len(self.play_queue) > 1:
            choices = [i for i in range(len(self.play_queue)) if i != self.current_index]
            self._play_index(random.choice(choices))
        elif self.current_index + 1 < len(self.play_queue):
            self._play_index(self.current_index + 1)
        elif self.repeat_mode == 1:
            self._play_index(0)

    def _stop_media(self):
        self._play_token += 1
        self.player.set_state(Gst.State.NULL)
        self._media_ready = False
        self._media_loading = False
        self.is_playing = False
        self.spinner.stop()
        self.play_btn.set_icon_name("media-playback-start-symbolic")
        self._updating_seek = True
        self.seek_scale.set_value(0)
        self._updating_seek = False
        self.elapsed_label.set_text("0:00")

    def on_shuffle_toggled(self, btn: Gtk.ToggleButton):
        self.shuffle_enabled = btn.get_active()

    def on_repeat_clicked(self, _btn):
        self.repeat_mode = (self.repeat_mode + 1) % 3
        if self.repeat_mode == 0:
            self.repeat_btn.set_icon_name("media-playlist-repeat-symbolic")
            self.repeat_btn.set_tooltip_text("Repetir: desactivado")
            self.repeat_btn.remove_css_class("yt-accent-btn")
        elif self.repeat_mode == 1:
            self.repeat_btn.set_icon_name("media-playlist-repeat-symbolic")
            self.repeat_btn.set_tooltip_text("Repetir: toda la lista")
            self.repeat_btn.add_css_class("yt-accent-btn")
        else:
            self.repeat_btn.set_icon_name("media-playlist-repeat-song-symbolic")
            self.repeat_btn.set_tooltip_text("Repetir: canción actual")
            self.repeat_btn.add_css_class("yt-accent-btn")

    def on_volume_changed(self, scale: Gtk.Scale):
        self.player.set_property("volume", scale.get_value())

    def on_seek_changed(self, scale: Gtk.Scale):
        if self._updating_seek or not self._media_ready:
            return
        ok, dur = self.player.query_duration(Gst.Format.TIME)
        if ok and dur > 0:
            target_ns = int((scale.get_value() / 100.0) * dur)
            self.player.seek_simple(
                Gst.Format.TIME,
                Gst.SeekFlags.FLUSH | Gst.SeekFlags.KEY_UNIT,
                target_ns,
            )

    def _update_progress(self) -> bool:
        if self.is_playing:
            ok_pos, pos = self.player.query_position(Gst.Format.TIME)
            ok_dur, dur = self.player.query_duration(Gst.Format.TIME)
            if ok_pos and ok_dur and dur > 0:
                self._updating_seek = True
                self.seek_scale.set_value((pos / dur) * 100.0)
                self._updating_seek = False
                self.elapsed_label.set_text(format_time(pos / Gst.SECOND))
                self.duration_label.set_text(format_time(dur / Gst.SECOND))
        return True

    def on_gst_message(self, _bus, message):
        mtype = message.type
        if mtype == Gst.MessageType.EOS:
            if not self._media_ready:
                return
            token = self._play_token
            if self.repeat_mode == 2:
                self._play_index(self.current_index)
            else:
                self.on_next_clicked(None)
                if token == self._play_token:
                    self._stop_media()
        elif mtype == Gst.MessageType.ERROR:
            err, _debug = message.parse_error()
            self.spinner.stop()
            self.player.set_state(Gst.State.NULL)
            self._media_ready = False
            self._media_loading = False
            self.is_playing = False
            self.play_btn.set_icon_name("media-playback-start-symbolic")
            self.now_artist.set_text(f"Error de audio: {err.message}")
            self.toast(f"Error de GStreamer: {err.message}")

    def on_close_request(self, _window):
        """Oculta la ventana para seguir escuchando en segundo plano."""
        self.set_visible(False)
        return True

    def on_quit_clicked(self, _button):
        self._stop_media()
        self.media_controls.close()
        self.app.release()
        self.app.quit()


class YTMusicApp(Adw.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.window = None

    def do_startup(self):
        Adw.Application.do_startup(self)
        Adw.StyleManager.get_default().set_color_scheme(Adw.ColorScheme.FORCE_DARK)
        self.hold()

    def do_activate(self):
        if not self.window:
            self.window = YTMusicWindow(self)
        self.window.set_visible(True)
        self.window.present()


if __name__ == "__main__":
    os.makedirs(CONFIG_DIR, exist_ok=True)
    os.makedirs(COVER_CACHE_DIR, exist_ok=True)
    GLib.set_prgname(APP_ID)
    GLib.set_application_name("YouTube Music")
    app = YTMusicApp()
    app.run(None)