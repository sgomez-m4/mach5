# Eventos corporativos: disparadores de prospección

Los 8-K (emisores de EE. UU.), 6-K (emisores extranjeros) y anuncios de Cninfo (aerolíneas chinas) de los grupos del score v2 se guardan en `dataset_prospeccion.eventos_aerolinea`. Gemini clasifica cada uno por categoría y por relevancia para la oferta de mas4:

- **Alta (disparador):** abre una conversación concreta. Entran pedidos, entregas o retiros de aeronaves, contratos o devoluciones de leasing, sale-leaseback, contratos de MRO, aviones en tierra por motores y un director técnico nuevo.
- **Media:** cambia el contexto del cliente, como cambios en la alta dirección, financiamiento, reestructuración o fusiones.
- **Baja:** rutina, como fechas de resultados, dividendos o juntas.

`sql/v_eventos_aerolinea.sql` es la vista que lee el informe. La portada de aerolíneas muestra el último disparador y cuántos hubo en 90 días; la ficha lista los eventos de relevancia alta y media del último año.

| Archivo | Qué hace |
|---|---|
| [registro_eventos.py](registro_eventos.py) | Fuente única del prompt, el esquema y el formato de fila. Los monitores llevan una copia idéntica. |
| [cargar_eventos.py](cargar_eventos.py) | Carga local de los últimos 12 meses desde EDGAR y Cninfo. Usa solo la librería estándar y la sesión de gcloud. |
| [prueba_registro.py](prueba_registro.py) | Pruebas sin red: copias idénticas, ids de EDGAR, armado del prompt. |
| [../config/eventos_fuentes.json](../config/eventos_fuentes.json) | CIK o código de Cninfo de cada grupo. |

```bash
python -I -X utf8 eventos/cargar_eventos.py <carpeta de trabajo> --cargar
```

La carpeta de trabajo guarda los textos y las clasificaciones: volver a correrlo no repite descargas ni llamadas a Gemini, y `--cargar` reemplaza la tabla completa.

## Monitores

`functions/rss-8k`, `rss-6k` y `revision-diaria-china` siguen enviando sus correos. Ahora además registran cada aviso nuevo de un grupo del score en la misma tabla, con la misma clasificación. Si el registro falla, el correo sale igual.

Están desplegados desde el 30-nov-2026 y corren a diario a las 08:00 (Cloud Scheduler). Antes de insertar, cada monitor revisa si el id ya está en la tabla. Dependen de que `config/eventos_fuentes.json` esté en `gs://bucket-edgar/config/`, que lo sube `sync-config-gcs` al fusionar con `main`.

## Rellenar un hueco

Si los monitores dejan de registrar unos días, no conviene usar `--cargar`, porque reemplaza la tabla completa. Lo que se hace es correr la carga sin `--cargar` desde la fecha del hueco:

```bash
python -I -X utf8 eventos/cargar_eventos.py <carpeta de trabajo> --desde AAAA-MM-DD
```

Después se insertan del `eventos_aerolinea.ndjson` solo los ids que no estén en la tabla. Así se rellenó el hueco del 18 al 30-nov-2026: 15 eventos.
