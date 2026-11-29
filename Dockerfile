# Imagen de producción de AutoSen (Django 6.1 + Gunicorn + WhiteNoise).
# Funciona en Render, Railway, Fly.io, Google Cloud Run, Azure App Service o cualquier VPS con Docker.
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

# Dependencias primero para aprovechar la caché de capas de Docker.
COPY requirements.txt .
RUN pip install --upgrade pip && pip install -r requirements.txt

COPY . .

# collectstatic solo necesita una SECRET_KEY de relleno durante la construcción (no se guarda en la imagen final
# como variable de entorno). La clave real se inyecta al arrancar el contenedor.
RUN SECRET_KEY=solo-para-collectstatic DEBUG=False python manage.py collectstatic --noinput \
    && chmod +x scripts/docker-entrypoint.sh \
    && useradd --create-home --uid 1000 autosen \
    && chown -R autosen:autosen /app

USER autosen

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8080\")}/salud', timeout=4)" || exit 1

ENTRYPOINT ["scripts/docker-entrypoint.sh"]
