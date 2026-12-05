FROM python:3.12-slim

RUN pip install --no-cache-dir mcp \
 && useradd --uid 1000 --create-home inbox \
 && mkdir -p /data && chown inbox:inbox /data

COPY agent_inbox.py /app/agent_inbox.py

USER inbox
ENV INBOX_DB=/data/inbox.db PYTHONUNBUFFERED=1
VOLUME /data
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s CMD ["python", "/app/agent_inbox.py", "--check"]

CMD ["python", "/app/agent_inbox.py", "--http", "--host", "0.0.0.0", "--port", "8765"]
