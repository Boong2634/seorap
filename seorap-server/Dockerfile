FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    SEORAP_DATA_DIR=/var/lib/seorap SEORAP_HTML=/app/index.html
WORKDIR /app
COPY seorap-server/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && groupadd --gid 10001 seorap \
    && useradd --uid 10001 --gid 10001 --no-create-home seorap \
    && mkdir /var/lib/seorap && chown 10001:10001 /var/lib/seorap
COPY seorap-server/seorap/ /app/seorap/
COPY output/pdf/seorap-map-example-notice.pdf /app/seorap/demo/notice.pdf
COPY output/seorap-shop-preview.html /app/index.html
USER 10001:10001
EXPOSE 8000
CMD ["python", "-m", "uvicorn", "seorap.web:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
