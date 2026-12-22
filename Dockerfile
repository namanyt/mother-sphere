FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MOTHER_SPHERE_HOST=0.0.0.0 \
    MOTHER_SPHERE_PORT=5090 \
    MOTHER_SPHERE_DB=/data/mother-sphere.db \
    MOTHER_SPHERE_SEED="" \
    MOTHER_SPHERE_SKILL_PATH=/app/skills/sphere/SKILL.md

WORKDIR /app

COPY pyproject.toml README.md ./
COPY src ./src
COPY skills ./skills
COPY bridge ./bridge

RUN pip install --no-cache-dir . && rm -rf /root/.cache

RUN mkdir -p /data
VOLUME ["/data"]
EXPOSE 5090

CMD ["python", "-m", "mother_sphere"]
