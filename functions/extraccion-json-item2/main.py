import functions_framework
import time
from google.cloud import storage
from google import genai
from google.genai import types


def log(*partes, severidad="INFO", **_):
    """Como print, pero en una linea JSON que Cloud Logging lee con su severidad.
    ERROR alimenta Error Reporting y las alertas; WARNING marca un plan B esperado."""
    import json as _json
    print(_json.dumps({"severity": severidad, "message": " ".join(str(p) for p in partes)},
                      ensure_ascii=False), flush=True)

# Configuraciones del proyecto
PROJECT_ID = "mach5-gemini-project"
LOCATION = "global"
MODEL_NAME = "gemini-3-flash-preview"

# Configuraciones de Storage
BUCKET_NAME = "bucket-edgar"
SOURCE_PREFIX = "10k-item2-md/"
TARGET_PREFIX = "10k-item2-json/"

# System Instruction con los esquemas JSON estrictos
SYSTEM_INSTRUCTION = """
Actúa como experto en ingeniería de datos aéreos y Business Intelligence.
Tu tarea es extraer datos de tablas de flota de reportes SEC y devolver estrictamente un JSON válido.

### ESQUEMA 1: current_fleet_fact
Campos obligatorios:
- fleet_id: concatenación única (airline_year_model_ownership)
- airline: nombre de la aerolínea
- report_year: ejercicio al que corresponde ESA cifra (entero). No es el año
  del documento: si la tabla presenta varias columnas de años, cada columna
  produce sus propias filas con su propio report_year.
- aircraft_type: modelo exacto del avión (ej. A321neo)
- ownership_type: "Owned", "Operating Lease", o "Finance Lease"
- quantity: cantidad de aeronaves (entero)
- seating_capacity_avg: capacidad promedio (entero o null)
- average_age_years: edad promedio (float o null)
- remaining_lease_years: años restantes del arrendamiento (float o null; usar null si es "Owned")

### ESQUEMA 2: order_book_fact
Campos obligatorios:
- order_id: concatenación única (airline_reportyear_model_deliveryyear)
- airline: nombre de la aerolínea
- report_year: año del reporte financiero (entero)
- aircraft_type: modelo exacto del avión
- delivery_period: año de entrega esperado (string, ej. "2026", "After 2028")
- quantity_committed: cantidad de aeronaves comprometidas (entero)

Reglas Críticas:
1. Desnormaliza las columnas dinámicas de propiedad y años en filas.
2. Devuelve ÚNICAMENTE un objeto JSON con dos claves raíz: "current_fleet" y "future_commitments". No uses bloques de código markdown en la salida.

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

    # Resolución del error: Pasar el string directamente 
    contents = f"Procesa el siguiente texto Markdown de la tabla de flota y extrae los datos al formato JSON requerido:\n\n{text_content}"
    
    generate_content_config = types.GenerateContentConfig(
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

    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=contents,
        config=generate_content_config,
    )
    
    response = reintentar_con_menos_razonamiento(
        response, client, contents, generate_content_config) or response
    return response.text

@functions_framework.http
def extract_fleet_http(request):
    t_inicio_total = time.time()
    print(f"[START] Inicio de ejecución: {time.strftime('%Y-%m-%d %H:%M:%S')}")

    storage_client = storage.Client()
    bucket = storage_client.bucket(BUCKET_NAME)
    
    archivos_procesados = []
    archivos_omitidos = []
    errores = []

    # Listar blobs primero para saber el total
    t_list = time.time()
    blobs = list(bucket.list_blobs(prefix=SOURCE_PREFIX))
    t_list = round(time.time() - t_list, 2)
    
    total_md = sum(1 for b in blobs if b.name.endswith(".md"))
    print(f"[LISTADO] {total_md} archivos .md encontrados en {t_list}s")

    procesados_count = 0
    omitidos_count = 0
    errores_count = 0

    for idx, blob in enumerate(blobs, 1):
        if not blob.name.endswith(".md"):
            continue

        t_archivo = time.time()
        file_name_only = blob.name.split("/")[-1]
        output_file_name = file_name_only.replace(".md", ".json")
        target_path = f"{TARGET_PREFIX}{output_file_name}"

        # --- Verificación de existencia ---
        t_check = time.time()
        ya_existe = bucket.blob(target_path).exists()
        t_check = round(time.time() - t_check, 3)
        
        if ya_existe:
            omitidos_count += 1
            archivos_omitidos.append(target_path)
            print(f"[{idx}] OMITIDO ({t_check}s check) -> {target_path}")
            continue

        print(f"[{idx}] PROCESANDO -> {blob.name}")
        
        # --- Descarga ---
        t_download = time.time()
        content = blob.download_as_text()
        t_download = round(time.time() - t_download, 2)
        print(f"      ↳ Descarga: {t_download}s | Tamaño: {len(content):,} chars")

        try:
            # --- Gemini ---
            t_gemini = time.time()
            json_output = process_with_gemini(content)
            t_gemini = round(time.time() - t_gemini, 2)
            print(f"      ↳ Gemini: {t_gemini}s | Respuesta: {len(json_output):,} chars")

            # --- Subida ---
            t_upload = time.time()
            output_blob = bucket.blob(target_path)
            output_blob.upload_from_string(
                json_output,
                content_type='application/json'
            )
            t_upload = round(time.time() - t_upload, 2)
            
            archivos_procesados.append(target_path)
            procesados_count += 1
            t_total_archivo = round(time.time() - t_archivo, 2)
            
            print(f"      ↳ Subida GCS: {t_upload}s")
            print(f"      ✓ COMPLETADO en {t_total_archivo}s -> {target_path}")

        except Exception as e:
            errores_count += 1
            t_error = round(time.time() - t_archivo, 2)
            error_msg = f"Fallo en {blob.name}: {str(e)}"
            log(f"      ✗ ERROR en {t_error}s -> {error_msg}", severidad="ERROR")
            errores.append(error_msg)

        # --- Progreso cada 5 archivos ---
        if procesados_count > 0 and procesados_count % 5 == 0:
            t_transcurrido = round(time.time() - t_inicio_total, 1)
            print(f"[PROGRESO] {procesados_count} procesados | {omitidos_count} omitidos | {errores_count} errores | Tiempo acumulado: {t_transcurrido}s")

    # --- Resumen final ---
    t_total = round(time.time() - t_inicio_total, 2)
    print(f"[END] Finalizado en {t_total}s")
    print(f"      Procesados: {procesados_count} | Omitidos: {omitidos_count} | Errores: {errores_count}")

    return {
        "status": "completado",
        "tiempo_total_segundos": t_total,
        "total_encontrados": total_md,
        "total_procesados": procesados_count,
        "total_omitidos": omitidos_count,
        "total_errores": errores_count,
        "archivos": archivos_procesados,
        "omitidos": archivos_omitidos,
        "errores": errores
    }, 200