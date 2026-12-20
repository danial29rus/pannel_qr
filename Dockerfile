FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml requirements.lock ./
RUN pip install --no-cache-dir -c requirements.lock .
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
RUN python -m playwright install --with-deps chromium
RUN apt-get update && apt-get install -y --no-install-recommends xvfb xauth && rm -rf /var/lib/apt/lists/*
COPY . .
RUN useradd --create-home --uid 10001 panel && chown -R panel:panel /app /opt/playwright
USER panel
CMD ["xvfb-run", "--auto-servernum", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080", "--proxy-headers", "--log-config", "/app/logging.ini"]
