# omnigent-descope gateway
FROM python:3.12-slim AS build
WORKDIR /src
RUN pip install --no-cache-dir --root-user-action=ignore uv
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv venv /opt/venv && uv pip install --python /opt/venv/bin/python --no-cache .

FROM python:3.12-slim
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin gateway
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    CONNECTIONS_FILE=/config/connections.yaml
WORKDIR /app
USER gateway
EXPOSE 8787
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/healthz').status==200 else 1)"
CMD ["omnigent-descope", "serve", "--host", "0.0.0.0", "--port", "8787"]
