"""
Cliente minimo de usbmuxd (el servicio de Apple que habla con el iPhone por el cable USB).
Abre una conexion TCP al puerto de una app del iPhone SIN usar Wi-Fi ni IP.

Windows: necesita "Apple Devices" (Microsoft Store) o iTunes instalado; el servicio
"Apple Mobile Device Service" escucha en 127.0.0.1:27015. macOS/Linux: /var/run/usbmuxd.
"""
import os
import plistlib
import socket
import struct
import sys


class UsbmuxError(Exception):
    pass


_tag = 0


def _open_mux():
    addr = os.environ.get("USBMUXD_SOCKET_ADDRESS")      # para pruebas, p. ej. 127.0.0.1:27016
    try:
        if addr:
            host, _, port = addr.rpartition(":")
            return socket.create_connection((host, int(port)), timeout=5)
        if sys.platform == "win32":
            return socket.create_connection(("127.0.0.1", 27015), timeout=5)
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(5)
        s.connect("/var/run/usbmuxd")
        return s
    except OSError:
        raise UsbmuxError("No encuentro el servicio de Apple para USB. Instala 'Apple Devices' "
                          "(Microsoft Store) o iTunes y conecta el iPhone.")


def _send(sock, payload):
    global _tag
    _tag += 1
    data = plistlib.dumps(payload)
    sock.sendall(struct.pack("<IIII", 16 + len(data), 1, 8, _tag) + data)


def _recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise UsbmuxError("El servicio USB de Apple cerro la conexion.")
        buf += chunk
    return buf


def _recv(sock):
    length, _version, _msg, _tag_r = struct.unpack("<IIII", _recv_exact(sock, 16))
    return plistlib.loads(_recv_exact(sock, length - 16))


def _base(msg_type):
    return {"MessageType": msg_type, "ClientVersionString": "camara-usb", "ProgName": "camara-usb"}


def list_devices():
    s = _open_mux()
    try:
        _send(s, _base("ListDevices"))
        reply = _recv(s)
    finally:
        s.close()
    return [d for d in reply.get("DeviceList", [])
            if d.get("Properties", {}).get("ConnectionType", "USB") == "USB"]


def connect(port, device_id=None):
    """Devuelve un socket ya conectado al `port` de la app abierta en el iPhone."""
    if device_id is None:
        devices = list_devices()
        if not devices:
            raise UsbmuxError("No veo ningun iPhone por USB. Conecta el cable, desbloquea el telefono "
                              "y toca 'Confiar en este equipo'.")
        device_id = devices[0]["DeviceID"]
    s = _open_mux()
    msg = _base("Connect")
    msg["DeviceID"] = device_id
    msg["PortNumber"] = socket.htons(port)
    _send(s, msg)
    reply = _recv(s)
    number = reply.get("Number", -1)
    if number != 0:
        s.close()
        reasons = {
            2: "El iPhone no esta disponible (desbloquealo y confia en el equipo).",
            3: "La app 'Camara USB' no esta abierta en el iPhone (abrela y deja la pantalla encendida).",
        }
        raise UsbmuxError(reasons.get(number, f"No se pudo conectar al iPhone (codigo {number})."))
    return s
