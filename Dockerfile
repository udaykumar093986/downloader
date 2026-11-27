FROM python:3.11-slim

# Install system dependencies including FFmpeg
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Deno: JavaScript runtime yt-dlp needs to solve YouTube's player challenges
COPY --from=denoland/deno:bin-2.9.7 /deno /usr/local/bin/deno

WORKDIR /app

# Install Python requirements
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy application source
COPY app/ ./app
COPY run.py .
RUN mkdir -p downloads

ENV PORT=8000
EXPOSE 8000

CMD ["python", "run.py", "--no-browser"]
