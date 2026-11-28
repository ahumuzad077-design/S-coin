FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080
WORKDIR /app
COPY server.py index.html ./
RUN useradd --system --uid 10001 --create-home portal
USER portal
EXPOSE 8080
CMD ["python", "server.py"]
