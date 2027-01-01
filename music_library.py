"""Native library controls for the existing GTK client. Only metadata/account edits."""
import threading
from gi.repository import Gtk, Adw, GLib

try:
    from ytmusicapi.models.content.enums import LikeStatus
except ImportError:
    LikeStatus = None

def rating_name(value):
    value = getattr(value, "value", value)
    if isinstance(value,str):
        value=value.upper().split(".")[-1]
        if value in ("LIKE","DISLIKE","INDIFFERENT"):return value
    return None

def playlist_id(value):
    if not isinstance(value,str):return ""
    return value[2:] if value.startswith("VLPL") else value

def editable_playlists(items):
    result=[];seen=set()
    for p in items:
        if not isinstance(p,dict):continue
        pid=playlist_id(p.get("playlistId"))
        if not pid.startswith("PL") or pid in seen:continue
        # Known non-owned, non-editable playlists should not be offered.
        if p.get("owned") is False and p.get("isEditable") is not True:continue
        if p.get("isEditable") is False:continue
        seen.add(pid);result.append((pid,str(p.get("title") or "Sin título")))
    return result

def result_ok(result, allow_none=False):
    if result is None:return allow_none
    if isinstance(result,str):return result in ("STATUS_SUCCEEDED","SUCCESS","OK")
    if not isinstance(result,dict) or "error" in result:return False
    status=result.get("status")
    if status is not None:return status in ("STATUS_SUCCEEDED","SUCCESS","OK")
    # Rating endpoints may only return standard response metadata.
    return allow_none and ("responseContext" in result or "actions" in result)

def rate(client,vid,liked):
    name="LIKE" if liked else "INDIFFERENT"
    value=getattr(LikeStatus,name,name) if LikeStatus is not None else name
    result=client.rate_song(vid,value)
    if not result_ok(result,allow_none=True):raise RuntimeError("Valoración sin confirmación")

def add(client,pid,vid):
    result=client.add_playlist_items(pid,[vid],duplicates=False)
    if not result_ok(result):raise RuntimeError("No se confirmó la adición")

def create(client,title,description,privacy,track=None):
    kwargs={"privacy_status":privacy}
    if track:kwargs["video_ids"]=[track["videoId"]]
    res=client.create_playlist(title,description,**kwargs)
    pid=playlist_id(res)
    if not pid.startswith("PL"):raise RuntimeError("No se confirmó la creación")
    return pid

class LibraryActions:
    def __init__(self,window):
        self.w=window
        self.playlists=[]
        self.likes={}
        self.busy=False
        self.generation=0
        self.row_buttons=[]
        self.player_like=None
        self.player_add=None
        self.new_button=None

    def reset(self):
        self.generation+=1
        self.playlists=[]
        self.likes={}
        self.busy=False
        # Remove ratings belonging to an old account from cached tracks.
        for track in list(self.w.tracks)+list(self.w.play_queue)+([self.w.active_track] if self.w.active_track else []):
            track.pop("likeStatus",None)
        self.refresh()

    def set_playlists(self,playlists):
        self.playlists=[dict(p) for p in playlists if isinstance(p,dict)]
        self.refresh()

    def _button(self,icon,tip,callback):
        btn=Gtk.Button(icon_name=icon)
        btn.add_css_class("flat");btn.add_css_class("circular")
        btn.set_tooltip_text(tip)
        btn.set_valign(Gtk.Align.CENTER)
        btn.connect("clicked",callback)
        return btn

    def make_new_button(self):
        self.new_button=Gtk.Button(icon_name="list-add-symbolic")
        self.new_button.add_css_class("flat")
        self.new_button.set_tooltip_text("Crear una lista de reproducción")
        self.new_button.connect("clicked",lambda *_:self.create_dialog())
        self.refresh()
        return self.new_button

    def make_player_buttons(self):
        self.player_like=self._button("emblem-favorite-symbolic","Me gusta",lambda *_:self.toggle_like(self.w.active_track))
        self.player_add=self._button("list-add-symbolic","Agregar a lista",lambda *_:self.add_dialog(self.w.active_track))
        self.refresh()
        return self.player_like,self.player_add

    def reset_rows(self):
        self.row_buttons.clear()

    def observe(self,tracks):
        for track in tracks:
            vid=track.get("videoId")
            status=rating_name(track.get("likeStatus"))
            if vid and status and vid not in self.likes:
                self.likes[vid]=status
        self.refresh()

    def add_row_buttons(self,box,track):
        like=self._button("emblem-favorite-symbolic","Me gusta",lambda *_:self.toggle_like(track))
        plus=self._button("list-add-symbolic","Agregar a lista",lambda *_:self.add_dialog(track))
        box.append(like);box.append(plus)
        self.row_buttons.append((track,like,plus))
        self._update_buttons(track,like,plus)

    def _status(self,track):
        if not track:return None
        return self.likes.get(track.get("videoId"),rating_name(track.get("likeStatus")))

    def _update_buttons(self,track,like,plus):
        enabled=bool(track and track.get("videoId") and self.w.authenticated and not self.busy)
        like.set_sensitive(enabled);plus.set_sensitive(enabled)
        active=self._status(track)=="LIKE"
        if active:like.add_css_class("yt-accent-btn")
        else:like.remove_css_class("yt-accent-btn")
        like.set_tooltip_text("Quitar Me gusta" if active else "Dar Me gusta")
        plus.set_tooltip_text("Agregar a una lista de reproducción")

    def refresh(self):
        if self.new_button:self.new_button.set_sensitive(bool(self.w.authenticated and not self.busy))
        for track,like,plus in self.row_buttons:self._update_buttons(track,like,plus)
        if self.player_like and self.player_add:
            self._update_buttons(self.w.active_track,self.player_like,self.player_add)

    def _ready(self,track=None,require_track=False):
        if not self.w.authenticated or self.w.yt is None:
            self.w.toast("Conecta tu cuenta para gestionar tu biblioteca.")
            return False
        if require_track and not (track and track.get("videoId")):
            self.w.toast("Selecciona una canción primero.")
            return False
        if self.busy:
            self.w.toast("Espera a que termine la operación de biblioteca.")
            return False
        return True

    def _run(self,work,done):
        if not self._ready():return
        gen=self.generation;client=self.w.yt
        self.busy=True;self.refresh()
        def worker():
            result=None;error=None
            try:
                if gen!=self.generation or client is not self.w.yt:return
                result=work(client)
            except Exception as exc:
                # Do not display raw server payloads or authentication headers.
                msg=str(exc).lower()
                error="La canción ya puede estar en esa lista." if any(x in msg for x in ("duplicate","already exists","already in","ya existe")) else "YouTube Music no confirmó el cambio. Revisa la conexión y tu cuenta."
            def finish():
                if gen!=self.generation or client is not self.w.yt:return False
                self.busy=False;self.refresh()
                if error:self.w.toast(error)
                else:done(result)
                return False
            GLib.idle_add(finish)
        threading.Thread(target=worker,daemon=True).start()

    def _update_visible(self,pid,track,remove=False):
        if playlist_id(self.w._visible_playlist_id)!=playlist_id(pid):return
        tracks=list(self.w.tracks);vid=track["videoId"]
        if remove:tracks=[t for t in tracks if t["videoId"]!=vid]
        elif not any(t["videoId"]==vid for t in tracks):tracks.append(dict(track))
        else:return
        self.w._populate_tracks(self.w.section_title.get_text(),f"{len(tracks)} canciones en esta lista",tracks,pid)

    def toggle_like(self,track):
        if not self._ready(track,True):return
        track=dict(track);vid=track["videoId"]
        liked=self._status(track)!="LIKE"
        def done(_):
            self.likes[vid]="LIKE" if liked else "INDIFFERENT"
            track["likeStatus"]=self.likes[vid]
            self.refresh()
            self._update_visible("__LIKED__",track,remove=not liked)
            self.w.toast("Añadida a Música que me gusta" if liked else "Me gusta eliminado")
        self._run(lambda client:rate(client,vid,liked),done)

    def add_dialog(self,track):
        if not self._ready(track,True):return
        track=dict(track)
        options=editable_playlists(self.playlists)
        dialog=Adw.MessageDialog.new(self.w,"Agregar a lista",str(track.get("title") or "Canción"))
        dialog.add_response("cancel","Cancelar")
        dialog.add_response("new","Nueva lista")
        dropdown=None
        if options:
            dropdown=Gtk.DropDown.new_from_strings([title for _,title in options])
            dropdown.set_selected(0)
            dialog.set_extra_child(dropdown)
            dialog.add_response("add","Agregar")
            dialog.set_response_appearance("add",Adw.ResponseAppearance.SUGGESTED)
            dialog.set_default_response("add")
        else:
            dialog.set_body("No hay listas editables disponibles. Puedes crear una nueva.")
            dialog.set_default_response("new")
        dialog.set_close_response("cancel")
        gen=self.generation
        def response(_d,choice):
            if gen!=self.generation:return
            if choice=="new":
                GLib.idle_add(lambda:(self.create_dialog(track),False)[1])
            elif choice=="add" and dropdown is not None:
                idx=dropdown.get_selected()
                if idx>=len(options):return
                pid,title=options[idx]
                def done(_):
                    self._update_visible(pid,track)
                    self.w.toast("Canción agregada a "+title)
                self._run(lambda client:add(client,pid,track["videoId"]),done)
        dialog.connect("response",response);dialog.present()

    def create_dialog(self,track=None):
        if not self._ready():return
        track=dict(track) if track else None
        dialog=Adw.MessageDialog.new(self.w,"Crear lista de reproducción",
            "La canción seleccionada se incluirá en la lista." if track else "La lista se guardará en tu cuenta de YouTube Music.")
        box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL,spacing=10)
        name=Gtk.Entry(placeholder_text="Nombre de la lista")
        name.set_max_length(100)
        desc=Gtk.Entry(placeholder_text="Descripción (opcional)")
        desc.set_max_length(500)
        privacy=Gtk.DropDown.new_from_strings(["Privada","No listada","Pública"])
        privacy.set_selected(0)
        label=Gtk.Label(label="Privacidad",xalign=0)
        box.append(name);box.append(desc);box.append(label);box.append(privacy)
        dialog.set_extra_child(box)
        dialog.add_response("cancel","Cancelar");dialog.add_response("create","Crear")
        dialog.set_response_appearance("create",Adw.ResponseAppearance.SUGGESTED)
        dialog.set_default_response("create");dialog.set_close_response("cancel")
        dialog.set_response_enabled("create",False)
        name.connect("changed",lambda e:dialog.set_response_enabled("create",bool(e.get_text().strip())))
        gen=self.generation
        def response(_d,choice):
            if choice!="create" or gen!=self.generation:return
            title=name.get_text().strip()
            if not title:return
            index=privacy.get_selected()
            visibility=("PRIVATE","UNLISTED","PUBLIC")[index if index<3 else 0]
            description=desc.get_text().strip()
            def done(pid):
                updated=[p for p in self.playlists if playlist_id(p.get("playlistId"))!=pid]
                updated.insert(0,{"playlistId":pid,"title":title,"owned":True})
                self.w._update_account_ui(True,updated,None)
                self.w.toast("Lista creada: "+title)
            self._run(lambda client:create(client,title,description,visibility,track),done)
        dialog.connect("response",response);dialog.present()
        name.grab_focus()
