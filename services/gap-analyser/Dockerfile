FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY gap_analyser ./gap_analyser

RUN useradd --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data/gap-analysis \
    && chown -R app:app /data

USER app

EXPOSE 8025

ENTRYPOINT ["python", "-m"]
CMD ["gap_analyser.cli", "analyse"]
