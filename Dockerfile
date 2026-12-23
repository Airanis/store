FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY airanis_store ./airanis_store
COPY LICENSE NOTICE ./

# Mount store.toml at /app/store.toml and a volume at /app/data.
ENV AIRANIS_STORE_HOST=0.0.0.0
EXPOSE 8770
CMD ["python", "-m", "airanis_store"]
