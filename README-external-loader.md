# docparse — внешний документ-лоадер (Nemotron Parse)

## Быстрый старт

```bash
# 1. Конфигурация (в .env подставите свои ключи)
cp .env.example .env

# 2. Сборка + push образа в registry (ai-nestle.cr.cloud.ru/docparse:latest)
./build.sh

# 3. На целевом сервере:
#    - скопировать docker-compose.yml + .env
#    - создать каталог логов:
#      sudo mkdir -p /var/log/nemotron-parse && sudo chown $USER /var/log/nemotron-parse
#    - поднять контейнер:
#      docker compose up -d
#    - проверить:
#      PORT=$(grep -E '^PORT=' .env | cut -d= -f2 | tr -d '[:space:]' || true); PORT=${PORT:-8100}
#      curl -s http://127.0.0.1:$PORT/health
```

Деплой-специфичные compose/env для конкретных серверов (например, RUMOSAR112) лежат
отдельно и в репозиторий не коммитятся (см. `.gitignore` — каталог `on112/`).

> Тестовые данные (`tests_office/*.xlsx|docx|pptx|json|pdf`) в репозиторий не коммитятся —
> тесты `tests_office/*.py` работают только локально с реальными файлами.

## Что это

Сервис, который подключён к OpenWebUI как **External Document Loader**. Он принимает загруженный документ и возвращает структурированные чанки (markdown + metadata) для RAG-индексации.

## Поддерживаемые форматы

| Формат                     | Расширения                     | Как обрабатывается                                                                           |
| -------------------------------- | ---------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| **PDF**                    | `.pdf`                                 | Рендер в изображения -> Nemotron-3.5-Parse (OCR + layout) -> markdown с таблицами |
| **Изображения** | `.png`, `.jpg`, `.jpeg`, `.webp` | Nemotron-3.5-Parse (OCR) -> markdown                                                                          |
| **Excel**                  | `.xlsx`, `.xlsm`, `.xls`           | excel-parser -> markdown-таблицы                                                                       |
| **CSV / TSV**              | `.csv`, `.tsv`                       | csv_parser -> markdown-таблицы                                                                         |
| **Текст**             | `.txt`, `.text`, `.log`, `.md`   | Прямой decode (chardet: UTF-8 / CP1251 / Latin-1)                                                       |
| **Word**                   | `.docx`                                | XML-разбор -> markdown (заголовки, списки, таблицы) + **OCR встроенных картинок** |
| **PowerPoint**             | `.pptx`                                | XML-разбор -> markdown по слайдам + **OCR встроенных картинок**                     |

**Не поддерживается:** `.doc`, `.ppt` (старый бинарный формат) - сервис вернёт сообщение: *«Please convert to DOCX or PPTX»*.

**Изображения внутри DOCX/PPTX:** извлекаются автоматически и обрабатываются через Nemotron (OCR). Результаты вставляются в markdown как blockquote:

```
> **[Изображение 1]**
> Текст из картинки (OCR)
```

- Нормализация: PIL -> RGB PNG, даунскейл до 1800px, белый фон для прозрачных
- Фильтрация: < 100px, aspect > 10, однотонные, > 15 МБ raw
- Дедупликация: SHA-256 (логотипы и другие повторяющиеся картинки парсятся один раз)
- Параллельный OCR: 2 воркера (не нагружает GPU для PDF)
- EMF/WMF без SVG-fallback пропускаются с пометкой
- Отключить: `OCR_IMAGES=0` в `.env`

## Лимиты

**Нетабличные форматы** (PDF, изображения, текст, DOCX/PPTX): превышение любого
лимита — HTTP **413**, файл не парсится. Truncate убран: документ либо грузится
в модель целиком, либо возвращается ошибка. Проверка размера делается по
`Content-Length` до чтения тела запроса — слишком большой файл не нагружает сервер.

**Табличные форматы** (Excel/CSV): truncate по суммарному бюджету токенов/строк,
как раньше (пометка `truncated=true` в metadata последнего чанка).

| Параметр                            | Обычный режим | Elevated (`X-Docparse-Elevated: 1`) |
| ----------------------------------- | ----------------------- | ------------------------- |
| PDF: размер файла                   | 50 МБ (`PDF_MAX_FILE_MB`) | 500 МБ (`ELEVATED_PDF_MAX_FILE_MB`) |
| PDF: страниц                        | 250 (`MAX_PAGES`)       | 2500 (`ELEVATED_MAX_PAGES`) |
| Изображения: размер файла           | 20 МБ (`IMAGE_MAX_FILE_MB`) | 100 МБ (`ELEVATED_IMAGE_MAX_FILE_MB`) |
| Текст: размер файла                 | 10 МБ (`TXT_MAX_FILE_MB`) | 100 МБ (`ELEVATED_TXT_MAX_FILE_MB`) |
| DOCX / PPTX: размер файла           | 50 МБ (`OFFICE_MAX_FILE_MB`) | 500 МБ (`ELEVATED_OFFICE_MAX_FILE_MB`) |
| DOCX / PPTX: символов в документе   | 2 000 000 (`OFFICE_MAX_CHARS`) | 20 000 000 (`ELEVATED_OFFICE_MAX_CHARS`) |
| PPTX: слайдов                       | 250 (`OFFICE_MAX_SLIDES`) | 2500 (`ELEVATED_OFFICE_MAX_SLIDES`) |
| Excel: размер файла                 | 100 МБ                  | 1000 МБ                   |
| Excel: ячеек на лист                | 2 000 000               | 20 000 000                |
| Excel: суммарный бюджет токенов     | 150 000 (truncate)      | 1 000 000 (truncate)      |
| CSV: размер файла / строк           | 50 МБ / 50 000          | 500 МБ / 1 000 000        |
| DOCX / PPTX: картинок на документ   | 2500 (большие по площади, остальные - пометка) | — |
| DOCX / PPTX: размер одной картинки  | 15 МБ raw (больше - пропускается) | — |

### Elevated-лимиты (X-Docparse-Elevated: 1)

Сервис используется не только из OpenWebUI, поэтому крупный документ можно
пропарсить из curl с повышенными лимитами:

```bash
curl -X PUT "$URL/process" \
     -H "X-Filename: big.pdf" -H "Content-Type: application/pdf" \
     -H "X-Docparse-Elevated: 1" \
     --data-binary @big.pdf
```

Если на сервере задан env `ELEVATED_TOKEN`, добавьте `-H "X-Docparse-Token: <значение>"`;
без корректного токена elevated-запрос вернёт **403**. Актуальные значения лимитов —
`GET /health`, секция `limits` (normal / elevated).

## Что вернётся в чанки

- **PDF / изображения** - markdown по страницам: заголовки, абзацы, таблицы (HTML->md), блоки с bbox (координаты) в metadata
- **Excel** - markdown-таблицы по чанкам (до 2000 токенов на чанк), metadata: sheet, block_type, token_count
- **CSV** - markdown-таблицы, metadata: total_rows, encoding
- **Текст** - весь файл в одном чанке, metadata: encoding, encoding_confidence
- **DOCX** - markdown: #-заголовки, - списки, | таблицы + `> **[Изображение N]**` (OCR), один чанк
- **PPTX** - markdown: `## Slide N` + текст слайда + `> **[Изображение N]**` (OCR), один чанк

## Fallback-механизмы

- **Nemotron не справился** (обрезанная генерация finish_reason=length) -> страница пере-парсится через **Qwen 3.8-27B**
- **Nemotron галлюцинировал** (compression ratio >= 6.0) -> параллельный reparse через Qwen
- **Excel/CSV очередь полна** (8 одновременных) -> 503, повторить позже

## Поддержка

При проблемах: `tail /var/log/nemotron-parse/docparse.log` на сервере RUMOSAR112.
