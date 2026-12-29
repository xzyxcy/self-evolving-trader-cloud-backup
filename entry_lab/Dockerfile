FROM python:3.13-slim
WORKDIR /lab
COPY engine.py sources.py worker.py observe.py ./
CMD ["python", "-B", "-u", "observe.py"]
