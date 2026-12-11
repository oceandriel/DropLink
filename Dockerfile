# DropLink 局域网传输镜像
# 构建:  docker build -t droplink .
# 运行:  docker run -d --name droplink -p 2053:2053 droplink
#        （左边 2053 换成你自己想用的端口）
FROM python:3.12-slim

# 时区数据：slim 镜像默认只有 UTC，页面显示的时间会比北京时间慢 8 小时
# 装上 tzdata 后用 TZ 环境变量控制（docker run -e TZ=xxx 可覆盖）
RUN apt-get update && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*
ENV TZ=Asia/Shanghai

WORKDIR /app

# 零依赖，只需拷贝两个文件
COPY server.py index.html ./

# 运行时数据目录（上传的文件 + 文本数据库）
RUN mkdir -p uploads data
VOLUME ["/app/uploads", "/app/data"]

# 容器内监听端口（默认 2053，一般不用改；对外端口用 -p 映射来定）
ENV PORT=2053
EXPOSE 2053

CMD ["python", "server.py"]
