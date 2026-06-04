FROM python:3.11-slim

WORKDIR /app

COPY api_gateway/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY shared/       /app/shared/
COPY api_gateway/  /app/api_gateway/

ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

EXPOSE 8000

CMD ["uvicorn", "api_gateway.main:app", "--host", "0.0.0.0", "--port", "8000", \
     "--log-level", "warning", "--access-log"]
