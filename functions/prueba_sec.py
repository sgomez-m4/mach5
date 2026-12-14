"""Pruebas de la sesion con la SEC de rss-8k y rss-6k, sin dependencias de GCP.

Toma de main.py solo los bloques de la sesion (identidad, reintentos, get_sec y log)
y los prueba contra un servidor local que falla a proposito:

    python -I functions/prueba_sec.py            # pruebas locales
    python -I functions/prueba_sec.py --edgar    # ademas consulta los feeds reales

Para --edgar hace falta la variable SEC_API_IDENTITY ("Empresa correo@empresa").
"""
import ast
import http.server
import json
import os
import pathlib
import sys
import threading
import time

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

AQUI = pathlib.Path(__file__).resolve().parent
NOMBRES = {"SEC_IDENTITY", "HEADERS_SEC", "PAUSA_SEC", "TIMEOUT_SEC", "_sesion_sec",
           "sesion_sec", "get_sec", "log", "CIKS_A_MONITOREAR"}
fallos = 0


def comprobar(condicion, mensaje):
    global fallos
    print(("ok    " if condicion else "FALLA ") + mensaje)
    fallos += not condicion


def cargar(servicio):
    """Ejecuta solo los bloques de la sesion de functions/<servicio>/main.py."""
    arbol = ast.parse((AQUI / servicio / "main.py").read_text(encoding="utf-8"))
    nodos = []
    for n in arbol.body:
        nombre = getattr(n, "name", None) or (
            n.targets[0].id if isinstance(n, ast.Assign) and isinstance(n.targets[0], ast.Name) else None)
        if nombre in NOMBRES:
            nodos.append(n)
    espacio = {"os": os, "json": json, "time": time, "requests": requests,
               "HTTPAdapter": HTTPAdapter, "Retry": Retry}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), servicio, "exec"), espacio)
    return espacio


class Servidor(http.server.BaseHTTPRequestHandler):
    """/falla-N responde 503 las primeras N veces y luego 200; /lento no responde a tiempo."""
    cuentas = {}

    def do_GET(self):
        if self.path == "/lento":
            time.sleep(3)
        n = Servidor.cuentas.get(self.path, 0) + 1
        Servidor.cuentas[self.path] = n
        limite = int(self.path.split("-")[1]) if self.path.startswith("/falla-") else 0
        codigo = 503 if n <= limite else 200
        try:
            self.send_response(codigo)
            self.end_headers()
            self.wfile.write(json.dumps({"intento": n, "ua": self.headers.get("User-Agent")}).encode())
        except ConnectionError:      # el cliente ya se rindio (prueba de lectura lenta)
            pass

    def log_message(self, *args):
        pass


def main():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Servidor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"

    for servicio in ("rss-8k", "rss-6k"):
        print(f"== {servicio}")
        m = cargar(servicio)
        comprobar(NOMBRES - {"SEC_IDENTITY"} <= set(m) | {"SEC_IDENTITY"}, "bloques de la sesion presentes")
        sesion = m["sesion_sec"]
        sesion.mount("http://", sesion.adapters["https://"])   # el servidor de prueba es http

        r = m["get_sec"](f"{base}/falla-2-{servicio}")
        comprobar(r.status_code == 200 and r.json()["intento"] == 3, "503 dos veces y luego 200: reintenta")

        r = m["get_sec"](f"{base}/falla-9-{servicio}")
        comprobar(r.status_code == 503 and r.json()["intento"] == 4, "503 siempre: se rinde tras 4 intentos")

        ua = r.json()["ua"]
        esperado = os.environ.get("SEC_API_IDENTITY", "").strip() or "mas4 Aviation prospeccion"
        comprobar(ua == esperado, f"User-Agent de la variable: {ua!r}")

        m["TIMEOUT_SEC"] = (1, 1)
        sesion.adapters["http://"].max_retries = Retry(total=1, read=1, backoff_factor=0)
        t0 = time.time()
        try:
            m["get_sec"](f"{base}/lento")
            comprobar(False, "lectura lenta: debia fallar")
        except requests.exceptions.ConnectionError:
            comprobar(time.time() - t0 < 4, "lectura lenta: reintenta y falla sin colgarse")

    if "--edgar" in sys.argv:
        print("== EDGAR")
        m = cargar("rss-8k")
        ciks = m["CIKS_A_MONITOREAR"] + cargar("rss-6k")["CIKS_A_MONITOREAR"]
        t0, malos = time.time(), []
        for cik in ciks:
            r = m["get_sec"](f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}"
                             f"&type=8-K&dateb=&owner=exclude&start=0&count=10&output=atom")
            if r.status_code != 200 or b"<feed" not in r.content:
                malos.append((cik, r.status_code))
        comprobar(not malos, f"{len(ciks)} feeds en {time.time() - t0:.1f} s; con error: {malos}")

    srv.shutdown()
    print("todo bien" if not fallos else f"{fallos} prueba(s) fallaron")
    sys.exit(1 if fallos else 0)


if __name__ == "__main__":
    main()
