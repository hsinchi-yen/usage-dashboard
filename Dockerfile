# Collector: reads the LLM server's Docker logs over SSH (read-only) and writes the dashboard page.
FROM python:3.12-slim
ARG UID=1001
# ssh needs a passwd entry for the user it runs as; the uid matches the owner of the mounted key file.
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssh-client \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid "${UID}" --no-create-home --home-dir /tmp --shell /usr/sbin/nologin usage \
 && mkdir -p /data /www /run/usage \
 && chown usage:usage /data /www
COPY app/ /app/
USER usage
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
HEALTHCHECK --interval=60s --timeout=10s --start-period=180s --retries=2 CMD ["python3", "/app/usage.py", "--healthy"]
ENTRYPOINT ["python3", "/app/usage.py"]
