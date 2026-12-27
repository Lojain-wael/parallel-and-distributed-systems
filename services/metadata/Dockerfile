# Build from the repository root:  docker build -f services/metadata/Dockerfile .
FROM python:3.12-slim
WORKDIR /app
COPY services/metadata/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY common/dfs_common ./dfs_common
COPY services/metadata/metadata_service ./metadata_service
RUN useradd --uid 10001 --create-home app && mkdir /data && chown app /data
USER 10001
EXPOSE 8000
CMD ["uvicorn", "metadata_service.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
