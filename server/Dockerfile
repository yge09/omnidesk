FROM python:3.12-slim

WORKDIR /app
COPY requirements-relay.txt .
RUN pip install --no-cache-dir -r requirements-relay.txt

COPY protocol.py relay_server.py ./
COPY web ./web

EXPOSE 8765
CMD ["python", "relay_server.py", "--host", "0.0.0.0", "--port", "8765"]
