"""Crea en Cloud Monitoring la alerta por correo de errores de los servicios.

Los servicios de functions/ registran sus fallos con severidad ERROR (ver
functions/prueba_severidad.py). Esta alerta avisa por correo cuando aparece
uno en Cloud Run, como mucho una vez por hora por servicio.

    python scripts/crear_alerta_errores.py correo@empresa.com            # muestra lo que haria
    python scripts/crear_alerta_errores.py correo@empresa.com --crear    # lo crea

El correo se pasa como argumento porque el repo es publico. Usa la sesion de
gcloud; si la alerta o el canal ya existen, no los duplica. Necesita la
facturacion del proyecto activa.
"""
import json
import subprocess
import sys
import urllib.request

PROYECTO = "mach5-gemini-project"
API = f"https://monitoring.googleapis.com/v3/projects/{PROYECTO}"
NOMBRE_ALERTA = "Errores en servicios de Cloud Run"
FILTRO = 'resource.type="cloud_run_revision" AND severity>=ERROR'


def token():
    cmd = ["gcloud", "auth", "print-access-token"]
    r = subprocess.run(["cmd", "/c"] + cmd if sys.platform == "win32" else cmd,
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def llamar(metodo, url, tk, cuerpo=None):
    req = urllib.request.Request(url, method=metodo,
                                 data=json.dumps(cuerpo).encode() if cuerpo else None,
                                 headers={"Authorization": f"Bearer {tk}",
                                          "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main():
    if len(sys.argv) < 2 or "@" not in sys.argv[1]:
        print(__doc__)
        sys.exit(2)
    correo, crear = sys.argv[1], "--crear" in sys.argv
    tk = token()

    canales = llamar("GET", f"{API}/notificationChannels", tk).get("notificationChannels", [])
    canal = next((c for c in canales if c.get("type") == "email"
                  and c.get("labels", {}).get("email_address") == correo), None)
    if canal:
        print(f"canal de correo ya existe: {canal['name']}")
    elif crear:
        canal = llamar("POST", f"{API}/notificationChannels", tk, {
            "type": "email", "displayName": f"Alertas mach5 ({correo})",
            "labels": {"email_address": correo}})
        print(f"canal creado: {canal['name']}")
    else:
        print(f"crearia el canal de correo para {correo}")

    politicas = llamar("GET", f"{API}/alertPolicies", tk).get("alertPolicies", [])
    if any(p.get("displayName") == NOMBRE_ALERTA for p in politicas):
        print(f"la alerta «{NOMBRE_ALERTA}» ya existe")
        return
    politica = {
        "displayName": NOMBRE_ALERTA,
        "combiner": "OR",
        "conditions": [{
            "displayName": "Linea con severidad ERROR en Cloud Run",
            "conditionMatchedLog": {
                "filter": FILTRO,
                "labelExtractors": {"servicio": "EXTRACT(resource.labels.service_name)"},
            },
        }],
        "alertStrategy": {"notificationRateLimit": {"period": "3600s"}, "autoClose": "604800s"},
        "documentation": {"mimeType": "text/markdown", "content":
            "Un servicio de mach5 registro un error. El campo `servicio` dice cual. "
            "Para ver el detalle, en Logs Explorer: "
            "`resource.labels.service_name=\"<servicio>\" AND severity>=ERROR`."},
        "notificationChannels": [canal["name"]] if canal else [],
    }
    if crear:
        p = llamar("POST", f"{API}/alertPolicies", tk, politica)
        print(f"alerta creada: {p['name']}")
    else:
        print("crearia esta alerta:")
        print(json.dumps(politica, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
