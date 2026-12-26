FROM python:3.13.13-slim-trixie

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src

RUN pip install --no-cache-dir .

RUN groupadd --gid 10001 webchat \
    && useradd --uid 10001 --gid 10001 --no-create-home --shell /usr/sbin/nologin webchat

USER webchat

EXPOSE 8080

CMD ["uvicorn", "ai_house.main:app", "--host", "0.0.0.0", "--port", "8080"]
