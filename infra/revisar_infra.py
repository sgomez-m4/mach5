"""Compara la infraestructura de GCP con infra/gcp.json y, si se pide, la corrige.

    python infra/revisar_infra.py              # solo lee y muestra diferencias
    python infra/revisar_infra.py --aplicar    # ademas crea o corrige lo que falta

Usa la sesion de gcloud. Con --aplicar:
- agrega roles faltantes a las cuentas de servicio;
- ajusta timeout y maximo de instancias de Cloud Run;
- da permiso de invocar a quien falte;
- crea o actualiza los jobs de Cloud Scheduler.

Nunca borra nada: un rol o un invocador de mas solo se informa. Imagen, variables,
memoria y CPU de Cloud Run no se tocan aqui, porque las fijan los workflows de
despliegue. Termina con codigo 1 si hay diferencias.
"""
import json
import pathlib
import subprocess
import sys

AQUI = pathlib.Path(__file__).resolve().parent
CFG = json.loads((AQUI / "gcp.json").read_text(encoding="utf-8"))
P = CFG["proyecto"]
APLICAR = "--aplicar" in sys.argv
difs = []


def cuenta(nombre):
    if nombre.endswith("-compute"):
        return f"{nombre}@developer.gserviceaccount.com"
    return f"{nombre}@{P}.iam.gserviceaccount.com"


def gcloud(*args, leer=True):
    cmd = ["gcloud", *args, "--project", P] + (["--format=json"] if leer else ["--quiet"])
    r = subprocess.run(["cmd", "/c", *cmd] if sys.platform == "win32" else cmd,
                       capture_output=True, text=True, encoding="utf-8")
    if r.returncode:
        raise RuntimeError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "error de gcloud")
    return json.loads(r.stdout or "null") if leer else r.stdout


def diferencia(texto, *correccion):
    """Registra una diferencia y, con --aplicar, corre el comando gcloud que la corrige."""
    difs.append(texto)
    print(f"  ≠ {texto}")
    if correccion:
        if APLICAR:
            try:
                gcloud(*correccion, leer=False)
                print("    corregido")
            except RuntimeError as e:
                print(f"    no se pudo corregir: {e}")
        else:
            print("    se corrige con --aplicar")


def seccion(nombre, funcion):
    print(f"== {nombre}")
    try:
        funcion()
    except RuntimeError as e:
        difs.append(f"{nombre}: no se pudo leer")
        print(f"  ? no se pudo leer: {e}")


# ---------------------------------------------------------------- cuentas y roles
def cuentas():
    existentes = {c["email"] for c in gcloud("iam", "service-accounts", "list")}
    politica = gcloud("projects", "get-iam-policy", P)
    roles_de = {}
    for b in politica["bindings"]:
        for m in b["members"]:
            roles_de.setdefault(m, set()).add(b["role"])
    for nombre, c in CFG["cuentas_de_servicio"].items():
        email = cuenta(nombre)
        if email not in existentes:
            diferencia(f"{nombre}: la cuenta no existe (crearla a mano: {c['uso']})")
            continue
        tiene = roles_de.get(f"serviceAccount:{email}", set())
        for rol in sorted(set(c["roles"]) - tiene):
            diferencia(f"{nombre}: falta {rol}", "projects", "add-iam-policy-binding", P,
                       f"--member=serviceAccount:{email}", f"--role={rol}", "--condition=None")
        for rol in sorted(tiene - set(c["roles"])):
            diferencia(f"{nombre}: tiene {rol}, que gcp.json no lista (no se quita)")
    print(f"  {len(CFG['cuentas_de_servicio'])} cuentas revisadas")


def identidad_github():
    w = CFG["workload_identity"]
    prov = gcloud("iam", "workload-identity-pools", "providers", "describe", w["proveedor"],
                  f"--workload-identity-pool={w['pool']}", "--location=global")
    if prov.get("attributeCondition") != w["condicion"]:
        diferencia(f"condicion de {w['proveedor']}: {prov.get('attributeCondition')!r}, se espera {w['condicion']!r}")
    else:
        print(f"  {w['proveedor']} solo acepta {w['condicion'].split('==')[1]}")


# ---------------------------------------------------------------- Cloud Run
def cloud_run():
    cr = CFG["cloud_run"]
    vivos = {s["metadata"]["name"]: s for s in gcloud("run", "services", "list")}
    for nombre, e in cr["servicios"].items():
        s = vivos.get(nombre)
        if not s:
            diferencia(f"{nombre}: no existe (lo crea su workflow de despliegue)")
            continue
        region = s["metadata"]["labels"]["cloud.googleapis.com/location"]
        if region != e["region"]:
            diferencia(f"{nombre}: esta en {region}, gcp.json dice {e['region']}")
            continue
        t = s["spec"]["template"]
        c = t["spec"]["containers"][0]["resources"]["limits"]
        maximo = int(t["metadata"].get("annotations", {}).get("autoscaling.knative.dev/maxScale", 0))
        if t["spec"].get("timeoutSeconds") != e["timeout"] or maximo != e["max_instancias"]:
            diferencia(f"{nombre}: timeout {t['spec'].get('timeoutSeconds')} y max {maximo}, "
                       f"se espera {e['timeout']} y {e['max_instancias']}",
                       "run", "services", "update", nombre, f"--region={region}",
                       f"--timeout={e['timeout']}", f"--max-instances={e['max_instancias']}")
        if (c.get("memory"), c.get("cpu")) != (e["memoria"], e["cpu"]):
            diferencia(f"{nombre}: {c.get('memory')}/{c.get('cpu')} CPU, gcp.json dice "
                       f"{e['memoria']}/{e['cpu']} (lo fija su workflow de despliegue)")
        if not t["spec"].get("serviceAccountName", "").startswith(cr["cuenta"]):
            diferencia(f"{nombre}: corre como {t['spec'].get('serviceAccountName')}")
        politica = gcloud("run", "services", "get-iam-policy", nombre, f"--region={region}")
        tiene = {m for b in (politica or {}).get("bindings", []) if b["role"] == "roles/run.invoker"
                 for m in b["members"]}
        quiere = {f"serviceAccount:{cuenta(n)}" for n in e.get("invocadores", [])}
        for m in sorted(quiere - tiene):
            diferencia(f"{nombre}: {m.split(':')[1]} no puede invocarlo", "run", "services",
                       "add-iam-policy-binding", nombre, f"--region={region}", f"--member={m}",
                       "--role=roles/run.invoker")
        for m in sorted(tiene - quiere):
            publico = " (¡PUBLICO!)" if m in ("allUsers", "allAuthenticatedUsers") else ""
            diferencia(f"{nombre}: {m} puede invocarlo{publico} y gcp.json no lo lista (no se quita)")
    print(f"  {len(cr['servicios'])} servicios revisados")


# ---------------------------------------------------------------- Scheduler y Workflows
def url_servicio(nombre):
    region = CFG["cloud_run"]["servicios"][nombre]["region"]
    return f"https://{nombre}-{CFG['numero_proyecto']}.{region}.run.app/"


def destino(job):
    if "servicio" in job:
        return url_servicio(job["servicio"])
    wf = CFG["workflows"][job["workflow"]]
    return (f"https://workflowexecutions.googleapis.com/v1/projects/{P}/locations/"
            f"{wf['region']}/workflows/{job['workflow']}/executions")


def comando_job(verbo, nombre, job, sch):
    args = ["scheduler", "jobs", verbo, "http", nombre, f"--location={sch['ubicacion']}",
            f"--schedule={job['horario']}", f"--time-zone={sch['zona_horaria']}",
            f"--uri={destino(job)}", f"--http-method={job['metodo']}"]
    if "servicio" in job:
        args += [f"--oidc-service-account-email={cuenta(job['cuenta'])}", f"--oidc-token-audience={destino(job)}"]
    else:
        args += [f"--oauth-service-account-email={cuenta(job['cuenta'])}"]
    return args


def scheduler():
    sch = CFG["cloud_scheduler"]
    vivos = {j["name"].rsplit("/", 1)[1]: j
             for j in gcloud("scheduler", "jobs", "list", f"--location={sch['ubicacion']}")}
    for nombre, job in sch["jobs"].items():
        j = vivos.get(nombre)
        if not j:
            diferencia(f"{nombre}: no existe", *comando_job("create", nombre, job, sch))
            continue
        h = j.get("httpTarget", {})
        sa = (h.get("oidcToken") or h.get("oauthToken") or {}).get("serviceAccountEmail")
        actual = (j.get("schedule"), j.get("timeZone"), h.get("uri"), h.get("httpMethod"), sa)
        esperado = (job["horario"], sch["zona_horaria"], destino(job), job["metodo"], cuenta(job["cuenta"]))
        if actual != esperado:
            diferencia(f"{nombre}: {actual} se espera {esperado}", *comando_job("update", nombre, job, sch))
        print(f"  {nombre}: estado {j.get('state')}, reintentos {j.get('retryConfig', {})}, "
              f"plazo {j.get('attemptDeadline')}")


def workflows():
    for nombre, w in CFG["workflows"].items():
        d = gcloud("workflows", "describe", nombre, f"--location={w['region']}")
        if not d.get("serviceAccount", "").endswith(cuenta(w["cuenta"])):
            diferencia(f"{nombre}: corre como {d.get('serviceAccount')}")
        else:
            print(f"  {nombre}: {d.get('state')}, como {w['cuenta']}")


def almacenamiento():
    for nombre, b in CFG["almacenamiento"].items():
        d = gcloud("storage", "buckets", "describe", f"gs://{nombre}")
        if d.get("location", "").lower() != b["region"]:
            diferencia(f"{nombre}: en {d.get('location')}, gcp.json dice {b['region']}")
        else:
            print(f"  {nombre}: {b['region']}")


for nombre, f in [("Cuentas de servicio y roles", cuentas), ("Workload Identity de GitHub", identidad_github),
                  ("Cloud Run", cloud_run), ("Cloud Scheduler", scheduler), ("Workflows", workflows),
                  ("Almacenamiento", almacenamiento)]:
    seccion(nombre, f)

print(f"\n{len(difs)} diferencia(s)" if difs else "\nsin diferencias")
sys.exit(1 if difs else 0)
