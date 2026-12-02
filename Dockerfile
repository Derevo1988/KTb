FROM mcr.microsoft.com/playwright/python:v1.65.3-jammy

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY actors_parser.py .

CMD ["python", "actors_parser.py"]
