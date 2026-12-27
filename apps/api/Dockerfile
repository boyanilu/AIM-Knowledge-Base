FROM python:3.12-slim
LABEL org.opencontainers.image.vendor="aimlab"

WORKDIR /app
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_RETRIES=6 \
    PIP_TIMEOUT=60

RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential curl \
 && rm -rf /var/lib/apt/lists/*

# 默认使用 SQLite/LanceDB。按需传入多个依赖组，例如 postgres,es 或 mysql,es。
ARG SAG_API_EXTRAS=""
COPY pyproject.toml ./
RUN python - <<'PY'
import os
import tomllib
from pathlib import Path

project = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]
dependencies = project["dependencies"]
for extra in dict.fromkeys(os.environ.get("SAG_API_EXTRAS", "").replace(",", " ").split()):
    if extra not in project["optional-dependencies"]:
        raise SystemExit(f"Unknown SAG_API_EXTRAS group: {extra}")
    dependencies.extend(project["optional-dependencies"][extra])
Path("/tmp/requirements.txt").write_text("\n".join(dependencies), encoding="utf-8")
PY
RUN pip install --upgrade pip hatchling \
 && pip install -r /tmp/requirements.txt

# 再安装本项目本身（无依赖解析，保持快速重建）。
COPY sag_api ./sag_api
COPY sag_agent ./sag_agent
RUN pip install --no-deps --no-build-isolation .

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD curl --noproxy '*' -fsS http://localhost:8000/api/v1/system/health || exit 1

CMD ["uvicorn", "sag_api.main:app", "--host", "0.0.0.0", "--port", "8000"]
