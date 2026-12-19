FROM python:3.15-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SESSION_DIR=/tmp/aiku_f2l/sessions

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY aiku_f2l ./aiku_f2l
RUN mkdir -p /tmp/aiku_f2l/sessions && chown -R 10001:10001 /tmp/aiku_f2l /app

USER 10001:10001

EXPOSE 8080

CMD ["python", "-m", "aiku_f2l"]
