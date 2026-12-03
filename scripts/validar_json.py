"""Comprueba que todos los JSON versionados del repo se puedan leer.

    python scripts/validar_json.py

Cubre config/, las paginas y visuales del informe de Power BI (PBIR), los
.pbir/.pbism/.platform y cualquier otro .json. Un JSON roto en config/ rompe
sync-config-gcs al fusionar; uno roto en el informe impide abrirlo en Desktop.
"""
import json
import pathlib
import subprocess
import sys

RAIZ = pathlib.Path(__file__).resolve().parent.parent
EXTENSIONES = (".json", ".pbir", ".pbism", ".platform")

# Solo archivos versionados: evita cache, respaldos locales y salidas de pruebas
archivos = subprocess.run(["git", "ls-files"], cwd=RAIZ, capture_output=True,
                          text=True, check=True).stdout.splitlines()
revisados, malos = 0, []
for nombre in archivos:
    if not nombre.lower().endswith(EXTENSIONES):
        continue
    revisados += 1
    try:
        json.loads((RAIZ / nombre).read_text(encoding="utf-8-sig"))
    except (ValueError, OSError) as e:
        malos.append(f"{nombre}: {e}")

for m in malos:
    print("FALLA " + m)
print(f"{revisados} archivos JSON revisados")
print("todo bien" if not malos else f"{len(malos)} archivo(s) con JSON invalido")
sys.exit(1 if malos else 0)
