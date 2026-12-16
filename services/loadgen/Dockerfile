FROM python:3.12-slim
WORKDIR /app
ENV PYTHONUNBUFFERED=1
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt
COPY loadgen.py .
RUN useradd --uid 10001 app
USER app
CMD ["python", "loadgen.py"]
