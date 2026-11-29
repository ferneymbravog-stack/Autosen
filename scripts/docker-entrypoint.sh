#!/bin/sh
# Arranque del contenedor: aplica migraciones y levanta Gunicorn en el puerto que asigne la nube ($PORT).
set -e

if [ "${MIGRAR_AL_INICIAR:-True}" = "True" ]; then
    echo "[AutoSen] Aplicando migraciones..."
    python manage.py migrate --noinput
fi

echo "[AutoSen] Iniciando Gunicorn en 0.0.0.0:${PORT:-8080}"
exec gunicorn autosen.wsgi:application \
    --bind "0.0.0.0:${PORT:-8080}" \
    --workers "${GUNICORN_WORKERS:-2}" \
    --threads "${GUNICORN_THREADS:-4}" \
    --timeout "${GUNICORN_TIMEOUT:-60}" \
    --access-logfile - \
    --error-logfile -
