"""Pruebas de las consultas de revision-diaria-china, sin dependencias de GCP.

Toma de main.py solo las consultas (pedir_json, log y las dos funciones de
anuncios) y las prueba contra un servidor local que responde mal a proposito:

    python functions/prueba_cninfo.py           # pruebas locales
    python functions/prueba_cninfo.py --real    # ademas consulta las 8 aerolineas
"""
import ast
import http.server
import json
import pathlib
import sys
import threading
import time

import requests

AQUI = pathlib.Path(__file__).resolve().parent
NOMBRES = {"AEROLINEAS", "HEADERS_CNINFO", "HEADERS_GENERICOS", "ESPERAS_REINTENTO", "log",
           "pedir_json", "obtener_anuncios_ashare", "obtener_anuncios_hshare"}
fallos = 0


def comprobar(condicion, mensaje):
    global fallos
    print(("ok    " if condicion else "FALLA ") + mensaje)
    fallos += not condicion


def cargar():
    arbol = ast.parse((AQUI / "revision-diaria-china" / "main.py").read_text(encoding="utf-8"))
    nodos = [n for n in arbol.body
             if (getattr(n, "name", None) or (n.targets[0].id if isinstance(n, ast.Assign)
                                              and isinstance(n.targets[0], ast.Name) else None)) in NOMBRES]
    espacio = {"json": json, "time": time, "requests": requests}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "revision-diaria-china", "exec"), espacio)
    return espacio


class Servidor(http.server.BaseHTTPRequestHandler):
    """/vacio-N: N respuestas vacias y luego JSON; /html: siempre una pagina HTML."""
    cuentas = {}

    def responder(self):
        n = Servidor.cuentas.get(self.path, 0) + 1
        Servidor.cuentas[self.path] = n
        if self.path == "/html":
            cuerpo = b"<html>bloqueado</html>"
        elif self.path.startswith("/vacio-") and n <= int(self.path.split("-")[1]):
            cuerpo = b""
        else:
            cuerpo = json.dumps({"intento": n}).encode()
        self.send_response(200)
        self.end_headers()
        self.wfile.write(cuerpo)

    do_GET = do_POST = responder

    def log_message(self, *args):
        pass


def main():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Servidor)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    m = cargar()
    comprobar(NOMBRES <= set(m), "bloques presentes en main.py")
    m["ESPERAS_REINTENTO"] = (0, 0)       # sin esperas en la prueba

    r = m["pedir_json"]("POST", f"{base}/vacio-2", data={"a": 1})
    comprobar(r == {"intento": 3}, "respuesta vacia dos veces y luego JSON: reintenta")
    try:
        m["pedir_json"]("GET", f"{base}/html")
        comprobar(False, "HTML siempre: debia fallar")
    except ValueError:
        comprobar(Servidor.cuentas["/html"] == 3, "HTML siempre: se rinde tras 3 intentos")

    if "--real" in sys.argv:
        print("== Cninfo y EastMoney")
        malos = []
        for a in m["AEROLINEAS"]:
            fn = m["obtener_anuncios_ashare"] if a["mercado"] == "A-Share" else m["obtener_anuncios_hshare"]
            anuncios = fn(a)
            print(f"   {a['nombre']}: {None if anuncios is None else len(anuncios)}")
            if not anuncios:
                malos.append(a["nombre"])
        comprobar(not malos, f"{len(m['AEROLINEAS'])} aerolineas con anuncios; sin respuesta: {malos}")

    srv.shutdown()
    print("todo bien" if not fallos else f"{fallos} prueba(s) fallaron")
    sys.exit(1 if fallos else 0)


if __name__ == "__main__":
    main()
