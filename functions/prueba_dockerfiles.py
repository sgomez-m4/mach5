"""Comprueba que cada imagen copie los modulos locales que importa su main.py.

    python functions/prueba_dockerfiles.py

Si un Dockerfile copia solo main.py y main.py importa otro modulo de la misma
carpeta, el contenedor cae al arrancar y Cloud Run no crea la revision. Asi
fallo el despliegue de los monitores tras el PR #37.
"""
import ast
import pathlib
import re
import sys

AQUI = pathlib.Path(__file__).resolve().parent
malos = 0
for d in sorted(p for p in AQUI.iterdir() if (p / "Dockerfile").exists()):
    copias = set()
    for linea in (d / "Dockerfile").read_text(encoding="utf-8").splitlines():
        m = re.match(r"\s*COPY\s+(.+)", linea)
        if m:
            copias.update(m.group(1).split()[:-1])
    todo = "." in copias
    locales = {p.stem for p in d.glob("*.py")}
    faltan, pendientes, vistos = [], ["main"], set()
    while pendientes:                        # sigue los imports locales en cadena
        mod = pendientes.pop()
        if mod in vistos:
            continue
        vistos.add(mod)
        if not todo and f"{mod}.py" not in copias:
            faltan.append(mod)
        arbol = ast.parse((d / f"{mod}.py").read_text(encoding="utf-8"))
        for n in ast.walk(arbol):
            if isinstance(n, ast.Import):
                nombres = [a.name for a in n.names]
            elif isinstance(n, ast.ImportFrom) and n.module and not n.level:
                nombres = [n.module]
            else:
                continue
            pendientes += [x.split(".")[0] for x in nombres if x.split(".")[0] in locales]
    if faltan:
        malos += 1
        print(f"FALLA {d.name}: el Dockerfile no copia {', '.join(sorted(faltan))}")

print(f"{sum(1 for p in AQUI.iterdir() if (p / 'Dockerfile').exists())} Dockerfiles revisados")
print("todo bien" if not malos else f"{malos} servicio(s) con modulos sin copiar")
sys.exit(1 if malos else 0)
