FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --create-home app
COPY . .
USER app
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]

FROM base AS tests
RUN if [ -d .test-wheels ]; then \
      python -m pip install --user --no-index --find-links=.test-wheels -r requirements-dev.txt; \
    else \
      python -m pip install --user --no-cache-dir -r requirements-dev.txt; \
    fi
ENV PYTEST_ADDOPTS="-p no:cacheprovider"
CMD ["python", "-m", "pytest", "-q"]

FROM base AS runtime
