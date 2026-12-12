# One image definition, three services. Build each with --target api | worker | dashboard (linux/arm64).
# Build context is the repository root: docker build -f deployment/Dockerfile --target api .

# The base image comes from Amazon ECR Public's Docker Official Images mirror, which avoids Docker Hub pull limits in CodeBuild.
ARG PYTHON_IMAGE=public.ecr.aws/docker/library/python:3.12-slim
FROM ${PYTHON_IMAGE} AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN pip install uv==0.12.19
WORKDIR /app
COPY pyproject.toml uv.lock ./
# sentence-transformers (and torch) is only used by the offline knowledge refresh, never by these services.
# Long timeout, few parallel downloads and a cache mount: slow connections finish, and a retry keeps what already downloaded.
ENV UV_HTTP_TIMEOUT=300 UV_CONCURRENT_DOWNLOADS=3 UV_LINK_MODE=copy
RUN --mount=type=cache,target=/root/.cache/uv \
    uv export --frozen --no-dev --extra aws --no-hashes --no-emit-project --prune sentence-transformers -o requirements.txt \
 && uv pip install --system -r requirements.txt
COPY README.md ./
COPY src ./src
COPY backend/src ./backend/src
RUN uv pip install --system --no-deps . && rm -rf build *.egg-info
COPY config ./config
COPY streamlit_app.py ./
COPY .streamlit ./.streamlit
RUN useradd --system --uid 10001 --home-dir /app cloudrca && mkdir -p /app/data /app/knowledge && chown cloudrca /app/data
ENV CLOUDRCA_PROFILE=demo \
    CLOUDRCA_DATA_DIR=/app/data \
    CLOUDRCA_KNOWLEDGE_DIR=/app/knowledge \
    CLOUDRCA_ROUTING_CONFIG=/app/config/routing/aiops2025.yaml

FROM base AS api
USER cloudrca
ENV CLOUDRCA_API_HOST=0.0.0.0 CLOUDRCA_API_PORT=8000
EXPOSE 8000
CMD ["cloudrca-api"]

FROM base AS dashboard
USER cloudrca
EXPOSE 8501
CMD ["streamlit", "run", "streamlit_app.py", "--server.port=8501", "--server.address=0.0.0.0", "--server.headless=true", "--browser.gatherUsageStats=false"]

FROM base AS worker
# JCode CLI (https://github.com/1jehuang/jcode), pinned by version and SHA-256 from the release's SHA256SUMS.
ARG JCODE_VERSION=v0.88.0
ARG JCODE_SHA256=b69e3b995f244745925f3e3c371bf41e8f90c1ab9adfe36c3d6ef2e40b763994
RUN python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], '/tmp/jcode.tar.gz')" \
      "https://github.com/1jehuang/jcode/releases/download/${JCODE_VERSION}/jcode-linux-aarch64.tar.gz" \
 && echo "${JCODE_SHA256}  /tmp/jcode.tar.gz" | sha256sum -c - \
 && mkdir /tmp/jcode \
 && tar -xzf /tmp/jcode.tar.gz -C /tmp/jcode \
 && install -m 0755 "$(find /tmp/jcode -type f -name 'jcode*' | head -n 1)" /usr/local/bin/jcode \
 && rm -rf /tmp/jcode /tmp/jcode.tar.gz
USER cloudrca
ENV CLOUDRCA_JCODE_BINARY=jcode
CMD ["cloudrca-worker"]
