# The hosted replay demo: the mock bank and the replay runner in one container, on port 8000.
# Port 8000 matters: the saved capabilities were recorded against http://127.0.0.1:8000.
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && playwright install --with-deps chromium \
    && rm -rf /var/lib/apt/lists/*

COPY . .

# Replay signs back in with these when the demo's session expires. The mock bank's public demo login, not a secret.
ENV CONSOLE_USERNAME=teller \
    CONSOLE_PASSWORD=teller-demo-pass \
    REMOTE_DEBUGGING=off \
    CHROMIUM_EXTRA_ARGS="--disable-dev-shm-usage"

RUN useradd --create-home app && chown -R app:app /app /ms-playwright
USER app

EXPOSE 8000
CMD ["uvicorn", "demo_app.server:app", "--host", "0.0.0.0", "--port", "8000"]
