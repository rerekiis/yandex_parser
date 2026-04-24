FROM python:3.11-slim

WORKDIR /app

# Устанавливаем системные зависимости для Playwright
RUN apt-get update && apt-get install -y \
    wget \
    gnupg \
    && rm -rf /var/lib/apt/lists/*

# Копируем зависимости и устанавливаем их
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Устанавливаем браузер chromium и его системные зависимости
RUN playwright install --with-deps chromium

# Копируем исходный код
COPY . .

# Отключаем буферизацию вывода Python для логов
ENV PYTHONUNBUFFERED=1

CMD ["python", "main.py"]
