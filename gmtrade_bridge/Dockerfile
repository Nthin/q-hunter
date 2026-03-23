FROM docker.1ms.run/python:3.10-slim

WORKDIR /app

# Copy requirements first for caching
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
RUN pip install --no-cache-dir gmtrade
RUN pip install --no-cache-dir gm

# Copy application code
COPY . .

# Expose port
EXPOSE 44000

# Run the application
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "44000"]
