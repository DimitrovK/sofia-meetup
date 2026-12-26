FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /uvx /bin/

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project

COPY meetup ./meetup
COPY web ./web

# Timetable for today's service date (Europe/Sofia), built from the public static feed.
# If the container starts on a later day, the app builds a fresh one on start-up.
RUN python -m meetup.build --date today --out data/

RUN useradd --system --no-create-home app && chown -R app /app
USER app

EXPOSE 8080
CMD ["uvicorn", "meetup.app:app", "--host", "0.0.0.0", "--port", "8080"]
