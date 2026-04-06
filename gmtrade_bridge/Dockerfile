FROM python:3.10-slim

ENV PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

WORKDIR /app

# Copy requirements first for caching
COPY requirements.txt .
RUN pip install --no-cache-dir --default-timeout=1000 -r requirements.txt
RUN pip install --no-cache-dir --default-timeout=1000 grpcio gmtrade==3.0.6
RUN pip install --no-cache-dir --default-timeout=1000 gm

# Copy application code
COPY . .

# Expose port
EXPOSE 4400

# Run the application
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "4400"]
