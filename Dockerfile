FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=ca,target=/tmp/ca.pem if [ -f /tmp/ca.pem ]; then export PIP_CERT=/tmp/ca.pem; fi && pip install --no-cache-dir -r requirements.txt && mkdir /data && chown 10001 /data
COPY --chmod=644 relay.py routing.py personal.py planning.py lorry.py providers.py .
USER 10001
CMD ["uvicorn","relay:app","--host","0.0.0.0","--port","8080","--no-access-log"]
