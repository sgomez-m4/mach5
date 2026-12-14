# Infraestructura de GCP

Los workflows de `.github/workflows/` despliegan el código y fijan la imagen, las variables, la memoria y la CPU de cada servicio. El resto de la infraestructura se configuró a mano en la consola: cuentas, permisos, tiempos límite, programación de tareas e identidad de GitHub. Este directorio lo deja escrito.

| Archivo | Qué es |
|---|---|
| [gcp.json](gcp.json) | Estado esperado, leído del proyecto el 3-dic-2026 |
| [revisar_infra.py](revisar_infra.py) | Compara `gcp.json` con el proyecto. Con `--aplicar`, crea o corrige lo que falta, sin borrar nunca |

```bash
python infra/revisar_infra.py              # solo lee
python infra/revisar_infra.py --aplicar    # corrige
```

Si cambias algo en la consola, actualiza `gcp.json`. Así el repo sigue siendo la fuente de verdad, y el script avisa cuando alguien cambió algo sin anotarlo.

## Mapa

```
GitHub Actions --(Workload Identity, solo sgomez-m4/mach5)--> github-deployer --> despliega Cloud Run y Workflows

Cloud Scheduler (us-east1, America/Bogota)
  08:00 diario    revision-8k      --(cloud-scheduler-invoker)--> rss-8k                 us-east1
  08:00 diario    revision-6k      --(cloud-scheduler-invoker)--> rss-6k                 europe-west1
  08:00 diario    revision-diaria  --(cloud-scheduler-invoker)--> revision-diaria-china  us-east1
  06:00 1-ene/abr/jul/oct  revision-anual-sec --(workflows-invoker)--> Workflow pipeline-anual (us-east1)
                                                                        --(workflows-runner)--> 16 servicios del pipeline

Los 22 servicios corren como 846229407230-compute, escriben en bucket-edgar (us-east1)
y en BigQuery (us-east1), y llaman a Vertex AI (us-central1).
```

`extraccion-tablas-item2`, `extraccion-xbrl-china-a` y `extraccion-xbrl-china-h` no están en el workflow: se lanzan a mano.

Ningún servicio es público: los monitores solo los invoca `cloud-scheduler-invoker`, y el pipeline solo `workflows-runner`.

## Pendiente de confirmar

Cloud Scheduler dejó de responder cuando se suspendió la facturación. Se leyó el 1-dic-2026, antes del corte, pero sin el reintento ni el plazo de cada job. La zona horaria se dedujo de las corridas: las 08:00 locales caen a las 13:00 UTC.

Al reactivar la facturación, `revisar_infra.py` muestra esos datos. Si algo no coincide, se corrige `gcp.json` o se aplica.

## Mejoras recomendadas

No están aplicadas. Cada una cambia la infraestructura viva, así que conviene hacerlas con la facturación activa y una por una.

1. **Una cuenta propia para los servicios.** Hoy los 22 corren con la cuenta por defecto de Compute, que tiene `roles/editor` en todo el proyecto. Una cuenta `mach5-servicios` con solo lo necesario reduce el daño si un servicio se ve comprometido. Necesita:
   - `bigquery.dataEditor` y `bigquery.jobUser`;
   - `storage.objectAdmin` sobre `bucket-edgar`;
   - `aiplatform.user`.
2. **Una sola región.** Tres servicios viven en `europe-west1`: `rss-6k`, `ejecutar-pipeline-anuales` y `extraccion-20f-md`. Los datos y los otros 19 servicios están en `us-east1`. Moverlos evita tráfico entre continentes y simplifica los despliegues.
   - Pasos: desplegar en `us-east1`, apuntar el job o el workflow a la URL nueva, y borrar el servicio viejo.
   - El bucket `run-sources-...-europe-west1` queda sin uso.
3. **Reintento en Cloud Scheduler.** Desde #40 y #41, los monitores devuelven 500 si ninguna fuente respondió. Con un reintento a los 30 minutos, Scheduler los volvería a lanzar solo.
4. **Limpieza de Artifact Registry.** Cada despliegue deja una imagen nueva y ninguna se borra. Es el 19 % del gasto del año. Una política de limpieza que guarde las 3 últimas por servicio lo baja casi a cero.
