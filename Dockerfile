FROM python:3.12-slim

WORKDIR /app

# Install Python dependencies first for better layer caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code & non-sensitive rule configs (NEVER copy secrets/ or data/)
COPY config/ config/
COPY src/ src/
COPY web/ web/
COPY scripts/ scripts/
COPY secrets/config.example.yaml secrets/config.example.yaml

RUN mkdir -p data card_statement bank_statement

EXPOSE 8000

# Default: launch the standalone CardLens web app (override with `python -m src.main sync` for CLI/batch jobs)
CMD ["uvicorn", "web.app:app", "--host", "0.0.0.0", "--port", "8000"]
