FROM python:3.13-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sonora.py .
COPY assets assets
COPY fonts fonts
RUN printf '#!/bin/sh\nexec python -u /app/sonora.py "$@"\n' > /usr/local/bin/sonora && \
    chmod +x /usr/local/bin/sonora

# config.ini, the Telegram and Spotify logins, and state files all live here.
WORKDIR /data
VOLUME /data
EXPOSE 8080

ENTRYPOINT ["sonora"]
