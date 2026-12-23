FROM python:3.14-slim@sha256:fdf871d39d588d384e803adde1436664fd3edef1edee65e75385d6336ab6f55b
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
WORKDIR /app
COPY requirements.lock /app/
RUN pip install --no-cache-dir -r requirements.lock \
    && mkdir -p /state/control && chown -R 10001:10001 /state
COPY linux_mcp /app/linux_mcp
USER 10001:10001
CMD ["uvicorn", "linux_mcp.control:create_app", "--factory", "--host", "0.0.0.0", "--port", "8765"]
