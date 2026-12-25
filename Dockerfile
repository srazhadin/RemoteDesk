FROM python:3.12-alpine
WORKDIR /app
COPY relay_server.py /app/
EXPOSE 7071
CMD ["python", "relay_server.py", "--host", "0.0.0.0", "--port", "7071"]
