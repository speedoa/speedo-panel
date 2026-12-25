FROM alpine:3.21
RUN apk add --no-cache python3 docker-cli tzdata
WORKDIR /app
COPY server.py /app/server.py
ENV PANEL_PORT=18088 PANEL_SETTINGS=/data/settings.json TZ=Asia/Shanghai
VOLUME ["/data"]
EXPOSE 18088
HEALTHCHECK --interval=30s --timeout=5s CMD wget -qO- http://127.0.0.1:18088/health || exit 1
CMD ["python3", "/app/server.py"]
