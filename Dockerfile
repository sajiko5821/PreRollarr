FROM python:3.13-slim

# Set working directory
WORKDIR /app

# Apply OS security updates
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

# Install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application files
COPY main.py .
COPY fallback_config.yaml .
COPY prerollarr_logo.png .
COPY entrypoint.sh .
COPY templates/ templates/

# Create non-root user, volume directories, and executable entrypoint
RUN addgroup --system prerollarr \
    && adduser --system --ingroup prerollarr prerollarr \
    && mkdir -p /config /local-preroll \
    && chmod +x /app/entrypoint.sh \
    && chown -R prerollarr:prerollarr /app /config /local-preroll

# Ensure unbuffered output
ENV PYTHONUNBUFFERED=1

# Expose web UI port
EXPOSE 7919

# Container healthcheck
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.getenv(\"WEB_PORT\", \"7919\")}/api/health', timeout=3)" || exit 1

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["python", "-u", "main.py"]
