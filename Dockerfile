FROM python:3.12-slim

WORKDIR /srv
COPY app/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app/ .

ENV DB_PATH=/data/cache.db \
    PORT=8000 \
    MAINTAINER_TOKEN=dev-token
EXPOSE 8000
VOLUME ["/data"]

CMD ["python", "app.py"]
