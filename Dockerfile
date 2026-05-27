FROM python:3.12-slim

WORKDIR /app

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

COPY pyproject.toml README.md ./
COPY src/ src/

RUN uv pip install --system --no-cache .
RUN chmod -R a+rX /usr/local/lib/python3.12/site-packages/chasquidns

ENTRYPOINT ["python", "-m", "chasquidns"]
