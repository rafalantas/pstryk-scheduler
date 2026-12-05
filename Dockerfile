FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && useradd --system --uid 10001 --create-home scheduler
COPY app.py .
RUN mkdir -p /data && chown -R scheduler:scheduler /app /data
USER scheduler

CMD ["python", "-u", "app.py"]
