# 标准基础镜像（后期可换 ssyx03/uv:latest 加速）
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_SYSTEM_PYTHON=0 \
    UV_LINK_MODE=copy

# uv 二进制（比 pip 快一个数量级，且与本地一致）
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /uvx /bin/

WORKDIR /app

# 先只拷依赖清单，最大化层缓存命中
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY src ./src
COPY contracts ./contracts
COPY alembic ./alembic
COPY alembic.ini ./
COPY scripts ./scripts

RUN uv sync --frozen --no-dev

ENV PATH="/app/.venv/bin:$PATH"

EXPOSE 8000

# 默认跑 API；worker 用 command 覆盖
CMD ["uvicorn", "nexus.bootstrap.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
