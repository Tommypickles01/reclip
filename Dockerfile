FROM python:3.12-slim

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.web.txt .
RUN pip install --no-cache-dir -r requirements.web.txt

COPY . .

ENV HOST=0.0.0.0
ENV PORT=8899
CMD ["python", "app.py"]
