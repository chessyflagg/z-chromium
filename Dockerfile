FROM docker:29-cli
RUN apk add --no-cache python3
WORKDIR /app
COPY endlesschrome.py cdp_gateway.py cdp-forward ./
COPY static/ static/
COPY policies/ policies/
COPY tor/ tor/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python3", "/app/endlesschrome.py"]
