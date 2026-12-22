FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    EVE_CALL_HOST=0.0.0.0 \
    EVE_CALL_PORT=5090 \
    EVE_CALL_DB=/data/eve-call.db \
    EVE_CALL_SEED="" \
    EVE_CALL_SKILL_PATH=/app/skills/sphere/SKILL.md

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY skills ./skills
COPY bridge ./bridge

RUN pip install --no-cache-dir . && rm -rf /root/.cache

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 5090

CMD ["python", "-m", "eve_call"]
