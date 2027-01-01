# 与 CI 共用锁文件和 uv 版本。只把选中依赖和校验值带入运行镜像。
FROM python:3.12-slim AS dependencies
WORKDIR /build
RUN python -m pip install --no-cache-dir --retries 6 --timeout 60 uv==0.13.7
COPY pyproject.toml uv.lock ./

# 默认使用 SQLite/LanceDB。兼容逗号或空格分隔的多个依赖组，如 postgres,es。
ARG SAG_API_EXTRAS=""
RUN set -ef; \
    set --; \
    for extra in $(printf '%s' "$SAG_API_EXTRAS" | tr ',' ' '); do \
        set -- "$@" "--extra=$extra"; \
    done; \
    uv export --offline --locked --no-dev --no-emit-project "$@" \
        --no-header --no-annotate --quiet --output-file requirements.txt || { \
        echo "Check SAG_API_EXTRAS and run 'uv lock' in apps/api if dependencies changed." >&2; \
        exit 1; \
    }

FROM python:3.12-slim
LABEL org.opencontainers.image.vendor="aimlab"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_RETRIES=6 \
    PIP_TIMEOUT=60

# Linux 下的达梦 DPI 动态加载未带版本号的 libcrypto.so 和 libssl.so。
ARG SAG_API_EXTRAS=""
RUN set -ef; \
    set -- build-essential curl; \
    for extra in $(printf '%s' "$SAG_API_EXTRAS" | tr ',' ' '); do \
        if [ "$extra" = dm ]; then set -- "$@" libssl-dev; fi; \
    done; \
    apt-get update; \
    apt-get install -y --no-install-recommends "$@"; \
    rm -rf /var/lib/apt/lists/*

COPY --from=dependencies /build/requirements.txt /tmp/requirements.txt
RUN pip install --upgrade pip hatchling \
 && pip install --require-hashes --no-deps -r /tmp/requirements.txt

# 再安装本项目本身（无依赖解析，保持快速重建）。
COPY pyproject.toml ./
COPY sag_api ./sag_api
COPY sag_agent ./sag_agent
RUN pip install --no-deps --no-build-isolation . && pip check

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD curl --noproxy '*' -fsS http://localhost:8000/api/v1/system/health || exit 1

CMD ["uvicorn", "sag_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
