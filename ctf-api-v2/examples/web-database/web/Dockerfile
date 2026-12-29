FROM python:3.13-alpine
RUN pip install --no-cache-dir flask==3.1.1 gunicorn==23.0.0 "psycopg[binary]==3.2.9"
WORKDIR /app
COPY app.py .
COPY templates templates
RUN adduser -D reto
USER reto
EXPOSE 8000
CMD ["gunicorn", "--bind", "0.0.0.0:8000", "--workers", "1", "--threads", "4", "app:app"]
