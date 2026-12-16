# Bearer-token proxy for MCP servers. Images that run a Python MCP server copy
# mcp_auth_proxy.py out of this image (COPY --from) and run their server behind
# it on loopback; manifests for third-party images run it as a sidecar.
FROM python:3.13-alpine

RUN apk upgrade --no-cache && \
    pip install --no-cache-dir starlette==1.6.0 uvicorn==0.52.1 httpx==0.28.1 && \
    pip install --no-cache-dir --upgrade pip setuptools wheel

COPY mcp_auth_proxy.py /app/

RUN adduser -D -u 1000 mcp
USER mcp

EXPOSE 8000
ENTRYPOINT ["python3", "/app/mcp_auth_proxy.py"]
