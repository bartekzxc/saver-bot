FROM python:3.12-slim-trixie

# ffmpeg: łączenie obrazu z dźwiękiem i kompresja; nodejs: zabezpieczenia YouTube
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg nodejs ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt
COPY bot.py .

ENV PYTHONUNBUFFERED=1 PYTHONIOENCODING=utf-8
CMD ["python", "bot.py"]
