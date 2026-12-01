FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY sipconsole ./sipconsole
COPY mockphone ./mockphone

EXPOSE 8080 5060/udp
CMD ["uvicorn", "mockphone.app:app", "--host", "0.0.0.0", "--port", "8080"]
