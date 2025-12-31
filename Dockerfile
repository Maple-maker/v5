FROM python:3.11-slim
WORKDIR /app

# OCR + PDF raster
RUN apt-get update && apt-get install -y --no-install-recommends \
    tesseract-ocr \
    poppler-utils \
  && rm -rf /var/lib/apt/lists/*

COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY app.py /app/app.py
EXPOSE 8080
CMD ["bash","-lc","gunicorn -w 2 -k gthread -t 180 -b 0.0.0.0:${PORT:-8080} app:app"]
