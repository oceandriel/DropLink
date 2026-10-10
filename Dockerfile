# LanShare 局域网传输镜像
# 构建:  docker build -t lanshare .
# 运行:  docker run -d --name lanshare -p 8080:443 lanshare
#        （左边 8080 换成你自己想用的端口）
FROM python:3.12-slim

WORKDIR /app

# 零依赖，只需拷贝两个文件
COPY server.py index.html ./

# 运行时数据目录（上传的文件 + 文本数据库）
RUN mkdir -p uploads data
VOLUME ["/app/uploads", "/app/data"]

# 容器内监听端口（默认 443，一般不用改；对外端口用 -p 映射来定）
ENV PORT=443
EXPOSE 443

CMD ["python", "server.py"]
