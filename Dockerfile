FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py release.py ./
COPY bot/ bot/
COPY config/ config/
COPY database/ database/
COPY scheduler/ scheduler/
COPY scraper/ scraper/
COPY services/ services/
COPY utils/ utils/

USER 1000:1000
CMD ["python", "main.py"]
