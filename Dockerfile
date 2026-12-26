FROM python:3.13-slim

# Fonts for song titles Montserrat can't draw (Japanese, Korean, Chinese, Arabic, ...)
RUN apt-get update && apt-get install -y --no-install-recommends fonts-noto-cjk fonts-noto-core libfribidi0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY sonora_bot sonora_bot
COPY assets assets
COPY fonts fonts

VOLUME /data
EXPOSE 8080
CMD ["python", "-u", "-m", "sonora_bot"]
