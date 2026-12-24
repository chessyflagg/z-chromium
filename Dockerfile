ARG CLI_IMAGE=docker:29-cli
ARG PYTHON_IMAGE=python:3.12-alpine
FROM ${CLI_IMAGE} AS cli
FROM ${PYTHON_IMAGE}
COPY --from=cli /usr/local/bin/docker /usr/local/bin/docker
WORKDIR /app
COPY endlesschrome.py cdp_gateway.py service_ops.py assistance.py screen.py retention.py cdp-forward ./
COPY static/ static/
COPY policies/ policies/
COPY tor/ tor/
RUN chmod -R a+rX /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/endlesschrome.py"]
