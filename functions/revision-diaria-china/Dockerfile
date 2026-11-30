FROM python:3.11-slim

WORKDIR /app

ENV PYTHONUNBUFFERED=1 \
    FUNCTIONS_FRAMEWORK=1

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY main.py registro_eventos.py ./

ENV FUNCTION_TARGET=monitorear_aerolineas_chinas

EXPOSE 8080

CMD ["functions-framework", "--target", "monitorear_aerolineas_chinas"]