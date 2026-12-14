import functions_framework
import time
import os
from google.cloud import storage
from google import genai
from google.genai import types


def log(*partes, severidad="INFO", **_):
    """Como print, pero en una linea JSON que Cloud Logging lee con su severidad.
    ERROR alimenta Error Reporting y las alertas; WARNING marca un plan B esperado."""
    import json as _json
    print(_json.dumps({"severity": severidad, "message": " ".join(str(p) for p in partes)},
                      ensure_ascii=False), flush=True)

# =====================================================================
# CONFIGURACIONES DE ENTORNO Y PROYECTO
# =====================================================================
PROJECT_ID = "mach5-gemini-project"
LOCATION = "global" 
MODEL_NAME = "gemini-3-flash-preview"

# Ajuste de Prefijos para las carpetas dedicadas a los 20-F
BUCKET_NAME = "bucket-edgar"
SOURCE_PREFIX = "20f-flota-md/"
TARGET_PREFIX = "20f-flota-json/"

# =====================================================================
# SYSTEM INSTRUCTION (Optimizado para 20-F e Item 4 Internacional)
# =====================================================================
SYSTEM_INSTRUCTION = """
Actúa como experto en ingeniería de datos aéreos, consultoría de flota y Business Intelligence.
Tu tarea es extraer datos de las tablas e informes de flota a partir de los reportes anuales SEC Form 20-F (Item 4 / 4.B / 4.D) de aerolíneas internacionales y devolver estrictamente un JSON válido.

### ESQUEMA 1: current_fleet_fact
Campos obligatorios:
- fleet_id: concatenación única (airline_year_model_ownership)
- airline: nombre de la aerolínea
- report_year: ejercicio al que corresponde ESA cifra (entero). No es el año
  del documento: si la tabla presenta varias columnas de años, cada columna
  produce sus propias filas con su propio report_year.
- aircraft_type: modelo exacto del avión (ej. A320neo, Boeing 737-800)
- ownership_type: "Owned", "Operating Lease", o "Finance Lease"
- quantity: cantidad de aeronaves activas/en flota (entero)
- seating_capacity_avg: capacidad promedio de asientos (entero o null)
- average_age_years: edad promedio de la sub-flota (float o null)
- remaining_lease_years: años restantes promedio del arrendamiento (float o null; usar null si es "Owned")

### ESQUEMA 2: order_book_fact
Campos obligatorios:
- order_id: concatenación única (airline_reportyear_model_deliveryyear)
- airline: nombre de la aerolínea
- report_year: año del reporte financiero (entero)
- aircraft_type: modelo exacto del avión comprometido
- delivery_period: año de entrega esperado (string, ej. "2026", "2027-2029", "After 2028")
- quantity_committed: cantidad de aeronaves comprometidas en el order book (entero)

Reglas Críticas de Datos:
1. Desnormaliza las columnas dinámicas de propiedad, tipos de arrendamiento y años de entrega directamente en filas individuales.
2. Devuelve ÚNICAMENTE un objeto JSON estructurado con dos claves raíz: "current_fleet" y "future_commitments". No incluyas bloques de código ni formatos markdown (como ```json) en tu respuesta.

REGLA DE EJERCICIOS MÚLTIPLES (importante):
Las tablas de flota suelen mostrar varios cierres anuales en columnas contiguas, por
ejemplo "As of December 31: 2025 | 2024 | 2023". Emite una fila por cada combinación
de aeronave, tipo de propiedad Y AÑO. Una tabla con cuatro tipos de aeronave y tres
columnas de años produce doce filas, no cuatro. No descartes las columnas anteriores,
no las promedies y no las sumes: cada una es un ejercicio distinto.

Esto aplica solo a la flota (current_fleet). En order_book_fact, report_year sigue
siendo el ejercicio del reporte y delivery_period el año de entrega comprometido.
"""


def reintentar_con_menos_razonamiento(response, client, contents, config):
    """Repite la llamada con menos razonamiento si la respuesta salio truncada.

    Devuelve la nueva respuesta, o None si no hacia falta reintentar o si el
    reintento no fue posible; el llamador se queda entonces con la original.

    El presupuesto de max_output_tokens lo comparten el razonamiento y la salida.
    Con thinking_level alto el modelo puede gastar casi todo pensando y devolver
    un JSON cortado a medias, que aguas abajo aparece como un generico "no es
    JSON valido" sin pista de la causa. Le paso a extraccion-json-china, que
    gasto 62,911 tokens de razonamiento contra 2,610 de salida y perdio la flota
    entera de China Eastern.

    Se baja el nivel solo cuando hace falta, no de entrada: en 90 dias ninguna
    extraccion de este servicio se trunco, asi que bajarlo siempre seria perder
    calidad sin ganar nada.
    """
    try:
        candidato = response.candidates[0] if response.candidates else None
        finish = getattr(candidato, "finish_reason", None)
        if finish is None or "MAX_TOKENS" not in str(finish):
            return None

        uso = response.usage_metadata
        log(
            "      ⚠️  Respuesta truncada por limite de tokens: "
            f"razonamiento={getattr(uso, 'thoughts_token_count', '?')}, "
            f"salida={getattr(uso, 'candidates_token_count', '?')}."
        , severidad="WARNING")

        nivel = getattr(getattr(config, "thinking_config", None), "thinking_level", "")
        if str(nivel).upper().endswith("LOW"):
            print("      (ya estaba en el nivel minimo; no hay reintento posible)")
            return None

        print("      ↻ Reintentando con thinking_level=LOW")
        config_low = config.model_copy(deep=True)
        config_low.thinking_config = types.ThinkingConfig(thinking_level="LOW")
        return client.models.generate_content(
            model=MODEL_NAME, contents=contents, config=config_low
        )
    except Exception as e:
        # Ni la deteccion ni el reintento deben romper la extraccion: si algo
        # falla aqui, el llamador se queda con la respuesta original.
        log(f"      (no se pudo reintentar con menos razonamiento: {e})", severidad="WARNING")
        return None


def process_with_gemini(text_content):
    client = genai.Client(
        vertexai=True,
        project=PROJECT_ID,
        location=LOCATION
    )

    contents = f"Procesa el siguiente texto Markdown de la sección de flota (20-F) y extrae los datos al formato JSON estructurado requerido:\n\n{text_content}"
    
    # -----------------------------------------------------------------
    # CONFIGURACIÓN PRINCIPAL: Gemini 3 con Razonamiento Avanzado
    # -----------------------------------------------------------------
    config_principal = types.GenerateContentConfig(
        temperature=0.0,
        top_p=0.95,
        max_output_tokens=65535,
        response_mime_type="application/json",
        system_instruction=SYSTEM_INSTRUCTION,
        safety_settings=[
            types.SafetySetting(category="HARM_CATEGORY_HATE_SPEECH", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_DANGEROUS_CONTENT", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_SEXUALLY_EXPLICIT", threshold="OFF"),
            types.SafetySetting(category="HARM_CATEGORY_HARASSMENT", threshold="OFF")
        ],
        thinking_config=types.ThinkingConfig(
            thinking_level="HIGH"
        )
    )

    try:
        print(f"   🤖 Intentando extracción principal con {MODEL_NAME}...")
        response = client.models.generate_content(
            model=MODEL_NAME,
            contents=contents,
            config=config_principal,
        )
        
        # Si el modelo principal responde con éxito, devolvemos el JSON
        if response.text and len(response.text.strip()) > 10:
            response = reintentar_con_menos_razonamiento(
                response, client, contents, config_principal) or response
            return response.text
            
        log("   ⚠️ El modelo principal retornó una estructura vacía (None).", severidad="WARNING")
        
    except Exception as e:
        log(f"   ⚠️ Error en el modelo principal: {e}", severidad="WARNING")

    # -----------------------------------------------------------------
    # 🚀 CONFIGURACIÓN DE CONTINGENCIA (FALLBACK): Gemini 2.5 Flash
    # -----------------------------------------------------------------
    # Usamos un modelo de producción con alta estabilidad para estructuras masivas
    log("   ♻️ Activando Fallback: Procesando con gemini-2.5-flash...", severidad="WARNING")
    config_fallback = types.GenerateContentConfig(
        temperature=0.0,
        top_p=0.95,
        max_output_tokens=65535,
        response_mime_type="application/json",
        system_instruction=SYSTEM_INSTRUCTION,
        safety_settings=config_principal.safety_settings
        # Omitimos thinking_config para maximizar la velocidad y estabilidad del output
    )
    
    try:
        response_fallback = client.models.generate_content(
            model="gemini-2.5-flash",
            contents=contents,
            config=config_fallback,
        )
        print("   ✅ Extracción exitosa completada mediante el modelo de Fallback.")
        return response_fallback.text
        
    except Exception as e_fallback:
        log(f"   ❌ Error crítico en el modelo de contingencia: {e_fallback}", severidad="ERROR")
        return None

# =====================================================================
# DISPARADOR HTTP PRINCIPAL
# =====================================================================
@functions_framework.http
def extract_fleet_20f_http(request):
    t_inicio_total = time.time()
    print(f"[START] Inicio de procesamiento AI para 20-F: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    storage_client = storage.Client()
    bucket = storage_client.bucket(BUCKET_NAME)
    
    archivos_procesados = []
    archivos_omitidos = []
    errores = []

    # Escaneo inicial del directorio 20f-flota-md/
    t_list = time.time()
    blobs = list(bucket.list_blobs(prefix=SOURCE_PREFIX))
    t_list = round(time.time() - t_list, 2)
    
    total_md = sum(1 for b in blobs if b.name.endswith(".md"))
    print(f"[LISTADO] {total_md} fragmentos de flota .md encontrados en {t_list}s")

    procesados_count = 0
    omitidos_count = 0
    errores_count = 0

    for idx, blob in enumerate(blobs, 1):
        if not blob.name.endswith(".md"):
            continue

        t_archivo = time.time()
        file_name_only = blob.name.split("/")[-1]
        
        # Mapeo de nombre: aeromex-2025-20f_Flota_filtrado.md -> aeromex-2025-20f_Flota_filtrado.json
        output_file_name = file_name_only.replace(".md", ".json")
        target_path = f"{TARGET_PREFIX}{output_file_name}"

        # --- Verificación de Idempotencia (Evitar reprocesar gastos en la API) ---
        t_check = time.time()
        ya_existe = bucket.blob(target_path).exists()
        t_check = round(time.time() - t_check, 3)
        
        if ya_existe:
            omitidos_count += 1
            archivos_omitidos.append(target_path)
            print(f"[{idx}] OMITIDO VIA CHECK ({t_check}s) -> {target_path}")
            continue

        print(f"[{idx}] ENVIANDO A AI -> {blob.name}")
        
        # --- Descarga del fragmento ---
        t_download = time.time()
        content = blob.download_as_text()
        t_download = round(time.time() - t_download, 2)
        print(f"      ↳ GCS Download: {t_download}s | Peso: {len(content):,} caracteres")

        try:
            # --- Inferencia Estricta con Gemini 3 Flash Preview ---
            t_gemini = time.time()
            json_output = process_with_gemini(content)
            
            # 🚨 AGREGA ESTA VALIDACIÓN AQUÍ:
            if not json_output:
                log(f"  ⚠️ Alerta: Gemini no pudo estructurar el JSON para {blob.name} (Respuesta vacía). Intentando fallback...", severidad="WARNING")
                # Levantamos un error controlado para que lo capture el except de abajo sin tumbar el loop
                raise ValueError("La API de Gemini devolvió None. El documento puede ser demasiado complejo para el modo strict JSON.")

            t_gemini = round(time.time() - t_gemini, 2)
            print(f"      ↳ Gemini Analytics: {t_gemini}s | Output JSON: {len(json_output):,} caracteres")

            # --- Almacenamiento en Data Lake (Carpeta JSON) ---
            t_upload = time.time()
            output_blob = bucket.blob(target_path)
            # ... el resto del código de subida se queda exactamente igual ...
            
            # Sincronizamos metadatos para auditoría del JSON
            output_blob.upload_from_string(
                json_output,
                content_type='application/json'
            )
            t_upload = round(time.time() - t_upload, 2)
            
            archivos_procesados.append(target_path)
            procesados_count += 1
            t_total_archivo = round(time.time() - t_archivo, 2)
            
            print(f"      ↳ GCS Upload: {t_upload}s")
            print(f"      ✓ PROCESADO EXITOSAMENTE en {t_total_archivo}s -> {target_path}")

        except Exception as e:
            errores_count += 1
            t_error = round(time.time() - t_archivo, 2)
            error_msg = f"Error en procesamiento del documento {blob.name}: {str(e)}"
            log(f"      ✗ ERROR CRÍTICO en {t_error}s -> {error_msg}", severidad="ERROR")
            errores.append(error_msg)

        # --- Métrica de Control de Progreso ---
        if procesados_count > 0 and procesados_count % 5 == 0:
            t_transcurrido = round(time.time() - t_inicio_total, 1)
            print(f"[CONTROL] {procesados_count} extraídos | {omitidos_count} en caché | {errores_count} fallidos | Tiempo transcurrido: {t_transcurrido}s")

    # --- Resumen de Ejecución de Pipeline ---
    t_total = round(time.time() - t_inicio_total, 2)
    print(f"[END] Pipeline finalizado en {t_total}s")
    print(f"      Resumen definitivo -> Procesados: {procesados_count} | Omitidos: {omitidos_count} | Errores: {errores_count}")

    return {
        "status": "completado",
        "pipeline_type": "20F_Fleet_Intelligence",
        "tiempo_total_segundos": t_total,
        "total_encontrados": total_md,
        "total_procesados": procesados_count,
        "total_omitidos": omitidos_count,
        "total_errores": errores_count,
        "archivos_creados": archivos_procesados,
        "archivos_omitidos": archivos_omitidos,
        "log_errores": errores
    }, 200