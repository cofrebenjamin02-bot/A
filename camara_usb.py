#!/usr/bin/env python3
"""
Recibe la camara del telefono por USB (adb forward) y la publica como camara virtual
para usarla en Discord (u otro programa).

Uso basico:
    python camara_usb.py                 # camara virtual (necesita OBS instalado)
    python camara_usb.py --preview       # solo ventana de vista previa (para probar)
    python camara_usb.py --rotate 90 --mirror
"""
import argparse
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import cv2
import numpy as np

import usbmux


# ---------------------------------------------------------------- ADB
def find_adb(custom=None):
    if custom:
        return custom
    found = shutil.which("adb")
    if found:
        return found
    here = Path(__file__).parent
    for p in (here / "platform-tools" / "adb.exe", here / "platform-tools" / "adb"):
        if p.exists():
            return str(p)
    return None


def adb_forward(adb, port):
    r = subprocess.run([adb, "forward", f"tcp:{port}", f"tcp:{port}"],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError(f"adb forward fallo: {r.stderr.strip() or r.stdout.strip()}")


# ---------------------------------------------------------------- Lector MJPEG
class StreamReader(threading.Thread):
    """Lee el stream MJPEG de la app y guarda siempre el ultimo cuadro."""

    def __init__(self, host, port, key="", quality=None, fps=None, usb_ios=False, res=None):
        super().__init__(daemon=True)
        self.host, self.port, self.key, self.quality, self.fps = host, port, key, quality, fps
        self.usb_ios, self.res = usb_ios, res
        self.last_error = ""
        self.lock = threading.Lock()
        self.frame = None          # (imagen BGR, rotacion en grados)
        self.connected = False
        self._stop = threading.Event()

    def stop(self):
        self._stop.set()

    def run(self):
        while not self._stop.is_set():
            try:
                self._read_stream()
            except Exception as e:
                self.last_error = str(e)
            self.connected = False
            time.sleep(1.0)       # reintenta (por si desconectas el cable un momento)

    def _read_stream(self):
        conn = usbmux.connect(self.port) if self.usb_ios else socket.create_connection((self.host, self.port), timeout=5)
        with conn as s:
            s.settimeout(10)
            params = []
            if self.key:
                params.append(f"key={self.key}")
            if self.quality:
                params.append(f"q={self.quality:.2f}")
            if self.fps:
                params.append(f"fps={int(self.fps)}")
            if self.res:
                params.append(f"res={self.res}")
            path = "/video" + ("?" + "&".join(params) if params else "")
            s.sendall(f"GET {path} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
            f = s.makefile("rb")
            # cabecera HTTP
            while True:
                line = f.readline()
                if not line:
                    return
                if line in (b"\r\n", b"\n"):
                    break
            self.connected = True
            self.last_error = ""
            while not self._stop.is_set():
                line = f.readline()
                if not line:
                    return
                if not line.startswith(b"--frame"):
                    continue
                length, rotation = None, 0
                while True:
                    h = f.readline()
                    if not h:
                        return
                    if h in (b"\r\n", b"\n"):
                        break
                    k, _, v = h.decode("latin1").partition(":")
                    k = k.strip().lower()
                    if k == "content-length":
                        length = int(v.strip())
                    elif k == "x-rotation":
                        rotation = int(v.strip())
                if not length:
                    continue
                data = f.read(length)
                if len(data) < length:
                    return
                img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR)
                if img is not None:
                    with self.lock:
                        self.frame = (img, rotation)

    def latest(self):
        with self.lock:
            return self.frame



# ---------------------------------------------------------------- Posicion inicial (encuadre manual)
class View:
    """Encuadre manual. zoom >= 1; pan_x / pan_y entre -100 y 100 (% del recorrido disponible)."""

    def __init__(self, zoom=1.0, pan_x=0.0, pan_y=0.0):
        self.zoom, self.pan_x, self.pan_y = zoom, pan_x, pan_y

    def is_default(self):
        return abs(self.zoom - 1) < 1e-3 and abs(self.pan_x) < 1e-3 and abs(self.pan_y) < 1e-3

    def rect(self, w, h, out_aspect):
        """Devuelve (centro_x, centro_y, alto) del recorte."""
        full_h = min(float(h), w / out_aspect)
        ch = full_h / max(self.zoom, 1.0)
        cw = ch * out_aspect
        cx = w / 2 + self.pan_x / 100.0 * max(w - cw, 0) / 2
        cy = h / 2 + self.pan_y / 100.0 * max(h - ch, 0) / 2
        return cx, cy, ch

# ---------------------------------------------------------------- Seguimiento de cara
YUNET_URL = ("https://media.githubusercontent.com/media/opencv/opencv_zoo/main/models/"
             "face_detection_yunet/face_detection_yunet_2023mar.onnx")


def _load_detector():
    """YuNet si hay modelo (mas preciso); si no, Haar (viene con OpenCV, sin descargas)."""
    model = Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx"
    if not model.exists() and os.environ.get("NO_DESCARGA") != "1":
        try:
            import urllib.request
            model.parent.mkdir(exist_ok=True)
            urllib.request.urlretrieve(YUNET_URL, str(model))
            if model.stat().st_size < 100_000:      # no es el modelo real
                model.unlink()
        except Exception:
            pass
    if model.exists() and hasattr(cv2, "FaceDetectorYN"):
        try:
            det = cv2.FaceDetectorYN.create(str(model), "", (320, 320), 0.7, 0.3, 5000)
            return det, "yunet"
        except Exception:
            pass
    casc = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    if casc.empty():
        sys.exit("No se encontro el detector de caras de OpenCV.\n"
                 "Instala la version 4:  pip install \"opencv-python<5\"")
    return casc, "haar"


class FaceTracker:
    """Recorta la imagen para mantener tu cara encuadrada, con movimiento suave.
    La deteccion corre en un hilo aparte para no frenar el video."""

    def __init__(self, tight=3.2, max_zoom=3.0, smooth=0.12, view=None):
        self.tight, self.max_zoom, self.smooth = tight, max_zoom, smooth
        self.view = view or View()
        self.last_size = None
        self.det, self.kind = _load_detector()
        print(f"Seguimiento de cara activo (detector: {self.kind}).")
        self.target = None            # (cx, cy, alto_de_recorte)
        self.cur = None
        self.last_seen = time.time()
        self.lock = threading.Lock()
        self.pending = None
        self.wake = threading.Event()
        self.alive = True
        self.out_aspect = 16 / 9
        threading.Thread(target=self._worker, daemon=True).start()

    def close(self):
        self.alive = False
        self.wake.set()

    # ---- deteccion (hilo aparte)
    def _detect(self, img):
        h, w = img.shape[:2]
        dw = 640 if self.kind == "yunet" else 960
        scale = dw / w if w > dw else 1.0
        small = cv2.resize(img, (int(w * scale), int(h * scale))) if scale != 1.0 else img
        sh, sw = small.shape[:2]
        if self.kind == "yunet":
            self.det.setInputSize((sw, sh))
            _, faces = self.det.detect(small)
            if faces is None or len(faces) == 0:
                return None
            f = max(faces, key=lambda r: r[2] * r[3])
            x, y, fw, fh = f[0], f[1], f[2], f[3]
        else:
            gray = cv2.equalizeHist(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY))
            faces = self.det.detectMultiScale(gray, 1.1, 4, minSize=(max(24, sw // 40),) * 2)
            if len(faces) == 0:
                return None
            x, y, fw, fh = max(faces, key=lambda r: r[2] * r[3])
        return x / scale, y / scale, fw / scale, fh / scale

    def _worker(self):
        while self.alive:
            self.wake.wait(0.5)
            self.wake.clear()
            with self.lock:
                img, self.pending = self.pending, None
            if img is None:
                continue
            try:
                face = self._detect(img)
            except Exception:
                face = None
            h, w = img.shape[:2]
            full_h = min(float(h), w / self.out_aspect)
            now = time.time()
            with self.lock:
                if face:
                    fx, fy, fw, fh = face
                    t_h = min(max(fh * self.tight, full_h / self.max_zoom), full_h)
                    new = (fx + fw / 2, fy + fh / 2 + 0.08 * t_h, t_h)   # deja espacio sobre la cabeza
                    self.last_seen = now
                    # zona muerta: ignora movimientos muy pequenos para evitar temblor
                    if (self.target is None
                            or abs(new[0] - self.target[0]) > 0.03 * w
                            or abs(new[1] - self.target[1]) > 0.03 * h
                            or abs(new[2] - self.target[2]) > 0.08 * self.target[2]):
                        self.target = new
                elif now - self.last_seen > 1.5:          # sin cara: vuelve a la posicion inicial
                    self.target = None

    def snapshot_view(self):
        """Convierte el encuadre actual en zoom/pan manual (para fijarlo como posicion inicial)."""
        if self.cur is None or self.last_size is None:
            return None
        w, h, asp = self.last_size
        cx, cy, ch = self.cur
        full_h = min(float(h), w / asp)
        cw = ch * asp
        zoom = max(1.0, full_h / ch)
        px = (cx - w / 2) / (max(w - cw, 1e-6) / 2) * 100 if w - cw > 1 else 0.0
        py = (cy - h / 2) / (max(h - ch, 1e-6) / 2) * 100 if h - ch > 1 else 0.0
        return View(zoom, max(-100, min(100, px)), max(-100, min(100, py)))

    # ---- recorte (hilo principal, cada cuadro)
    def crop(self, img, out_aspect):
        h, w = img.shape[:2]
        self.out_aspect = out_aspect
        full_h = min(float(h), w / out_aspect)
        with self.lock:
            if self.pending is None:
                self.pending = img.copy()
                self.wake.set()
            tgt = self.target or self.view.rect(w, h, out_aspect)
            self.last_size = (w, h, out_aspect)
        if self.cur is None:
            self.cur = list(tgt)
        a = self.smooth
        self.cur = [c + (t - c) * a for c, t in zip(self.cur, tgt)]
        cx, cy, ch = self.cur
        ch = min(ch, full_h)
        cw = ch * out_aspect
        x0 = min(max(cx - cw / 2, 0), w - cw)
        y0 = min(max(cy - ch / 2, 0), h - ch)
        return int(x0), int(y0), int(cw), int(ch)


# ---------------------------------------------------------------- Imagen
ROT = {90: cv2.ROTATE_90_CLOCKWISE, 180: cv2.ROTATE_180, 270: cv2.ROTATE_90_COUNTERCLOCKWISE}


def process(img, auto_rot, extra_rot, mirror, out_w, out_h, tracker=None, view=None):
    total = (auto_rot + extra_rot) % 360
    if total in ROT:
        img = cv2.rotate(img, ROT[total])
    if mirror:
        img = cv2.flip(img, 1)
    if tracker is not None:
        x, y, cw, ch = tracker.crop(img, out_w / out_h)
        crop = img[y:y + ch, x:x + cw]
        interp = cv2.INTER_AREA if cw > out_w else cv2.INTER_LINEAR
        return cv2.resize(crop, (out_w, out_h), interpolation=interp)
    if view is not None and not view.is_default():
        h, w = img.shape[:2]
        asp = out_w / out_h
        cx, cy, ch = view.rect(w, h, asp)
        cw = ch * asp
        x0 = int(min(max(cx - cw / 2, 0), w - cw)); y0 = int(min(max(cy - ch / 2, 0), h - ch))
        crop = img[y0:y0 + int(ch), x0:x0 + int(cw)]
        interp = cv2.INTER_AREA if cw > out_w else cv2.INTER_LINEAR
        return cv2.resize(crop, (out_w, out_h), interpolation=interp)
    # ajusta al tamano de salida conservando proporcion (barras negras si hace falta)
    h, w = img.shape[:2]
    scale = min(out_w / w, out_h / h)
    nw, nh = max(1, int(w * scale)), max(1, int(h * scale))
    img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA if scale < 1 else cv2.INTER_LINEAR)
    canvas = np.zeros((out_h, out_w, 3), np.uint8)
    y0, x0 = (out_h - nh) // 2, (out_w - nw) // 2
    canvas[y0:y0 + nh, x0:x0 + nw] = img
    return canvas


def waiting_frame(out_w, out_h, text):
    img = np.zeros((out_h, out_w, 3), np.uint8)
    cv2.putText(img, text, (40, out_h // 2), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (200, 200, 200), 2)
    return img


# ---------------------------------------------------------------- Main
def main():
    ap = argparse.ArgumentParser(description="Camara del telefono por USB -> camara virtual")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--host", default="127.0.0.1", help="IP del telefono (iPhone: la que muestra la app). Android por USB: dejar por defecto")
    ap.add_argument("--key", default="", help="clave que muestra la app del iPhone")
    ap.add_argument("--adb", help="ruta a adb (si no esta en el PATH)")
    ap.add_argument("--no-adb", action="store_true", help="no ejecutar adb forward (para pruebas)")
    ap.add_argument("--ios-usb", action="store_true",
                    help="iPhone por cable USB (sin Wi-Fi ni IP). Necesita Apple Devices o iTunes en Windows")
    ap.add_argument("--phone-res", default="1080", choices=["720", "1080", "4k"],
                    help="resolucion de la camara del iPhone (def. 1080; 4k pesa mucho)")
    ap.add_argument("--fixed-res", action="store_true",
                    help="resolucion de salida fija (ya es el comportamiento por defecto; se acepta por compatibilidad)")
    ap.add_argument("--quality", type=float, default=1.0,
                    help="calidad JPEG pedida al iPhone, 0.5 a 1.0 (mayor = menos compresion y mas ancho de banda)")
    ap.add_argument("--width", type=int, default=1280)
    ap.add_argument("--height", type=int, default=720)
    ap.add_argument("--fps", type=int, default=24, help="cuadros por segundo (tambien se piden a la camara del iPhone)")
    ap.add_argument("--rotate", type=int, default=0, choices=[0, 90, 180, 270],
                    help="giro extra en grados (ademas del automatico)")
    ap.add_argument("--mirror", action="store_true", help="efecto espejo")
    ap.add_argument("--zoom", type=float, default=1.0, help="posicion inicial: zoom 1.0 a 4.0")
    ap.add_argument("--pan-x", type=float, default=0.0, help="posicion inicial: horizontal -100 a 100")
    ap.add_argument("--pan-y", type=float, default=0.0, help="posicion inicial: vertical -100 a 100")
    ap.add_argument("--track", action="store_true", help="seguimiento automatico de la cara (encuadre y zoom)")
    ap.add_argument("--tight", type=float, default=3.2, help="encuadre: menor = mas zoom a la cara (def. 3.2)")
    ap.add_argument("--max-zoom", type=float, default=3.0, help="zoom maximo del seguimiento (def. 3)")
    ap.add_argument("--smooth", type=float, default=0.12, help="suavidad del movimiento 0.03-0.4 (menor = mas suave)")
    ap.add_argument("--preview", action="store_true", help="mostrar ventana en vez de camara virtual")
    ap.add_argument("--dump", metavar="ARCHIVO", help="guarda un cuadro y sale (prueba)")
    args = ap.parse_args()

    if not args.no_adb and not args.ios_usb and args.host == "127.0.0.1":
        adb = find_adb(args.adb)
        if not adb:
            sys.exit("No encuentro adb. Instala 'platform-tools' de Android o usa --adb RUTA.")
        try:
            adb_forward(adb, args.port)
        except RuntimeError as e:
            sys.exit(f"{e}\nRevisa: cable USB, depuracion USB activada y autorizar este PC en el telefono.")
        print("USB listo (adb forward activo).")

    view = View(args.zoom, args.pan_x, args.pan_y)
    tracker = FaceTracker(args.tight, args.max_zoom, args.smooth, view) if args.track else None
    reader = StreamReader(args.host, args.port, args.key, args.quality, args.fps,
                          usb_ios=args.ios_usb, res=args.phone_res)
    reader.start()

    if args.dump:
        for _ in range(100):
            fr = reader.latest()
            if fr:
                img, rot = fr
                out = process(img, rot, args.rotate, args.mirror, args.width, args.height, tracker, view)
                cv2.imwrite(args.dump, out)
                print(f"cuadro guardado en {args.dump} (rotacion automatica: {rot})")
                return
            time.sleep(0.1)
        sys.exit("No llego ningun cuadro. " + (reader.last_error or "Abre la app en el telefono."))

    cam = None
    if not args.preview:
        try:
            import pyvirtualcam
            cam = pyvirtualcam.Camera(width=args.width, height=args.height, fps=args.fps,
                                      fmt=pyvirtualcam.PixelFormat.BGR)
            print(f"Camara virtual activa: {cam.device}")
            print("En Discord: Ajustes > Voz y video > Camara > elige esa camara.")
        except Exception as e:
            sys.exit(f"No se pudo crear la camara virtual: {e}\n"
                     "Instala OBS Studio (trae 'OBS Virtual Camera') o usa --preview para probar.")

    print("Pulsa Ctrl+C (o 'q' en la ventana) para salir.")
    last_good = None
    try:
        while True:
            fr = reader.latest()
            if fr:
                img, rot = fr
                last_good = process(img, rot, args.rotate, args.mirror, args.width, args.height, tracker, view)
                out = last_good
            elif last_good is not None:
                out = last_good
            else:
                out = waiting_frame(args.width, args.height, (reader.last_error or "Abre la app en el telefono...")[:70])

            if cam:
                cam.send(out)
                cam.sleep_until_next_frame()
            else:
                cv2.imshow("Camara USB (q para salir)", out)
                if cv2.waitKey(int(1000 / args.fps)) & 0xFF == ord("q"):
                    break
    except KeyboardInterrupt:
        pass
    finally:
        reader.stop()
        if tracker:
            tracker.close()
        if cam:
            cam.close()
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
