FROM python:3.12-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src

# Run the tests with: docker build --target test .
FROM base AS test
RUN pip install -e ".[dev]"
COPY tests ./tests
COPY config.yaml ./
RUN ruff check . && pytest -q -p no:cacheprovider

FROM base AS app
RUN pip install . && rm -rf src build pyproject.toml \
    && useradd --uid 1000 --create-home vesper \
    && mkdir data && chown vesper:vesper data
USER vesper
CMD ["python", "-m", "vesper.main"]
