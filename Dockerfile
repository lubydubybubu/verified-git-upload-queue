FROM python:3.12-slim

# git for the queue itself; gitleaks is optional (tests use a scanner stub).
RUN apt-get update \
 && apt-get install -y --no-install-recommends git tzdata \
 && rm -rf /var/lib/apt/lists/*

RUN useradd --create-home --uid 10001 app
WORKDIR /app
COPY --chown=app:app . /app
RUN pip install --no-cache-dir ".[test]"

USER app
ENV PYTHONDONTWRITEBYTECODE=1
CMD ["python", "-m", "pytest", "-q"]
