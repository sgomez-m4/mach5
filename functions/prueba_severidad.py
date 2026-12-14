"""Comprueba que los servicios registran sus errores con severidad, sin GCP.

    python functions/prueba_severidad.py

Para cada functions/*/main.py:
- ningun except deja su mensaje con print (debe ir con severidad);
- la funcion log (o el formato de logging) emite una linea JSON con severity.
"""
import ast
import contextlib
import io
import json
import logging
import pathlib
import sys

AQUI = pathlib.Path(__file__).resolve().parent
fallos = 0


def comprobar(condicion, mensaje):
    global fallos
    if not condicion:
        print("FALLA " + mensaje)
    fallos += not condicion


def prints_en_except(arbol):
    for h in ast.walk(arbol):
        if isinstance(h, ast.ExceptHandler):
            for n in (n for b in h.body for n in ast.walk(b)):
                if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "print":
                    yield n.lineno


def extraer(arbol, nombres):
    nodos = [n for n in arbol.body if getattr(n, "name", None) in nombres]
    espacio = {"json": json, "logging": logging}
    exec(compile(ast.Module(body=nodos, type_ignores=[]), "main", "exec"), espacio)
    return espacio


def linea_json(texto):
    linea = texto.strip().splitlines()[-1]
    return json.loads(linea)


servicios = sorted(d for d in AQUI.iterdir() if (d / "main.py").exists())
for d in servicios:
    arbol = ast.parse((d / "main.py").read_text(encoding="utf-8"))
    sueltos = list(prints_en_except(arbol))
    comprobar(not sueltos, f"{d.name}: print dentro de except en lineas {sueltos}")

    nombres = {getattr(n, "name", None) for n in arbol.body}
    if "log" in nombres:
        m = extraer(arbol, {"log"})
        salida = io.StringIO()
        with contextlib.redirect_stdout(salida):
            try:
                m["log"]("prueba ñ", "ok", severidad="ERROR")
            except TypeError:                    # firma log(mensaje, severidad)
                m["log"]("prueba ñ ok", "ERROR")
        r = linea_json(salida.getvalue())
        comprobar(r == {"severity": "ERROR", "message": "prueba ñ ok"}, f"{d.name}: log emite {r}")
    elif "_FormatoCloudLogging" in nombres:
        m = extraer(arbol, {"_FormatoCloudLogging"})
        reg = logging.LogRecord("x", logging.WARNING, __file__, 1, "aviso %s", ("ñ",), None)
        r = json.loads(m["_FormatoCloudLogging"]().format(reg))
        comprobar(r == {"severity": "WARNING", "message": "aviso ñ"}, f"{d.name}: logging emite {r}")
    else:
        comprobar(False, f"{d.name}: no tiene log ni formato de logging con severidad")

print(f"{len(servicios)} servicios revisados")
print("todo bien" if not fallos else f"{fallos} prueba(s) fallaron")
sys.exit(1 if fallos else 0)
