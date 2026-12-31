# 第一阶段：构建阶段
FROM python:3.10.11-alpine AS builder

# 安装必要的构建依赖
RUN apk add --no-cache --virtual .build-deps gcc musl-dev openssl-dev coreutils
COPY requirements.txt .
# 安装 Python 包
RUN pip install --no-cache-dir -r requirements.txt
# 构建阶段的默认目录是 /，只清理后续会复制的依赖，避免遍历 /proc 和 /sys。
RUN find /usr/local/lib/python3.10/site-packages -type f -name "*.pyc" -delete
# 清理构建依赖
RUN apk del --purge .build-deps
# 清理临时文件
RUN rm -rf /tmp/* /root/.cache /var/cache/apk/*

# 第二阶段：运行阶段
FROM python:3.10.11-alpine

# 设置环境变量
ENV TZ=Asia/Shanghai \
    DOCKER_MODE=1 \
    PYTHONUNBUFFERED=1 \
    WORKDIR=/app
# 安装必要的包
RUN apk add --no-cache \
    mariadb-connector-c \
    tzdata \
    mysql-client \
    git && \
    ln -snf Asia/Shanghai /etc/localtime && echo Asia/Shanghai > /etc/timezone

# 设置默认工作目录
WORKDIR ${WORKDIR}

# 复制构建阶段的输出
COPY --from=builder /usr/local/lib/python3.10/site-packages /usr/local/lib/python3.10/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# 复制本地项目代码
COPY . .

RUN mkdir -p /app/session

# 保持镜像体积精简，仅保留 bot 默认图片
RUN find ./image -type f ! -name "bot2.png" -delete
# 设置启动命令
ENTRYPOINT [ "python3" ]
CMD [ "main.py" ]
