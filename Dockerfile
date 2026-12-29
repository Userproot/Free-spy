# В полном образе есть gcc, он нужен для сборки расшифровки речи.
FROM python:3.12 AS speech
COPY speech /speech
RUN python /speech/install.py

FROM python:3.12-slim
# ffmpeg склеивает видео со звуком, nodejs нужен yt-dlp для YouTube.
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg nodejs && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
COPY --from=speech /speech speech
CMD ["python", "main.py"]
