FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
RUN pip install .

COPY services.toml ./services.toml

# Never run the application as root inside the container.
RUN useradd --create-home --uid 10001 monitor
USER monitor

ENV MONITOR_HOST=0.0.0.0 \
    MONITOR_SERVICES_FILE=/app/services.toml
EXPOSE 8000

CMD ["service-monitor", "serve"]
