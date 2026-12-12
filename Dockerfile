FROM python:3.12-slim
WORKDIR /app
COPY Start.html gruppen_server.py spielaufgaben.json ./
COPY Videos ./Videos
ENV PORT=8080 LERNAPP_DB=/data/gruppen.sqlite3
RUN mkdir -p /data
EXPOSE 8080
VOLUME ["/data"]
CMD ["python","gruppen_server.py"]
