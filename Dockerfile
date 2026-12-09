FROM python:3.11-slim

# Без системных утилит: PyMuPDF (pymupdf) вместо poppler-utils (pdfinfo/pdftoppm).
# LibreOffice (soffice) НЕ устанавливается: office-ветка (DOCX/PPTX) не поддерживается.
# curl НЕ нужен: healthcheck через python urllib.

# Python-зависимости (версии из .venv) + pymupdf + депы excel-parser
RUN pip install --no-cache-dir --proxy http://swp.nestlesoft.net:10020 \
    fastapi==0.135.3 \
    uvicorn==0.44.0 \
    python-dotenv==1.2.2 \
    tiktoken==0.12.0 \
    pillow==13.0.0 \
    beautifulsoup4==4.15.0 \
    openpyxl==3.1.5 \
    chardet==7.7.0 \
    "pydantic>=2.0" \
    "lxml>=4.9.0" \
    "xxhash>=3.0.0" \
    "xlrd>=2.0.0" \
    pymupdf==1.26.3

# Кэш tiktoken: BPE-файл o200k_base скачивается при первом get_encoding()
# и кэшируется в TIKTOKEN_CACHE_DIR. Сборщик НЕ имеет прямого доступа в
# интернет (только через прокси pip), поэтому кэш копируется в образ.
# Обновлять: скачать o200k_base.tiktoken и положить в tiktoken_cache/.
ENV TIKTOKEN_CACHE_DIR=/app/tiktoken_cache
COPY tiktoken_cache/ /app/tiktoken_cache/

# excel-parser (локальный wheel, не с PyPI — там чужой пакет)
COPY excel_parser-0.2.1-py3-none-any.whl /tmp/
RUN pip install --no-cache-dir --proxy http://swp.nestlesoft.net:10020 \
    /tmp/excel_parser-0.2.1-py3-none-any.whl \
    && rm /tmp/excel_parser-0.2.1-py3-none-any.whl

# Код docparse (пакет docparse/ + entrypoint + соседние модули)
WORKDIR /app
COPY openwebui_docparse.py compression_check.py csv_parser.py ./
COPY docparse/ ./docparse/

# POSTPROCESS_DIR (volume-mount при run, путь внутри контейнера)
ENV POSTPROCESS_DIR=/model
ENV HOST=0.0.0.0
# SSL-сертификаты: volume-mount /certs (см. docker-compose.yml).
# Если /certs/root-ca.cer смонтирован — Python-SSL будет использовать его.
# openwebui_docparse.py подхватывает это в самом начале (до импортов).
ENV SSL_CERT_FILE=/certs/root-ca.cer
# PORT: дефолт 8100. Переопределяется через environment.PORT в docker-compose
# (который в свою очередь берёт ${PORT} из .env на хосте).
ENV PORT=8100

# Healthcheck: python urllib (без curl). Читаем $PORT — работает при любом порту.
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD python -c "import os,urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8100')+'/health',timeout=4).status==200 else 1)"

CMD ["python", "openwebui_docparse.py"]