FROM python:3.12-slim

WORKDIR /app

# The bot runs as this user.
RUN groupadd --gid 10001 espresso \
    && useradd --uid 10001 --gid 10001 --no-create-home \
        --shell /usr/sbin/nologin espresso

COPY slack_bot/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY slack_bot/ /app/
RUN chmod -R a+rX /app

USER espresso

CMD ["python3", "-u", "bot.py"]
