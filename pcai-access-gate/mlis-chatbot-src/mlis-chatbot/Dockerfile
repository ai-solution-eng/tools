FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HOME=/app \
    STREAMLIT_BROWSER_GATHER_USAGE_STATS=false

WORKDIR /app

COPY app/requirements.txt .
RUN pip install -r requirements.txt

COPY app/ .

# Non-root user (numeric UID so runAsNonRoot can verify it)
RUN useradd -u 1000 -m -d /app appuser && chown -R 1000:1000 /app
USER 1000

EXPOSE 8501

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://localhost:8501/_stcore/health').status==200 else 1)"

# CORS/XSRF off: the app sits behind the Istio gateway + oauth2-proxy on a different origin,
# and Streamlit's XSRF check breaks websocket/session traffic through that proxy chain.
ENTRYPOINT ["streamlit", "run", "app.py", \
  "--server.port=8501", \
  "--server.address=0.0.0.0", \
  "--server.headless=true", \
  "--server.enableCORS=false", \
  "--server.enableXsrfProtection=false"]
