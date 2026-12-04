FROM python:3.12-slim

# Run as a normal user instead of root
RUN useradd --create-home app && mkdir /data && chown app /data

WORKDIR /app
COPY mini_kv/ ./mini_kv/

USER app
VOLUME /data
EXPOSE 6380

# -u: don't buffer output, so `docker logs` shows messages immediately
CMD ["python", "-u", "-m", "mini_kv.server", "--host", "0.0.0.0", "--port", "6380", "--log-file", "/data/mini-kv.wal"]