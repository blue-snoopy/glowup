FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends openssh-client curl tzdata && rm -rf /var/lib/apt/lists/* \
 && useradd -u 1000 -m -d /home/glowup glowup && mkdir /config && chown glowup:glowup /config
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY glowup.py config.example.toml ./
COPY web ./web
RUN ln -s /app/glowup.py /usr/local/bin/glowup && chmod +x /app/glowup.py
ENV GLOWUP_CONFIG=/config/config.toml GLOWUP_DATA=/config GLOWUP_SSH_DIR=/config/ssh GLOWUP_PORT=8114 PYTHONUNBUFFERED=1
USER glowup
VOLUME /config
EXPOSE 8114
HEALTHCHECK --interval=60s --timeout=5s CMD curl -fs http://127.0.0.1:${GLOWUP_PORT}/healthz || exit 1
CMD ["sh", "-c", "glowup keygen >/dev/null 2>&1 || echo \"glowup: could not create the SSH key in /config/ssh\" >&2; exec uvicorn web.app:app --host 0.0.0.0 --port ${GLOWUP_PORT} --no-access-log"]
