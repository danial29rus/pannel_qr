FROM python:3.12-slim
WORKDIR /app
COPY pyproject.toml requirements.lock ./
RUN pip install --no-cache-dir -c requirements.lock .
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/playwright
# The Playwright Node driver needs these libraries before it can install its
# own browser dependencies on the slim Python image.
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 libstdc++6 xvfb xauth && rm -rf /var/lib/apt/lists/*
RUN python -m playwright install --with-deps chromium
COPY . .
RUN useradd --create-home --uid 10001 panel && chown -R panel:panel /app /opt/playwright
USER panel
CMD ["xvfb-run", "--auto-servernum", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080", "--proxy-headers", "--log-config", "/app/logging.ini"]
