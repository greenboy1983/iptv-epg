FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client ca-certificates tzdata \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    HOME=/tmp

WORKDIR /app
COPY app/refresh.py /app/refresh.py

EXPOSE 8088

# 与宿主机 billw(1005:1001) 对应的容器内账号（ssh 客户端需要 uid 有 passwd 记录）
RUN printf 'billw:x:1005:1001::/tmp:/usr/sbin/nologin\n' >> /etc/passwd \
    && printf 'billw:x:1001:\n' >> /etc/group

USER 1005:1001
ENTRYPOINT ["python3", "/app/refresh.py"]
