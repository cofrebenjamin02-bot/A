#!/usr/bin/env python3
"""
Interfaz grafica: camara del telefono (iPhone o Android) por CABLE USB -> camara virtual / Discord.
Ejecuta:  python camara_usb_gui.py   (o doble clic en iniciar.bat)
"""
import json
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from types import SimpleNamespace

import cv2

import camara_usb as cu

CONFIG_PATH = Path(__file__).parent / "config_camara.json"
DEFAULTS = {
    "mode": "ios_usb", "host": "127.0.0.1", "port": "8080", "key": "", "phone_res": "1080p",
    "resolution": "1920x1080", "fps": "24", "quality": 1.0, "rotate": "0", "mirror": False, "virtual": True,
    "zoom": 1.0, "pan_x": 0.0, "pan_y": 0.0,
    "track": False, "tight": 3.2, "max_zoom": 3.0, "smooth": 0.12,
}
PHONE_RES = {"720p": "720", "1080p": "1080", "4K": "4k"}
PREVIEW_W, PREVIEW_H = 640, 360


def load_config():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    except Exception:
        pass
    return cfg


# ======================================================================= motor
class Engine(threading.Thread):
    """Recibe la camara, procesa los cuadros y los envia a la camara virtual."""

    def __init__(self, conn, live, view):
        super().__init__(daemon=True)
        self.conn, self.live, self.view = conn, live, view
        self.stop_flag = threading.Event()
        self.status = "Iniciando..."
        self.preview = None
        self.tracker = None
        self._creating = False
        self.cam_info = ""

    def stop(self):
        self.stop_flag.set()

    def _make_tracker(self):
        try:
            self.tracker = cu.FaceTracker(self.live.tight, self.live.max_zoom, self.live.smooth, self.view)
        except SystemExit as e:
            self.status = f"Seguimiento no disponible: {e}"
            self.live.track_failed = True
        except Exception as e:
            self.status = f"Seguimiento no disponible: {e}"
            self.live.track_failed = True
        self._creating = False

    def run(self):
        c = self.conn
        host = c.host if c.mode == "net" else "127.0.0.1"
        try:
            if c.mode == "android_usb":
                adb = cu.find_adb()
                if not adb:
                    self.status = "No encuentro adb: pon la carpeta platform-tools dentro de la carpeta 'pc'"
                    return
                cu.adb_forward(adb, c.port)
        except RuntimeError as e:
            self.status = f"USB: {e}"
            return

        reader = cu.StreamReader(host, c.port, c.key, c.quality, c.fps,
                                 usb_ios=(c.mode == "ios_usb"), res=c.phone_res)
        reader.start()

        cam = None
        if c.virtual:
            try:
                import pyvirtualcam
                cam = pyvirtualcam.Camera(width=c.width, height=c.height, fps=c.fps,
                                          fmt=pyvirtualcam.PixelFormat.BGR)
                self.cam_info = cam.device
            except Exception as e:
                self.cam_info = f"camara virtual no disponible ({e})"

        last_good = None
        period = 1.0 / c.fps
        try:
            while not self.stop_flag.is_set():
                t0 = time.time()
                lv = self.live
                if lv.track and self.tracker is None and not self._creating and not getattr(lv, "track_failed", False):
                    self._creating = True
                    threading.Thread(target=self._make_tracker, daemon=True).start()
                if not lv.track and self.tracker is not None:
                    self.tracker.close()
                    self.tracker = None
                    lv.track_failed = False
                if self.tracker is not None:
                    self.tracker.tight, self.tracker.max_zoom, self.tracker.smooth = lv.tight, lv.max_zoom, lv.smooth
                    self.tracker.view = self.view

                fr = reader.latest()
                if fr:
                    img, rot = fr
                    last_good = cu.process(img, rot, lv.rotate, lv.mirror, c.width, c.height, self.tracker, self.view)
                    self.status = "Conectado por cable USB" if c.mode != "net" else "Conectado"
                    if self.tracker:
                        self.status += " | seguimiento activo"
                    self.status += f" | origen {img.shape[1]}x{img.shape[0]}"
                else:
                    self.status = reader.last_error or "Esperando al telefono (abre la app y conecta el cable)..."
                out = last_good if last_good is not None else cu.waiting_frame(
                    c.width, c.height, (reader.last_error or "Esperando al telefono...")[:70])
                self.preview = out
                if cam:
                    cam.send(out)
                    cam.sleep_until_next_frame()
                else:
                    time.sleep(max(0.0, period - (time.time() - t0)))
        finally:
            reader.stop()
            if self.tracker:
                self.tracker.close()
            if cam:
                cam.close()
            self.preview = None


# ======================================================================= interfaz
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Camara del telefono por cable USB")
        self.geometry("1110x620")
        self.minsize(1050, 600)
        cfg = load_config()
        self.engine = None
        self.view = cu.View(cfg["zoom"], cfg["pan_x"], cfg["pan_y"])
        self.live = SimpleNamespace(track=cfg["track"], tight=cfg["tight"], max_zoom=cfg["max_zoom"],
                                    smooth=cfg["smooth"], rotate=int(cfg["rotate"]), mirror=cfg["mirror"],
                                    track_failed=False)
        V = tk
        self.v = SimpleNamespace(
            mode=V.StringVar(value=cfg["mode"]), host=V.StringVar(value=cfg["host"]),
            port=V.StringVar(value=cfg["port"]), key=V.StringVar(value=cfg["key"]),
            phone_res=V.StringVar(value=cfg["phone_res"]),
            resolution=V.StringVar(value=cfg["resolution"]), fps=V.StringVar(value=cfg["fps"]),
            quality=V.DoubleVar(value=cfg["quality"]),
            rotate=V.StringVar(value=str(cfg["rotate"])), mirror=V.BooleanVar(value=cfg["mirror"]),
            virtual=V.BooleanVar(value=cfg["virtual"]),
            zoom=V.DoubleVar(value=cfg["zoom"]), pan_x=V.DoubleVar(value=cfg["pan_x"]), pan_y=V.DoubleVar(value=cfg["pan_y"]),
            track=V.BooleanVar(value=cfg["track"]), tight=V.DoubleVar(value=cfg["tight"]),
            max_zoom=V.DoubleVar(value=cfg["max_zoom"]), smooth=V.DoubleVar(value=cfg["smooth"]),
        )
        self._build()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(40, self._tick)

    # ---------------------------------------------------------------- construccion
    def _slider(self, parent, text, var, lo, hi, fmt):
        row = ttk.Frame(parent)
        row.pack(fill="x", pady=2)
        ttk.Label(row, text=text, width=24).pack(side="left")
        lbl = ttk.Label(row, width=6, anchor="e")
        lbl.pack(side="right")
        ttk.Scale(row, from_=lo, to=hi, orient="horizontal", variable=var).pack(side="left", fill="x", expand=True, padx=6)

        def upd(*_):
            lbl.config(text=fmt.format(var.get()))
            self.apply_live()
        var.trace_add("write", upd)
        lbl.config(text=fmt.format(var.get()))

    def _build(self):
        style = ttk.Style(self)
        try:
            style.theme_use("vista")
        except tk.TclError:
            style.theme_use("clam")
        root = ttk.Frame(self, padding=10)
        root.pack(fill="both", expand=True)

        # ---- izquierda: vista previa
        left = ttk.Frame(root)
        left.pack(side="left", fill="y")
        self.canvas = tk.Canvas(left, width=PREVIEW_W, height=PREVIEW_H, bg="#101018", highlightthickness=0)
        self.canvas.pack()
        self._placeholder()
        self.status_lbl = ttk.Label(left, text="Detenido", font=("Segoe UI", 10, "bold"), wraplength=PREVIEW_W)
        self.status_lbl.pack(anchor="w", pady=(8, 0))
        self.cam_lbl = ttk.Label(left, text="", foreground="#555", wraplength=PREVIEW_W)
        self.cam_lbl.pack(anchor="w")
        btns = ttk.Frame(left)
        btns.pack(fill="x", pady=10)
        self.btn_start = ttk.Button(btns, text="Iniciar", command=self.start)
        self.btn_start.pack(side="left", padx=(0, 6))
        self.btn_stop = ttk.Button(btns, text="Detener", command=self.stop, state="disabled")
        self.btn_stop.pack(side="left", padx=(0, 6))
        ttk.Button(btns, text="Guardar ajustes", command=self.save).pack(side="left")
        ttk.Label(left, text="En Discord elige la camara 'OBS Virtual Camera'.\n"
                             "Posicion, seguimiento, giro y espejo se aplican en vivo.",
                  foreground="#555", justify="left").pack(anchor="w", pady=(4, 0))

        # ---- derecha: pestanas
        nb = ttk.Notebook(root)
        nb.pack(side="left", fill="both", expand=True, padx=(14, 0))
        self.nb = nb
        t1 = ttk.Frame(nb, padding=10); t2 = ttk.Frame(nb, padding=10); t3 = ttk.Frame(nb, padding=10)
        nb.add(t1, text=" Conexion ")
        nb.add(t2, text=" Encuadre ")
        nb.add(t3, text=" Video y salida ")

        # ---- pestana 1: conexion
        c = ttk.LabelFrame(t1, text=" Como esta conectado el telefono ", padding=8)
        c.pack(fill="x")
        ttk.Radiobutton(c, text="iPhone por cable USB (recomendado)", value="ios_usb", variable=self.v.mode).pack(anchor="w")
        ttk.Radiobutton(c, text="Android por cable USB (adb)", value="android_usb", variable=self.v.mode).pack(anchor="w")
        ttk.Radiobutton(c, text="Red / Wi-Fi (avanzado, la app debe permitir red)", value="net", variable=self.v.mode).pack(anchor="w")
        ttk.Label(c, text="iPhone: instala 'Apple Devices' (Microsoft Store), conecta el cable, "
                          "toca 'Confiar' y abre la app Camara USB.", foreground="#666", wraplength=370,
                  justify="left").pack(anchor="w", pady=(6, 0))

        q = ttk.LabelFrame(t1, text=" Camara del telefono ", padding=8)
        q.pack(fill="x", pady=10)
        r = ttk.Frame(q); r.pack(fill="x")
        ttk.Label(r, text="Resolucion (iPhone)", width=22).pack(side="left")
        ttk.Combobox(r, textvariable=self.v.phone_res, width=8, state="readonly",
                     values=list(PHONE_RES)).pack(side="left")
        ttk.Label(q, text="4K da la mayor calidad pero pesa mucho; si se corta, usa 1080p.",
                  foreground="#666", wraplength=400).pack(anchor="w", pady=(4, 0))

        n = ttk.LabelFrame(t1, text=" Solo modo Red ", padding=8)
        n.pack(fill="x")
        r1 = ttk.Frame(n); r1.pack(fill="x", pady=2)
        ttk.Label(r1, text="IP del telefono", width=22).pack(side="left")
        ttk.Entry(r1, textvariable=self.v.host, width=16).pack(side="left")
        r2 = ttk.Frame(n); r2.pack(fill="x", pady=2)
        ttk.Label(r2, text="Puerto", width=22).pack(side="left")
        ttk.Entry(r2, textvariable=self.v.port, width=8).pack(side="left")
        r5 = ttk.Frame(n); r5.pack(fill="x", pady=2)
        ttk.Label(r5, text="Clave (solo si activas 'Permitir red')", width=30).pack(side="left")
        ttk.Entry(r5, textvariable=self.v.key, width=10).pack(side="left")
        ttk.Label(t1, text="Los cambios de esta pestana se aplican al pulsar Iniciar.", foreground="#666", wraplength=400).pack(anchor="w", pady=(8, 0))

        # ---- pestana 2: encuadre
        p = ttk.LabelFrame(t2, text=" Posicion inicial ", padding=8)
        p.pack(fill="x")
        self._slider(p, "Zoom", self.v.zoom, 1.0, 4.0, "{:.2f}x")
        self._slider(p, "Horizontal (izq/der)", self.v.pan_x, -100, 100, "{:+.0f}")
        self._slider(p, "Vertical (arriba/abajo)", self.v.pan_y, -100, 100, "{:+.0f}")
        pb = ttk.Frame(p); pb.pack(fill="x", pady=(4, 0))
        ttk.Button(pb, text="Centrar", command=self.center).pack(side="left", padx=(0, 6))
        ttk.Button(pb, text="Fijar vista actual como inicial", command=self.fix_current).pack(side="left")
        ttk.Label(p, text="Con seguimiento activo, aqui vuelve si no te ve.", foreground="#666", wraplength=400).pack(anchor="w", pady=(4, 0))
        t = ttk.LabelFrame(t2, text=" Seguimiento de cara ", padding=8)
        t.pack(fill="x", pady=10)
        ttk.Checkbutton(t, text="Activar seguimiento automatico", variable=self.v.track, command=self.apply_live).pack(anchor="w")
        self._slider(t, "Encuadre (zoom a cara)", self.v.tight, 1.8, 5.0, "{:.1f}")
        self._slider(t, "Zoom maximo", self.v.max_zoom, 1.2, 4.0, "{:.1f}x")
        self._slider(t, "Suavidad (rapidez)", self.v.smooth, 0.03, 0.40, "{:.2f}")
        ttk.Label(t, text="Menos encuadre = mas zoom. Menos rapidez = mas suave.", foreground="#666", wraplength=400).pack(anchor="w")

        # ---- pestana 3: video y salida
        o = ttk.LabelFrame(t3, text=" Salida hacia Discord ", padding=8)
        o.pack(fill="x")
        r3 = ttk.Frame(o); r3.pack(fill="x", pady=2)
        ttk.Label(r3, text="Resolucion de salida", width=19).pack(side="left")
        ttk.Combobox(r3, textvariable=self.v.resolution, width=10, state="readonly",
                     values=["640x360", "854x480", "1280x720", "1920x1080", "2560x1440", "3840x2160"]).pack(side="left")
        ttk.Label(r3, text="  FPS").pack(side="left")
        ttk.Combobox(r3, textvariable=self.v.fps, width=5, state="readonly", values=["24", "30", "60"]).pack(side="left", padx=4)
        self._slider(o, "Calidad (menos compresion)", self.v.quality, 0.5, 1.0, "{:.2f}")
        r4 = ttk.Frame(o); r4.pack(fill="x", pady=2)
        ttk.Label(r4, text="Giro extra", width=22).pack(side="left")
        cb = ttk.Combobox(r4, textvariable=self.v.rotate, width=6, state="readonly", values=["0", "90", "180", "270"])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda e: self.apply_live())
        ttk.Checkbutton(r4, text="  Espejo", variable=self.v.mirror, command=self.apply_live).pack(side="left")
        ttk.Checkbutton(o, text="Enviar a la camara virtual (Discord)", variable=self.v.virtual).pack(anchor="w", pady=(6, 0))
        ttk.Label(o, text="Resolucion, FPS, calidad y camara virtual se aplican al pulsar Iniciar.",
                  foreground="#666", wraplength=400, justify="left").pack(anchor="w")

    # ---------------------------------------------------------------- logica
    def apply_live(self):
        try:
            self.view.zoom = float(self.v.zoom.get())
            self.view.pan_x = float(self.v.pan_x.get())
            self.view.pan_y = float(self.v.pan_y.get())
            lv = self.live
            lv.track = bool(self.v.track.get())
            lv.tight = float(self.v.tight.get())
            lv.max_zoom = float(self.v.max_zoom.get())
            lv.smooth = float(self.v.smooth.get())
            lv.rotate = int(self.v.rotate.get() or 0)
            lv.mirror = bool(self.v.mirror.get())
        except (tk.TclError, ValueError):
            pass

    def center(self):
        self.v.zoom.set(1.0); self.v.pan_x.set(0.0); self.v.pan_y.set(0.0)

    def fix_current(self):
        tr = self.engine.tracker if self.engine else None
        snap = tr.snapshot_view() if tr else None
        if snap is None:
            messagebox.showinfo("Fijar vista", "Activa el seguimiento y pulsa Iniciar; cuando el encuadre te guste, "
                                               "pulsa este boton para guardarlo como posicion inicial.")
            return
        self.v.zoom.set(round(snap.zoom, 2)); self.v.pan_x.set(round(snap.pan_x)); self.v.pan_y.set(round(snap.pan_y))

    def _placeholder(self):
        self.canvas.delete("all")
        self.canvas.create_text(PREVIEW_W // 2, PREVIEW_H // 2, fill="#8a8aa0", font=("Segoe UI", 12),
                                text="Pulsa Iniciar para ver la camara")
        self._img = None

    def start(self):
        if self.engine and self.engine.is_alive():
            return
        try:
            w, h = (int(x) for x in self.v.resolution.get().split("x"))
            conn = SimpleNamespace(mode=self.v.mode.get(), host=self.v.host.get().strip() or "127.0.0.1",
                                   port=int(self.v.port.get()), key=self.v.key.get().strip(),
                                   width=w, height=h, fps=int(self.v.fps.get()), virtual=bool(self.v.virtual.get()),
                                   quality=round(float(self.v.quality.get()), 2),
                                   phone_res=PHONE_RES.get(self.v.phone_res.get(), "1080"))
        except ValueError:
            messagebox.showerror("Ajustes", "Revisa el puerto, la resolucion y los FPS.")
            return
        self.apply_live()
        self.save()
        self.live.track_failed = False
        self.engine = Engine(conn, self.live, self.view)
        self.engine.start()
        self.btn_start.config(state="disabled"); self.btn_stop.config(state="normal")

    def stop(self):
        if self.engine:
            self.engine.stop()
        self.btn_start.config(state="normal"); self.btn_stop.config(state="disabled")
        self.status_lbl.config(text="Detenido")
        self.cam_lbl.config(text="")
        self._placeholder()

    def save(self):
        v = self.v
        data = {
            "mode": v.mode.get(), "host": v.host.get(), "port": v.port.get(), "key": v.key.get(),
            "phone_res": v.phone_res.get(), "resolution": v.resolution.get(), "fps": v.fps.get(),
            "quality": float(v.quality.get()), "rotate": v.rotate.get(),
            "mirror": bool(v.mirror.get()), "virtual": bool(v.virtual.get()),
            "zoom": float(v.zoom.get()), "pan_x": float(v.pan_x.get()), "pan_y": float(v.pan_y.get()),
            "track": bool(v.track.get()), "tight": float(v.tight.get()),
            "max_zoom": float(v.max_zoom.get()), "smooth": float(v.smooth.get()),
        }
        try:
            CONFIG_PATH.write_text(json.dumps(data, indent=2), encoding="utf-8")
        except Exception:
            pass

    def on_close(self):
        self.save()
        if self.engine:
            self.engine.stop()
            self.engine.join(timeout=1.5)
        self.destroy()

    def _tick(self):
        eng = self.engine
        if eng and eng.is_alive():
            self.status_lbl.config(text=eng.status)
            self.cam_lbl.config(text=("Camara virtual: " + eng.cam_info) if eng.cam_info else "")
            fr = eng.preview
            if fr is not None:
                h, w = fr.shape[:2]
                s = min(PREVIEW_W / w, PREVIEW_H / h)
                small = cv2.resize(fr, (max(1, int(w * s)), max(1, int(h * s))), interpolation=cv2.INTER_AREA)
                rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB)
                hh, ww = rgb.shape[:2]
                self._img = tk.PhotoImage(data=b"P6 %d %d 255\n" % (ww, hh) + rgb.tobytes())
                self.canvas.delete("all")
                self.canvas.create_image(PREVIEW_W // 2, PREVIEW_H // 2, image=self._img)
        elif eng is not None and not eng.is_alive() and self.btn_stop["state"] == "normal":
            self.status_lbl.config(text=eng.status)
            self.btn_start.config(state="normal"); self.btn_stop.config(state="disabled")
            self._placeholder()
        self.after(40, self._tick)


if __name__ == "__main__":
    App().mainloop()
