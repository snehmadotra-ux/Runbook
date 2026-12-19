FROM python:3.12-slim
WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OPENHANDS_SUPPRESS_BANNER=1

COPY coding_service/requirements.txt /app/coding_service/requirements.txt
RUN pip install --no-cache-dir -r /app/coding_service/requirements.txt

COPY coding_service /app/coding_service

EXPOSE 8000
CMD ["uvicorn", "coding_service.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
