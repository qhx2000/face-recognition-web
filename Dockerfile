FROM python:3.12-slim
WORKDIR /app
COPY app.py .
# 不装任何第三方包也能跑；想用官方 SDK 就取消下一行注释
# RUN pip install --no-cache-dir baidu-aip
ENV PORT=8000
EXPOSE 8000
CMD ["python", "app.py"]
