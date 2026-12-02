import functions_framework
import io
import json
import re
import time
from datetime import datetime, date

from google.cloud import storage
from google.cloud import bigquery


def log(*partes, severidad="INFO", **_):
    """Como print, pero en una linea JSON que Cloud Logging lee con su severidad.
    ERROR alimenta Error Reporting y las alertas; WARNING marca un plan B esperado."""
    import json as _json
    print(_json.dumps({"severity": severidad, "message": " ".join(str(p) for p in partes)},
                      ensure_ascii=False), flush=True)

# =========================================================
# CONFIGURACION
# =========================================================
PROJECT_ID = "mach5-gemini-project"
BUCKET_NAME = "bucket-edgar"
DATASET_ID = "dataset_integrado"
CONFIG_METRICS_BLOB = "config/financial_metrics.json"

SOURCE_PREFIXES = [
    "financial_raw_10k/",
    "financial_raw_20f/",
    "financial_raw_china/",
]

TARGET_PREFIX = "financiera-normalizada-json/"

# =========================================================
# QA: metricas Tier 1 que toda empresa deberia tener
# =========================================================
TIER1_METRICAS = [
    "revenue",
    "operating_income",
    "operating_margin",
    "net_income",
    "net_margin",
    "ebitda",
    "total_assets",
    "total_liabilities",
    "equity",
    "cash_equivalents",
    "long_term_debt",
    "net_debt",
    "capex",
    "depreciation_amortization",
]
TIER1_MINIMO = 10

# Pasadas maximas al resolver formulas derivadas. Con 4 alcanza para cadenas como
# net_debt -> net_debt_ratio; el bucle corta solo en cuanto una pasada no resuelve
# nada nuevo, asi que este tope es solo una red contra dependencias circulares.
MAX_PASADAS_DERIVADAS = 4
METRICAS_OBLIGATORIAS = ["revenue", "net_income", "total_assets"]


# =========================================================
# CARGAR CONFIGURACIONES
# =========================================================
def cargar_config_metrics():
    storage_client = storage.Client(project=PROJECT_ID)
    bucket = storage_client.bucket(BUCKET_NAME)
    blob = bucket.blob(CONFIG_METRICS_BLOB)
    raw = blob.download_as_text(encoding="utf-8").strip().lstrip('\ufeff')
    return json.loads(raw)


def cargar_crosswalk():
    storage_client = storage.Client(project=PROJECT_ID)
    bucket = storage_client.bucket(BUCKET_NAME)
    blob = bucket.blob("config/xbrl_crosswalk.json")
    raw = blob.download_as_text(encoding="utf-8").strip().lstrip('\ufeff')
    data = json.loads(raw)
    # El orden del archivo expresa la preferencia entre alternativas que miden
    # lo mismo por vias distintas; se conserva para poder desempatar.
    for i, item in enumerate(data):
        item["_orden"] = i
    # Lista completa; un (taxonomy, source_tag) puede mapear a varias metricas
    return data


def crosswalk_lookup(crosswalk, taxonomy, source_tag):
    """Devuelve las entradas del crosswalk que coinciden con el fact."""
    return [
        item for item in crosswalk
        if item.get("taxonomy") == taxonomy and item.get("source_tag") == source_tag
    ]


def cargar_fx_rates():
    """Carga la tabla fx_rates de BigQuery y devuelve dict (currency, anio) -> rate."""
    bq_client = bigquery.Client(project=PROJECT_ID)
    query = f"""
        SELECT currency, rate_date, rate_to_usd
        FROM `{PROJECT_ID}.{DATASET_ID}.fx_rates`
    """
    result = bq_client.query(query).result()
    rates = {}
    for row in result:
        anio = row.rate_date.year
        rates[(str(row.currency).upper(), anio)] = row.rate_to_usd
    return rates


# =========================================================
# LECTURA DE JSON RAW
# =========================================================
def leer_todos_raw():
    storage_client = storage.Client(project=PROJECT_ID)
    bucket = storage_client.bucket(BUCKET_NAME)
    registros = []

    for prefix in SOURCE_PREFIXES:
        blobs = list(bucket.list_blobs(prefix=prefix))
        for blob in blobs:
            if not blob.name.endswith(".json"):
                continue
            try:
                contenido = blob.download_as_text(encoding="utf-8").strip().lstrip('\ufeff')
                # Puede ser un array JSON o NDJSON
                if contenido.startswith("["):
                    data = json.loads(contenido)
                    registros.extend(data)
                else:
                    for linea in contenido.splitlines():
                        linea = linea.strip()
                        if linea:
                            registros.append(json.loads(linea))
            except Exception as e:
                log(f"  ✗ Error leyendo {blob.name}: {e}", severidad="ERROR")
        print(f"  → {prefix}: {len([r for r in registros if True])} registros totales acumulados")

    return registros


# =========================================================
# NORMALIZACION
# =========================================================
def convertir_a_usd_millions(registro, fx_rates, fx_sustituidas=None):
    """
    Convierte raw_value a USD millions.
    - Para XBRL US (unit USD, taxonomies us-gaap): el valor suele estar en USD reales.
      Se divide por 1e6 para millones. Si la unidad trae 'M' o el valor es enorme, se
      normaliza.
    - Para otras monedas: multiplica por fx_rate y divide por 1e6.
    """
    # Los raw de 20-F traen el codigo de moneda en minusculas ("usd", "brl"),
    # mientras que fx_rates lo guarda en mayusculas. Sin normalizar, la
    # comparacion con "USD" falla y la busqueda en fx_rates no encuentra la
    # tasa, por lo que el registro se descartaba en silencio (AZUL, CPA, LTM).
    currency = str(registro.get("currency") or "USD").upper()
    raw_value = registro.get("raw_value")
    unit = registro.get("unit", currency)

    if raw_value is None:
        return None

    try:
        valor = float(raw_value)
    except (ValueError, TypeError):
        return None

    # Escala implicita en la unidad (edgartools a veces reporta en millones)
    escala = 1.0
    unit_lower = str(unit).lower()
    if any(s in unit_lower for s in ["millions", "m ", "mm", "million", "1000000"]):
        escala = 1e6
    elif any(s in unit_lower for s in ["thousands", "k "]):
        escala = 1e3
    elif "billion" in unit_lower:
        escala = 1e9

    # Si el valor crudo ya parece estar en millones (magnitud grande para estos tags),
    # no re-escalar. Heuristica: si unit dice "USD" puro y valor > 1e9, dividir por 1e6.
    # De lo contrario asumimos que el valor ya viene en la unidad base.
    valor_en_moneda = valor * escala if escala != 1.0 else valor

    if currency == "USD":
        valor_usd = valor_en_moneda
    else:
        anio = registro.get("fiscal_year")
        rate = fx_rates.get((currency, anio))
        if rate is None:
            # Fallback: la tasa mas cercana disponible para esa moneda. Con un
            # solo ejercicio esto era inocuo; sobre una serie temporal no lo es,
            # porque convierte todos los anios con la misma tasa y un movimiento
            # cambiario se lee como movimiento del negocio. Se deja registro.
            candidatos = {k[1]: v for k, v in fx_rates.items() if k[0] == currency}
            if candidatos:
                anio_cercano = min(candidatos, key=lambda a: abs(a - anio))
                rate = candidatos[anio_cercano]
                if fx_sustituidas is not None:
                    fx_sustituidas.add((currency, anio, anio_cercano))
            else:
                log(f"    ⚠ Sin fx_rate para {currency} {anio}", severidad="WARNING")
                return None
        valor_usd = valor_en_moneda * rate

    # Normalizar a millones de USD
    # Si unit ya era millones -> valor_en_moneda esta en millones; else es en unidades, /1e6
    if escala == 1.0:
        valor_usd_m = valor_usd / 1e6
    else:
        valor_usd_m = valor_usd

    return round(valor_usd_m, 4)


def detectar_ultimo_anio_por_empresa(registros):
    """Normaliza fiscal_year a entero y devuelve el ultimo ejercicio de cada empresa.

    Antes esta funcion ademas descartaba los ejercicios anteriores, y lo hacia
    antes de acumular. Como extraccion-xbrl-10k lee tres ejercicios de cada
    filing, eso significaba tirar dos anios de historia que ya estaban
    extraidos: ninguna tabla los veia. Ahora la serie completa sigue adelante y
    el recorte se aplica al final, solo sobre financial_fact.
    """
    anios_por_empresa = {}
    validos = []

    for r in registros:
        company = r.get("company")
        anio = r.get("fiscal_year")
        if company is None or anio is None:
            continue
        try:
            anio = int(anio)
        except (ValueError, TypeError):
            continue
        r["fiscal_year"] = anio
        validos.append(r)
        anios_por_empresa.setdefault(company, set()).add(anio)

    ultimo_anio = {}
    for company in sorted(anios_por_empresa):
        anios = sorted(anios_por_empresa[company])
        ultimo_anio[company] = anios[-1]
        print(f"  → {company}: ejercicios {anios} | ultimo = {anios[-1]}")

    return validos, ultimo_anio


def normalizar_signo_capex(acumulado):
    """Deja capex siempre en negativo, la convencion que documenta el config.

    El signo depende del tag de origen: las lineas de pago se etiquetan en
    positivo (es un importe desembolsado) mientras que otras vienen ya firmadas
    como salida. Sin unificarlo, capex_depreciation_ratio no se puede comparar
    entre aerolineas: Delta daba 1.84 y United -2.00 midiendo lo mismo.
    """
    ajustadas = []
    for clave, valor in list(acumulado.items()):
        company, anio, metric = clave
        if metric != "capex" or valor is None or valor <= 0:
            continue
        acumulado[clave] = -valor
        ajustadas.append({"company": company, "fiscal_year": anio,
                          "de": round(valor, 4), "a": round(-valor, 4)})

    if ajustadas:
        empresas = sorted({a["company"] for a in ajustadas})
        print(f"  ↳ signo de capex unificado en {len(ajustadas)} registros "
              f"({', '.join(empresas)})")
    return ajustadas


def aplicar_fallback_total_debt(acumulado, data_source_por_metrica, source_tags_por_metrica):
    """
    Si un (company, anio) no reporta total_debt pero si long_term_debt y/o short_term_debt,
    sintetiza total_debt = long_term_debt + short_term_debt.
    Las aerolineas chinas (CAS) reportan la deuda desagregada, sin una linea agregada;
    sin esto net_debt queda sin calcular.
    Analogamente, si falta operating_lease_liability pero existe lease_liabilities,
    se usa esta ultima (bajo CAS/IFRS16 la obligacion de arrendamiento es una sola linea),
    y si falta total_liabilities se deriva de total_assets - equity.
    """
    por_clave = {}
    for (company, anio, metric), valor in acumulado.items():
        por_clave.setdefault((company, anio), {})[metric] = valor

    sintetizados = []
    for (company, anio), valores in por_clave.items():
        if "total_debt" not in valores:
            partes = [m for m in ("long_term_debt", "short_term_debt") if m in valores]
            if partes:
                total = sum(valores[m] for m in partes)
                clave = (company, anio, "total_debt")
                acumulado[clave] = total
                data_source_por_metrica[clave] = "calculated_fallback"
                source_tags_por_metrica[clave] = list(partes)
                sintetizados.append({"company": company, "fiscal_year": anio,
                                     "metric": "total_debt", "desde": partes})
                print(f"    ↳ total_debt sintetizado para {company} {anio} desde {partes}")

        # Muchos emisores US no etiquetan Liabilities: el balance presenta
        # "Total liabilities and stockholders' equity" y el subtotal de pasivos
        # queda sin tag propio (LUV, JBLU y SKYW son asi). Lo unico etiquetado
        # es LiabilitiesCurrent, asi que el problema no es que falte el valor
        # sino que el que hay es solo la porcion corriente.
        #
        # total_assets - equity determina el pasivo de forma exacta, asi que se
        # usa tanto cuando falta como cuando el valor recogido contradice la
        # identidad por mas del margen de redondeo.
        if "total_assets" in valores and "equity" in valores:
            derivado = valores["total_assets"] - valores["equity"]
            reportado = valores.get("total_liabilities")
            activos = valores["total_assets"] or 0

            if reportado is None:
                motivo = "ausente"
            elif activos and abs(derivado - reportado) / abs(activos) > 0.01:
                motivo = "incompleto ({:,.0f} reportado vs {:,.0f} por identidad)".format(
                    reportado, derivado)
            else:
                motivo = None

            if motivo:
                clave = (company, anio, "total_liabilities")
                acumulado[clave] = derivado
                data_source_por_metrica[clave] = "calculated_fallback"
                source_tags_por_metrica[clave] = ["total_assets", "equity"]
                sintetizados.append({"company": company, "fiscal_year": anio,
                                     "metric": "total_liabilities",
                                     "desde": ["total_assets", "equity"],
                                     "motivo": motivo})
                print(f"    ↳ total_liabilities derivado para {company} {anio}: {motivo}")

        # Algunas emisoras declaran el total del pasivo por arrendamiento y su
        # porcion no corriente, pero no la corriente (Aeromexico es asi). La resta
        # la determina de forma exacta y es lo que permite calcular que proporcion
        # vence dentro de doce meses.
        if ("lease_liability_current" not in valores
                and "lease_liability_total" in valores
                and "lease_liability_noncurrent" in valores):
            derivado = valores["lease_liability_total"] - valores["lease_liability_noncurrent"]
            if derivado >= 0:
                clave = (company, anio, "lease_liability_current")
                acumulado[clave] = derivado
                data_source_por_metrica[clave] = "calculated_fallback"
                source_tags_por_metrica[clave] = ["lease_liability_total",
                                                  "lease_liability_noncurrent"]
                sintetizados.append({"company": company, "fiscal_year": anio,
                                     "metric": "lease_liability_current",
                                     "desde": ["lease_liability_total",
                                               "lease_liability_noncurrent"]})

        if "operating_lease_liability" not in valores and "lease_liabilities" in valores:
            clave = (company, anio, "operating_lease_liability")
            acumulado[clave] = valores["lease_liabilities"]
            data_source_por_metrica[clave] = "calculated_fallback"
            source_tags_por_metrica[clave] = ["lease_liabilities"]
            sintetizados.append({"company": company, "fiscal_year": anio,
                                 "metric": "operating_lease_liability",
                                 "desde": ["lease_liabilities"]})

    return sintetizados


def validar_qa(filas_fact):
    """
    Valida la calidad de financial_fact por empresa:
    - Cobertura minima de metricas Tier 1
    - revenue / net_income / total_assets no nulos
    - revenue estrictamente positivo
    Devuelve la lista de advertencias (no aborta la carga).
    """
    advertencias = []
    por_empresa = {}
    for f in filas_fact:
        clave = (f.get("company"), f.get("fiscal_year"))
        por_empresa.setdefault(clave, {})[f.get("canonical_metric")] = f.get("value_usd_m")

    for (company, anio), metricas in sorted(por_empresa.items(), key=lambda x: str(x[0])):
        presentes = [m for m in TIER1_METRICAS if metricas.get(m) is not None]
        if len(presentes) < TIER1_MINIMO:
            faltantes = [m for m in TIER1_METRICAS if metricas.get(m) is None]
            advertencias.append(
                f"{company} {anio}: solo {len(presentes)}/{len(TIER1_METRICAS)} metricas Tier 1 "
                f"(minimo {TIER1_MINIMO}); faltan: {', '.join(faltantes)}"
            )

        for metrica in METRICAS_OBLIGATORIAS:
            if metricas.get(metrica) is None:
                advertencias.append(f"{company} {anio}: {metrica} es null")

        revenue = metricas.get("revenue")
        if revenue is not None and revenue <= 0:
            advertencias.append(f"{company} {anio}: revenue no es positivo ({revenue})")

    for a in advertencias:
        log(f"  ⚠ [QA] {a}", severidad="WARNING")
    if not advertencias:
        print("  ✓ [QA] Sin advertencias")
    return advertencias


def resolver_formula(expr, valores):
    """
    Resuelve una formula simple tipo "op + dep" sobre dict de metricas canonicas.
    """
    expr_limpia = expr.replace(" ", "")
    # Sustituir nombres de metricas por su valor
    for nombre in sorted(valores.keys(), key=len, reverse=True):
        if nombre in expr_limpia:
            expr_limpia = expr_limpia.replace(nombre, f"({valores[nombre]})")
    expr_limpia = re.sub(r'[^0-9+\-*/().]', '', expr_limpia)
    if not expr_limpia or expr_limpia in ("()", ""):
        return None
    try:
        return eval(expr_limpia)  # solo aritmetica sobre numeros saneados
    except Exception:
        return None


@functions_framework.http
def normalizar_financiera(request):
    t0 = time.time()
    print(f"[START] Normalizacion financiera: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    request_args = request.args or {}
    dry_run = (request_args.get("dry_run", "false").lower() == "true")

    config = cargar_config_metrics()
    crosswalk = cargar_crosswalk()
    fx_rates = cargar_fx_rates()
    metrics_def = config["metrics"]

    print(f"[CONFIG] {len(crosswalk)} mappings crosswalk | {len(metrics_def)} metricas definidas")

    # 1. Leer todos los raw
    raw_registros = leer_todos_raw()
    print(f"[RAW] {len(raw_registros)} registros crudos leidos")

    # 1b. Normalizar fiscal_year y ubicar el ultimo ejercicio de cada empresa.
    # La serie completa sigue adelante; el recorte se aplica al final.
    raw_registros, ultimo_anio_por_empresa = detectar_ultimo_anio_por_empresa(raw_registros)
    print(f"[ANIOS] {len(raw_registros)} registros validos "
          f"| {len(ultimo_anio_por_empresa)} empresas")

    # 2. Normalizar cada registro -> fila financial_fact_raw
    filas_raw = []
    fx_sustituidas = set()
    # Acumulador para financial_fact: (company, fiscal_year, canonical_metric) -> valor_usd_m
    acumulado = {}
    source_tags_por_metrica = {}
    data_source_por_metrica = {}
    candidatos_por_metrica = {}
    unmapped = []

    for r in raw_registros:
        mappings = crosswalk_lookup(crosswalk, r.get("taxonomy"), r.get("source_tag"))
        if not mappings:
            unmapped.append(f"{r.get('taxonomy')}:{r.get('source_tag')}")
            continue

        valor_usd_m = convertir_a_usd_millions(r, fx_rates, fx_sustituidas)
        if valor_usd_m is None:
            continue

        filas_raw.append({
            "company": r.get("company"),
            "fiscal_year": r.get("fiscal_year"),
            "taxonomy": r.get("taxonomy"),
            "source_tag": r.get("source_tag"),
            "raw_value": r.get("raw_value"),
            "unit": r.get("unit"),
            "currency": r.get("currency"),
            "period": r.get("period"),
            "context_ref": r.get("context_ref"),
            "data_source": r.get("data_source", "xbrl_tag"),
            "period_end_date": r.get("period_end_date"),
            "extraction_ts": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "raw_json": r.get("raw_json"),
        })

        src = r.get("data_source", "xbrl_tag")
        for m in mappings:
            canonical = m["canonical_metric"]
            clave_acum = (r.get("company"), r.get("fiscal_year"), canonical)
            rol = m.get("rol") or "alternativa"
            candidatos_por_metrica.setdefault(clave_acum, []).append({
                "valor": valor_usd_m,
                "rol": rol,
                "source_tag": r.get("source_tag"),
                "data_source": src,
                "orden": m.get("_orden", 0),
            })

    # Consolidar los candidatos de cada metrica segun el rol de su tag.
    # Antes se sumaba todo lo que mapeara a la misma metrica canonica, lo que
    # duplicaba cuando el filing declara a la vez el agregado y sus partes
    # (OperatingLeaseLiability junto a ...Current y ...Noncurrent), y era
    # directamente incorrecto entre alternativas que miden lo mismo de dos
    # formas (dos tags distintos de ingresos, o efectivo con y sin restringido).
    for clave_acum, candidatos in candidatos_por_metrica.items():
        totales = [c for c in candidatos if c["rol"] == "total"]
        componentes = [c for c in candidatos if c["rol"] == "componente"]

        if totales:
            # El agregado ya contiene a sus partes: gana solo.
            elegidos = [max(totales, key=lambda c: abs(c["valor"]))]
        elif componentes:
            # Sin agregado, las partes se suman entre si.
            elegidos = componentes
        else:
            # Alternativas: miden lo mismo por vias distintas, se toma una sola.
            # Se respeta el orden del crosswalk, que expresa la preferencia.
            elegidos = [min(candidatos, key=lambda c: c["orden"])]

        acumulado[clave_acum] = round(sum(c["valor"] for c in elegidos), 6)
        source_tags_por_metrica[clave_acum] = [c["source_tag"] for c in elegidos]
        fuentes = {c["data_source"] for c in elegidos}
        data_source_por_metrica[clave_acum] = (
            "xbrl_tag" if "xbrl_tag" in fuentes else sorted(fuentes)[0]
        )

    print(f"[MAPEO] {len(filas_raw)} filas raw mapeadas | {len(unmapped)} tags sin mapping")

    # 2b. Fallbacks de deuda antes de derivar (habilita net_debt en aerolineas chinas)
    capex_ajustado = normalizar_signo_capex(acumulado)
    sintetizados = aplicar_fallback_total_debt(
        acumulado, data_source_por_metrica, source_tags_por_metrica
    )
    log(f"[FALLBACK] {len(sintetizados)} metricas sintetizadas", severidad="WARNING")

    # 3. Calcular metricas derivadas y construir financial_fact
    filas_fact = []
    ts = datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")

    # Primero las directas (xbrl/gemini)
    for (company, anio, metric), valor in sorted(acumulado.items()):
        filas_fact.append({
            "company": company,
            "fiscal_year": anio,
            "canonical_metric": metric,
            "value_usd_m": round(valor, 4),
            "data_source": data_source_por_metrica.get((company, anio, metric), "xbrl_tag"),
            "formula_used": None,
            "source_tags": source_tags_por_metrica.get((company, anio, metric), []),
            "extraction_ts": ts,
        })

    # Ahora las derivadas (calculated)
    claves_con_valor = {}
    for (company, anio, metric), valor in acumulado.items():
        claves_con_valor.setdefault((company, anio), {})[metric] = valor

    # Resolucion iterativa: una formula puede depender de otra derivada.
    # net_debt_ratio = net_debt / ebitda necesita que net_debt y ebitda ya esten
    # calculadas, y ambas son derivadas a su vez. Con una sola pasada contra las
    # metricas acumuladas directamente esas formulas nunca resolvian.
    for (company, anio), valores in claves_con_valor.items():
        derivadas = {}
        for _ in range(MAX_PASADAS_DERIVADAS):
            nuevas = 0
            disponibles = dict(valores)
            disponibles.update(derivadas)
            for metric, def_metrica in metrics_def.items():
                formula = def_metrica.get("formula")
                if not formula:
                    continue
                # No recalcular lo ya resuelto ni pisar un valor reportado directamente
                if metric in derivadas or metric in valores:
                    continue
                resultado = resolver_formula(formula, disponibles)
                if resultado is None:
                    continue
                derivadas[metric] = resultado
                nuevas += 1
            if nuevas == 0:
                break

        for metric, resultado in derivadas.items():
            filas_fact.append({
                "company": company,
                "fiscal_year": anio,
                "canonical_metric": metric,
                "value_usd_m": round(resultado, 4),
                "data_source": "calculated",
                "formula_used": metrics_def[metric].get("formula"),
                "source_tags": [],
                "extraction_ts": ts,
            })

        no_resueltas = [
            m for m, d in metrics_def.items()
            if d.get("formula") and m not in derivadas and m not in valores
        ]
        if no_resueltas:
            log(f"    ⚠ {company} {anio}: sin dependencias para {', '.join(sorted(no_resueltas))}", severidad="WARNING")

    # financial_fact conserva su contrato -un solo ejercicio, el ultimo vigente de
    # cada empresa- porque es lo que consumen las vistas y el modelo de Power BI.
    # La serie completa va aparte, a financial_fact_history.
    filas_historia = filas_fact
    filas_fact = [f for f in filas_historia
                  if f.get("fiscal_year") == ultimo_anio_por_empresa.get(f.get("company"))]
    anios_historia = sorted({f.get("fiscal_year") for f in filas_historia
                             if f.get("fiscal_year") is not None})

    print(f"[RESULTADO] {len(filas_fact)} filas del ultimo ejercicio "
          f"| {len(filas_historia)} filas de historia {anios_historia} "
          f"| {len(filas_raw)} filas raw")

    if fx_sustituidas:
        detalle = sorted(f"{m} {a}→tasa de {u}" for m, a, u in fx_sustituidas)
        log(f"  ⚠ {len(fx_sustituidas)} conversiones usaron la tasa de otro "
              f"ejercicio: {', '.join(detalle)}", severidad="WARNING")
        print("    → agregar esas tasas a dataset_integrado.fx_rates")

    # 3b. Validacion QA sobre financial_fact
    print("[QA] Validando cobertura y consistencia por empresa")
    qa_warnings = validar_qa(filas_fact)

    # 4. Subir JSON normalizado a GCS y cargar a BQ
    if not dry_run:
        storage_client = storage.Client(project=PROJECT_ID)
        bucket = storage_client.bucket(BUCKET_NAME)

        # JSON de resumen por empresa
        resumen_blob = bucket.blob(f"{TARGET_PREFIX}resumen_normalizado_{datetime.now().strftime('%Y%m%d%H%M%S')}.json")
        resumen_blob.upload_from_string(
            json.dumps({"filas_fact": filas_fact, "filas_raw": filas_raw,
                        "unmapped": unmapped, "qa_warnings": qa_warnings}, ensure_ascii=False),
            content_type="application/json",
        )

        bq_client = bigquery.Client(project=PROJECT_ID)

        def cargar(tabla, filas):
            if not filas:
                return "Sin filas"
            ndjson = "\n".join(json.dumps(r, ensure_ascii=False) for r in filas) + "\n"
            job_config = bigquery.LoadJobConfig(
                source_format=bigquery.SourceFormat.NEWLINE_DELIMITED_JSON,
                autodetect=True,
                write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
            )
            job = bq_client.load_table_from_file(io.BytesIO(ndjson.encode("utf-8")), tabla, job_config=job_config)
            job.result()
            return f"Cargadas {len(filas)} filas"

        r1 = cargar(f"{DATASET_ID}.financial_fact_raw", filas_raw)
        r2 = cargar(f"{DATASET_ID}.financial_fact", filas_fact)
        r3 = cargar(f"{DATASET_ID}.financial_fact_history", filas_historia)
        print(f"[BQ] raw: {r1} | fact: {r2} | history: {r3}")
    else:
        r1 = "dry_run"
        r2 = "dry_run"
        r3 = "dry_run"

    t_total = round(time.time() - t0, 2)
    print(f"[END] Finalizado en {t_total}s")

    return {
        "status": "ok",
        "dry_run": dry_run,
        "total_registros_raw": len(filas_raw),
        "total_filas_fact": len(filas_fact),
        "total_filas_historia": len(filas_historia),
        "anios_historia": anios_historia,
        "tags_sin_mapping": len(unmapped),
        "unmapped_sample": sorted(set(unmapped))[:20],
        "ultimo_anio_por_empresa": ultimo_anio_por_empresa,
        "metricas_sintetizadas": sintetizados,
        "capex_signo_ajustado": len(capex_ajustado),
        "fx_tasas_sustituidas": [
            {"moneda": m, "fiscal_year": a, "tasa_usada_de": u}
            for m, a, u in sorted(fx_sustituidas)],
        "qa_warnings": qa_warnings,
        "carga_raw": r1,
        "carga_history": r3,
        "carga_fact": r2,
        "tiempo_segundos": t_total,
    }, 200