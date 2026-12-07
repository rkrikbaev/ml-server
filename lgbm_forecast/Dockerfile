FROM python:3.11-slim

WORKDIR /app

# зависимости отдельным слоем — кешируются при rebuild
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# исходник пайплайна
COPY src/pipeline.py src/pipeline.py

# папки для данных и моделей монтируются снаружи
RUN mkdir -p data models

ENV PYTHONUNBUFFERED=1

ENTRYPOINT ["python", "src/pipeline.py"]
CMD ["--help"]
