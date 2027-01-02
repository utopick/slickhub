FROM python:3.12-slim

WORKDIR /app

RUN pip install --no-cache-dir fastapi "uvicorn[standard]" websockets pydantic segno

COPY hub_central.py /app/hub_central.py
COPY core/ports/swarm_mcp_port.py /app/core/ports/swarm_mcp_port.py
COPY core/domain/swarm_mcp.py /app/core/domain/swarm_mcp.py
COPY core/domain/remote_tasks.py /app/core/domain/remote_tasks.py
COPY core/adapters/mcp_http.py /app/core/adapters/mcp_http.py

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=5s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/health', timeout=3)" || exit 1

CMD ["uvicorn", "hub_central:app", "--host", "0.0.0.0", "--port", "8765"]
