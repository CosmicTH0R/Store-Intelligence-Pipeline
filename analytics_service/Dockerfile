FROM python:3.11-slim

WORKDIR /app

COPY analytics_service/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/            /app/shared/
COPY analytics_service/ /app/analytics_service/

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

CMD ["python", "-m", "analytics_service.main"]
