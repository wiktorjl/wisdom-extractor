# Image for the Wisdom Extractor web UI. Build with:
#   podman build --build-arg WISDOM_APP_VERSION="$(python3 app_version.py)" -t localhost/wisdom-extractor:latest .
FROM docker.io/library/python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    WISDOM_EXTRACTOR_HISTORY=/data/history.json

# The app uses only the standard library, so there is nothing to pip install.
RUN useradd --create-home --uid 1000 app \
    && mkdir /data && chown app:app /data

WORKDIR /app
COPY *.py ./
COPY static ./static
COPY templates ./templates
COPY chrome-extension ./chrome-extension

USER app
VOLUME /data
# Python as PID 1 ignores SIGTERM; SIGINT triggers the server's clean shutdown.
STOPSIGNAL SIGINT
EXPOSE 4000

ARG WISDOM_APP_VERSION=development
ENV WISDOM_APP_VERSION=${WISDOM_APP_VERSION}
LABEL org.opencontainers.image.version=${WISDOM_APP_VERSION}

CMD ["python", "web_ui.py", "--host", "0.0.0.0", "--port", "4000"]
