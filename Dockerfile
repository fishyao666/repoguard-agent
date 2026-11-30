FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY server.py index.html styles.css app.js README.md ./
RUN useradd --create-home --uid 10001 repoguard && mkdir -p /app/.repoguard && chown -R repoguard:repoguard /app
USER repoguard
EXPOSE 8000
CMD ["python", "server.py"]
