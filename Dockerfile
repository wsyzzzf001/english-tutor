FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# ffmpeg converts recorded audio for speech recognition
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY app /app/app
COPY VERSION /app/VERSION

ENV XM_BASE=/base XM_MODEL_DIR=/models ASR_MODEL=base TZ=Asia/Shanghai

EXPOSE 8181
CMD ["python", "/app/app/server.py"]
