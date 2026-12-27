FROM debian:trixie-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        python3-pyqt6 python3-pyqt6.qtmultimedia qt6-wayland kimageformat6-plugins libgphoto2-6t64 ffmpeg fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONUNBUFFERED=1 HOME=/tmp XDG_RUNTIME_DIR=/tmp
COPY docker-compose/entrypoint.sh /app/
COPY src /app/src
COPY tests /app/tests
ENTRYPOINT ["/app/entrypoint.sh"]
