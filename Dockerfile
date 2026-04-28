# syntax=docker/dockerfile:1
FROM python:3.13-slim

ARG PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_INDEX_URL=${PIP_INDEX_URL}

WORKDIR /app

COPY requirements.deploy.txt ./requirements.deploy.txt
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install -r requirements.deploy.txt

COPY app ./app

EXPOSE 44000

CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "44000"]
