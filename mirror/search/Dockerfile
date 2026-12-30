FROM python:3.13-slim
RUN pip install --no-cache-dir "psycopg[binary]>=3.2,<4"
COPY mb_barcode.py /app/mb_barcode.py
USER nobody
CMD ["python3", "-u", "/app/mb_barcode.py"]
