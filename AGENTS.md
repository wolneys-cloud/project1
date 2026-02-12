# Regras de Agentes Neowrk

1. Apps em pastas exclusivas.
2. Subpasta data/ para persistência.
3. Caso seja necessário BD, utilize o SQLite em data/banco.db.
4. Caminhos: Use os.path.join.

## Gabarito Dockerfile
FROM python:3.11-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
RUN apt-get update && apt-get install -y build-essential curl git && rm -rf /var/lib/apt/lists/*
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
VOLUME /app/data
EXPOSE 8501
ENTRYPOINT ["streamlit", "run", "app.py", "--server.port=8501", "--server.address=0.0.0.0"]
