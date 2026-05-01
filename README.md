# Geffen Product Parser

Парсер каталога товаров с [geffen.ru](https://geffen.ru). Собирает товары из указанной категории, скачивает изображения и документы, формирует CSV-файлы, совместимые с WooCommerce (плагин для CMS WordPress).

## Что делает скрипт

- Обходит все страницы категории и собирает ссылки на карточки товаров
- Извлекает: название, артикул, краткое и полное описание, характеристики, изображения, документы
- Строит цепочки категорий на основе хлебных крошек
- Скачивает медиафайлы (изображения и документы) с дедупликацией
- Формирует `products.csv` в формате, близком к стандартному импорту WooCommerce
- Создаёт `assets_manifest.csv` со связкой «товар → файл»

### Оптимизации

- **Дедупликация медиа:** одинаковые документы и изображения не скачиваются повторно — один файл переиспользуется в CSV для всех товаров
- **Переиспользование между запусками:** парсер проверяет соседние папки `output_*` и использует уже скачанные файлы по данным из `assets_manifest.csv`
- **Многопоточность:** товары обрабатываются параллельно (настраивается через `--workers`)
- **Устойчивость к ошибкам:** повторные запросы при сетевых сбоях, настраиваемые таймауты
- Имена файлов и пути в CSV приводятся к нижнему регистру для совместимости с WordPress

## Установка

```bash
git clone https://github.com/Marina-Filatova/geffen-parser.git
cd geffen-parser
pip install -r requirements.txt
```
## Зависимости
- Python 3.8+
- requests
- beautifulsoup4
- Pillow

## Использование
### Быстрый старт
```bash
python geffen_parser.py \
  --category-url "https://geffen.ru/product/teplogeneratornaya/kollektornaya_sistema_teplogeneratornoy/" \
  --output-dir output
  ```
### С ограничением числа товаров (для теста)
```bash
python geffen_parser.py \
  --category-url "https://geffen.ru/catalog/akusticheskie-sistemy/" \
  --output-dir output \
  --limit 5
  ```
### Многопоточная обработка
``` bash
python geffen_parser.py \
  --category-url "https://geffen.ru/product/teplogeneratornaya/kollektornaya_sistema_teplogeneratornoy/" \
  --output-dir output \
  --workers 6
```
Рекомендуется начинать с --workers 4 или 6. Если сайт начинает чаще отдавать таймауты — уменьшите число потоков.

### Для медленного соединения
``` bash
python geffen_parser.py \
  --category-url "https://geffen.ru/product/teplogeneratornaya/kollektornaya_sistema_teplogeneratornoy/" \
  --output-dir output \
  --timeout 60 \
  --retries 5 \
  --retry-delay 3
  ```
### С префиксом URL для медиафайлов
Если вы планируете загрузить файлы на свой сайт, укажите URL-префикс — поля Изображения и _product_documents_html в CSV будут сформированы с учётом этого пути:

```bash
python geffen_parser.py \
  --category-url "https://geffen.ru/product/teplogeneratornaya/kollektornaya_sistema_teplogeneratornoy/" \
  --output-dir output \
  --media-url-prefix "https://ваш-сайт.ru/wp-content/uploads/geffen"
  ```
Если --media-url-prefix не указан, используется путь WordPress по умолчанию: /wp-content/uploads/YYYY/MM/.

### Только CSV без скачивания файлов
```bash
python geffen_parser.py \
  --category-url "https://geffen.ru/product/teplogeneratornaya/kollektornaya_sistema_teplogeneratornoy/" \
  --output-dir output \
  --no-download-media
  ```

## Параметры командной строки
| Параметр | Тип | По умолчанию | Описание |
|----------|-----|--------------|----------|
| `--category-url` | `str` | *обязательный* | URL категории для парсинга |
| `--output-dir` | `str` | `output` | Папка для сохранения результатов |
| `--csv-name` | `str` | `products.csv` | Имя итогового CSV-файла |
| `--media-url-prefix` | `str` | `""` | Префикс URL для медиафайлов в CSV |
| `--delay` | `float` | `0.3` | Пауза между запросами (секунды) |
| `--limit` | `int` | `0` | Максимальное число товаров (0 = без ограничений) |
| `--workers` | `int` | `4` | Число параллельных потоков |
| `--timeout` | `float` | `30` | Таймаут HTTP-запросов (секунды) |
| `--retries` | `int` | `3` | Число повторов при сетевой ошибке |
| `--retry-delay` | `float` | `2` | Пауза между повторами (секунды) |
| `--no-download-media` | `flag` | `False` | Не скачивать медиафайлы |
| `--stop-on-error` | `flag` | `False` | Останавливать процесс на первой ошибке |

### Выходные файлы
```text
output/
├── products.csv           # Основной CSV для импорта в WooCommerce
├── assets_manifest.csv    # Связка «товар → файл»
└── *.jpg, *.pdf, ...      # Скачанные медиафайлы
```
### Структура products.csv
Содержит колонки, совместимые с WooCommerce:
- ID, Тип, Артикул, Имя, Опубликован
- Краткое описание, Описание
- Категории (построены по хлебным крошкам)
- Изображения (URL или пути к файлам)
- _documentation_url (URL документов)
- _product_documents_html (готовая HTML-разметка для отображения документов)
- Динамические атрибуты (Название, Значения, Видимость, Глобальный)

## Структура assets_manifest.csv
| Колонка | Описание |
|---------|----------|
| `product_id` | ID товара на сайте |
| `sku` | Артикул товара |
| `name` | Название товара |
| `asset_type` | Тип файла (`image` или `document`) |
| `asset_title` | Заголовок файла |
| `source_url` | Исходный URL файла |
| `local_path` | Локальный путь к скачанному файлу |
| `import_value` | Значение для импорта в CSV |
| `product_url` | URL товара-источника |

## Особенности работы
- Хлебные крошки: категории строятся на основе навигационной цепочки сайта с добавлением корневой категории «Бренды > GEFFEN»
- Атрибуты: извлекаются из таблицы характеристик на странице товара; артикул выносится в отдельное поле
- Изображения: собираются из галереи товара (основное изображение и дополнительные)
- Документы: извлекаются из блока «Документация» на странице товара
- Дедупликация: если у нескольких товаров один и тот же файл (по URL), он скачивается один раз и переиспользуется
- Кеширование между запусками: парсер проверяет манифесты в соседних output_* папках и не скачивает повторно уже имеющиеся файлы

## Примечания
- Парсер включает задержки между запросами, чтобы не нагружать сайт
- Для работы требуется активное интернет-соединение
- Рекомендуется сначала протестировать на небольшом количестве товаров (--limit 5)
- Медиафайлы кешируются между запусками — это ускоряет повторные запуски