#!/bin/sh
set -e

python manage.py migrate --noinput
python manage.py collectstatic --noinput || true

(
  while true; do
    python manage.py runbot
    sleep 5
  done
) &

WSGI_MODULE=$(find . -maxdepth 3 -name "wsgi.py" | head -n 1 | sed 's|^\./||; s|/|.|g; s|\.py$||')
exec gunicorn "$WSGI_MODULE:application" --bind "0.0.0.0:${PORT:-8000}" --workers 2
