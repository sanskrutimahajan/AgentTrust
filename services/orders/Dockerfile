# Build context: services/
FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
COPY orders/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY common/ common/
COPY orders/ orders/
ARG RELEASE=1.0.0
ENV APP_VERSION=${RELEASE}
LABEL org.agenttrust.service="orders" org.agenttrust.version="${RELEASE}"
RUN useradd --uid 10001 app
USER app
EXPOSE 8000
HEALTHCHECK --interval=5s --timeout=2s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=2)"
CMD ["uvicorn", "orders.app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
