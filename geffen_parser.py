#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import csv
from datetime import datetime
import html
import logging
import mimetypes
import re
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup
from requests import Response


DEFAULT_COLUMNS = [
    "ID",
    "Тип",
    "Артикул",
    "Имя",
    "Опубликован",
    "Рекомендуемый?",
    "Видимость в каталоге",
    "Краткое описание",
    "Описание",
    "Наличие",
    "Возможен ли предзаказ?",
    "Продано индивидуально?",
    "Разрешить отзывы от клиентов?",
    "Базовая цена",
    "Категории",
    "Изображения",
]

BASE_URL = "https://geffen.ru"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36"
)


@dataclass
class Asset:
    asset_type: str
    source_url: str
    local_path: str
    import_value: str
    title: str


@dataclass
class Product:
    product_id: str
    url: str
    name: str
    sku: str
    short_description: str
    description: str
    categories: str
    attributes: list[tuple[str, str]]
    images: list[Asset]
    documents: list[Asset]


@dataclass
class DocumentCache:
    by_url: dict[str, Asset]
    by_stem: dict[str, int]
    existing_assets: dict[str, Asset]
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class ImageCache:
    by_url: dict[str, Asset]
    by_stem: dict[str, int]
    existing_assets: dict[str, Asset]
    lock: threading.Lock = field(default_factory=threading.Lock)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Парсер товаров geffen.ru в формат, совместимый с примером WooCommerce CSV."
    )
    parser.add_argument("--category-url", required=True, help="URL категории.")
    parser.add_argument("--output-dir", default="output", help="Папка для CSV и файлов.")
    parser.add_argument("--csv-name", default="products.csv", help="Имя итогового CSV файла.")
    parser.add_argument(
        "--media-url-prefix",
        default="",
        help="Префикс URL для файлов после загрузки на сайт.",
    )
    parser.add_argument("--delay", type=float, default=0.3, help="Пауза между запросами.")
    parser.add_argument("--limit", type=int, default=0, help="Ограничить число товаров.")
    parser.add_argument(
        "--no-download-media",
        action="store_true",
        help="Не скачивать файлы, а только записывать ссылки.",
    )
    parser.add_argument("--timeout", type=float, default=30.0, help="Таймаут HTTP-запросов.")
    parser.add_argument("--retries", type=int, default=3, help="Повторы при сетевой ошибке.")
    parser.add_argument("--retry-delay", type=float, default=2.0, help="Пауза между повторами.")
    parser.add_argument(
        "--stop-on-error",
        action="store_true",
        help="Останавливать процесс на первой ошибке.",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=4,
        help="Число параллельных потоков для обработки товаров.",
    )
    return parser.parse_args()


def build_session() -> requests.Session:
    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    return session


def request_with_retries(
    session: requests.Session,
    url: str,
    timeout: float,
    retries: int,
    retry_delay: float,
    stream: bool = False,
) -> Response:
    last_error: Exception | None = None
    attempts = max(retries, 1)
    for attempt in range(1, attempts + 1):
        try:
            response = session.get(url, timeout=timeout, stream=stream)
            response.raise_for_status()
            return response
        except requests.RequestException as exc:
            last_error = exc
            if attempt >= attempts:
                break
            wait_seconds = retry_delay * attempt
            logging.warning(
                "Сетевая ошибка (%s/%s) для %s: %s. Повтор через %.1f сек.",
                attempt,
                attempts,
                url,
                exc,
                wait_seconds,
            )
            time.sleep(wait_seconds)
    assert last_error is not None
    raise last_error


def fetch_soup(
    session: requests.Session,
    url: str,
    timeout: float,
    retries: int,
    retry_delay: float,
) -> BeautifulSoup:
    response = request_with_retries(session, url, timeout, retries, retry_delay)
    return BeautifulSoup(response.text, "html.parser")


def clean_text(value: str) -> str:
    value = html.unescape(value or "")
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def normalize_href(href: str) -> str:
    return urljoin(BASE_URL, href.strip())


def slug_token(value: str, fallback: str = "item") -> str:
    token = re.sub(r"[^A-Za-z0-9._-]+", "_", value or fallback)
    token = token.strip("._-").lower()
    return token or fallback


def extension_from_url(url: str, content_type: str | None = None) -> str:
    path_ext = Path(urlparse(url).path).suffix
    if path_ext:
        return path_ext.lower()
    guessed = mimetypes.guess_extension((content_type or "").split(";")[0].strip())
    return (guessed or "").lower()


def media_base_prefix(asset_type: str, media_url_prefix: str) -> str:
    if media_url_prefix:
        return media_url_prefix.rstrip("/")
    now = datetime.now()
    base = f"/wp-content/uploads/{now.year}/{now.month:02d}"
    if asset_type == "image":
        return f"https://elikontech.ru{base}"
    return base


def make_import_value(filename: str, media_url_prefix: str, asset_type: str) -> str:
    return f"{media_base_prefix(asset_type, media_url_prefix)}/{filename.lower()}"


def filename_from_asset(asset: Asset) -> str:
    if asset.local_path:
        return Path(asset.local_path).name.lower()
    return Path(urlparse(asset.import_value).path).name.lower()


def discover_existing_assets(project_dir: Path, current_output_dir: Path) -> tuple[dict[str, Asset], dict[str, Asset]]:
    images: dict[str, Asset] = {}
    documents: dict[str, Asset] = {}
    for candidate in project_dir.iterdir():
        if not candidate.is_dir():
            continue
        if candidate.resolve() == current_output_dir.resolve():
            continue
        if not candidate.name.lower().startswith("output"):
            continue
        manifest_path = candidate / "assets_manifest.csv"
        if not manifest_path.exists():
            continue
        try:
            with manifest_path.open("r", encoding="utf-8-sig", newline="") as fh:
                reader = csv.DictReader(fh)
                for row in reader:
                    source_url = (row.get("source_url") or "").strip()
                    local_path = (row.get("local_path") or "").strip().lower()
                    import_value = (row.get("import_value") or "").strip().lower()
                    asset_title = (row.get("asset_title") or "").strip()
                    asset_type = (row.get("asset_type") or "").strip().lower()
                    if not source_url or not import_value:
                        continue
                    asset = Asset(
                        asset_type=asset_type,
                        source_url=source_url,
                        local_path=local_path,
                        import_value=import_value,
                        title=asset_title,
                    )
                    if asset_type == "image":
                        images.setdefault(source_url, asset)
                    elif asset_type == "document":
                        documents.setdefault(source_url, asset)
        except Exception as exc:
            logging.warning("Не удалось прочитать manifest %s: %s", manifest_path, exc)
    return images, documents


def build_asset_from_manifest(source_url: str, existing_asset: Asset, title: str) -> Asset:
    filename = filename_from_asset(existing_asset)
    return Asset(
        asset_type=existing_asset.asset_type,
        source_url=source_url,
        local_path=filename,
        import_value=existing_asset.import_value,
        title=title or existing_asset.title,
    )


def download_asset(
    session: requests.Session,
    source_url: str,
    target_dir: Path,
    file_stem: str,
    asset_type: str,
    media_url_prefix: str,
    timeout: float,
    retries: int,
    retry_delay: float,
    should_download: bool,
    title: str,
) -> Asset:
    response = request_with_retries(
        session=session,
        url=source_url,
        timeout=timeout,
        retries=retries,
        retry_delay=retry_delay,
        stream=True,
    )
    ext = extension_from_url(source_url, response.headers.get("Content-Type"))
    filename = f"{file_stem}{ext}".lower()
    target_path = target_dir / filename

    if should_download:
        target_dir.mkdir(parents=True, exist_ok=True)
        with target_path.open("wb") as fh:
            for chunk in response.iter_content(chunk_size=1024 * 64):
                if chunk:
                    fh.write(chunk)

    return Asset(
        asset_type=asset_type,
        source_url=source_url,
        local_path=filename,
        import_value=make_import_value(filename, media_url_prefix, asset_type),
        title=title,
    )


def unique_file_stem(base_stem: str, used_stems: dict[str, int]) -> str:
    current = used_stems.get(base_stem, 0)
    used_stems[base_stem] = current + 1
    if current == 0:
        return base_stem
    return f"{base_stem}_{current + 1:02d}"


def parse_categories(soup: BeautifulSoup, attributes: dict[str, str]) -> str:
    breadcrumb_items = [
        clean_text(node.get_text(" ", strip=True))
        for node in soup.select("ul.breadcrumb li span[itemprop='name']")
    ]
    breadcrumb_items = [
        item for item in breadcrumb_items if item and item not in {"Главная", "Продукция"}
    ]
    if breadcrumb_items:
        breadcrumb_items = breadcrumb_items[:-1]

    brand = attributes.get("Бренд") or "GEFFEN"
    root = f"Бренды > {brand}"
    chain: list[str] = []
    current: list[str] = []
    for item in breadcrumb_items:
        current.append(item)
        chain.append(f"{root} > {' > '.join(current)}")

    ordered = [root]
    ordered.extend(reversed(chain))
    seen: set[str] = set()
    unique: list[str] = []
    for item in ordered:
        if item not in seen:
            unique.append(item)
            seen.add(item)
    return ", ".join(unique)


def extract_product_links(soup: BeautifulSoup, category_url: str) -> list[str]:
    category_path = urlparse(category_url).path.rstrip("/")
    links: list[str] = []
    seen: set[str] = set()
    for anchor in soup.select(".catalog.item-views a[href], .ajax_load a[href]"):
        href = anchor.get("href", "").strip()
        if not href:
            continue
        full_url = normalize_href(href)
        path = urlparse(full_url).path.rstrip("/")
        if not re.search(r"/\d+$", path):
            continue
        if not path.startswith(category_path):
            continue
        if full_url in seen:
            continue
        seen.add(full_url)
        links.append(full_url)
    return links


def extract_pagination_links(soup: BeautifulSoup, category_url: str) -> list[str]:
    category_path = urlparse(category_url).path.rstrip("/")
    links: list[str] = []
    seen: set[str] = set()
    for anchor in soup.select("a[href]"):
        href = anchor.get("href", "").strip()
        if not href:
            continue
        full_url = normalize_href(href)
        parsed = urlparse(full_url)
        if not parsed.path.rstrip("/").startswith(category_path):
            continue
        if "PAGEN_" not in parsed.query and "page=" not in parsed.query.lower():
            continue
        if full_url in seen:
            continue
        seen.add(full_url)
        links.append(full_url)
    return links


def crawl_category(
    session: requests.Session,
    category_url: str,
    timeout: float,
    delay: float,
    limit: int,
    retries: int,
    retry_delay: float,
) -> list[str]:
    queue = [category_url]
    seen_pages: set[str] = set()
    product_links: list[str] = []
    seen_products: set[str] = set()

    while queue:
        page_url = queue.pop(0)
        if page_url in seen_pages:
            continue
        seen_pages.add(page_url)
        logging.info("Считываю категорию: %s", page_url)
        soup = fetch_soup(session, page_url, timeout, retries, retry_delay)

        for link in extract_product_links(soup, category_url):
            if link in seen_products:
                continue
            seen_products.add(link)
            product_links.append(link)
            if limit and len(product_links) >= limit:
                return product_links

        for link in extract_pagination_links(soup, category_url):
            if link not in seen_pages and link not in queue:
                queue.append(link)

        if delay:
            time.sleep(delay)

    return product_links


def parse_attributes(soup: BeautifulSoup) -> list[tuple[str, str]]:
    attributes: list[tuple[str, str]] = []
    for row in soup.select("table.props_table tr.char"):
        name_node = row.select_one(".char_name")
        value_node = row.select_one(".char_value")
        name = clean_text(name_node.get_text(" ", strip=True)) if name_node else ""
        value = clean_text(value_node.get_text(" ", strip=True)) if value_node else ""
        if name and value:
            attributes.append((name, value))
    return attributes


def parse_documents(
    soup: BeautifulSoup,
    session: requests.Session,
    product_id: str,
    sku: str,
    files_dir: Path,
    media_url_prefix: str,
    timeout: float,
    retries: int,
    retry_delay: float,
    should_download: bool,
    document_cache: DocumentCache,
) -> list[Asset]:
    documents: list[Asset] = []
    seen_on_product: set[str] = set()
    for anchor in soup.select("ul.file_list a[href]"):
        href = anchor.get("href", "").strip()
        if not href:
            continue
        source_url = normalize_href(href)
        if source_url in seen_on_product:
            continue
        seen_on_product.add(source_url)

        cached_asset = document_cache.by_url.get(source_url)
        if cached_asset is not None:
            documents.append(cached_asset)
            continue

        title = clean_text(anchor.get_text(" ", strip=True)) or Path(urlparse(source_url).path).stem
        with document_cache.lock:
            cached_asset = document_cache.by_url.get(source_url)
            if cached_asset is not None:
                documents.append(cached_asset)
                continue
            base_stem = slug_token(Path(urlparse(source_url).path).stem, fallback=f"{sku or product_id}_doc")
            file_stem = unique_file_stem(base_stem, document_cache.by_stem)

        existing_asset = document_cache.existing_assets.get(source_url)
        if existing_asset is not None:
            asset = build_asset_from_manifest(source_url, existing_asset, title)
        else:
            asset = download_asset(
                session=session,
                source_url=source_url,
                target_dir=files_dir,
                file_stem=file_stem,
                asset_type="document",
                media_url_prefix=media_url_prefix,
                timeout=timeout,
                retries=retries,
                retry_delay=retry_delay,
                should_download=should_download,
                title=title,
            )

        with document_cache.lock:
            cached_asset = document_cache.by_url.setdefault(source_url, asset)
        documents.append(cached_asset)
    return documents


def parse_images(
    soup: BeautifulSoup,
    session: requests.Session,
    product_id: str,
    sku: str,
    files_dir: Path,
    media_url_prefix: str,
    timeout: float,
    retries: int,
    retry_delay: float,
    should_download: bool,
    image_cache: ImageCache,
) -> list[Asset]:
    images: list[Asset] = []
    seen_on_product: set[str] = set()
    selectors = ["#slider .slides a[href]", ".galery a[href]"]

    def handle_url(source_url: str, title: str) -> None:
        if source_url in seen_on_product:
            return
        seen_on_product.add(source_url)

        cached_asset = image_cache.by_url.get(source_url)
        if cached_asset is not None:
            images.append(cached_asset)
            return

        with image_cache.lock:
            cached_asset = image_cache.by_url.get(source_url)
            if cached_asset is not None:
                images.append(cached_asset)
                return
            base_stem = slug_token(Path(urlparse(source_url).path).stem, fallback=f"{sku or product_id}_img")
            file_stem = unique_file_stem(base_stem, image_cache.by_stem)

        existing_asset = image_cache.existing_assets.get(source_url)
        if existing_asset is not None:
            asset = build_asset_from_manifest(source_url, existing_asset, title)
        else:
            asset = download_asset(
                session=session,
                source_url=source_url,
                target_dir=files_dir,
                file_stem=file_stem,
                asset_type="image",
                media_url_prefix=media_url_prefix,
                timeout=timeout,
                retries=retries,
                retry_delay=retry_delay,
                should_download=should_download,
                title=title,
            )

        with image_cache.lock:
            cached_asset = image_cache.by_url.setdefault(source_url, asset)
        images.append(cached_asset)

    for selector in selectors:
        for node in soup.select(selector):
            href = node.get("href") if node.name == "a" else node.get("src")
            if not href:
                continue
            source_url = normalize_href(href)
            title = clean_text(node.get("title", "")) or clean_text(node.get("alt", "")) or source_url
            handle_url(source_url, title)

    if images:
        return images

    for node in soup.select("[itemprop='image']"):
        href = node.get("src")
        if not href:
            continue
        source_url = normalize_href(href)
        title = clean_text(node.get("title", "")) or clean_text(node.get("alt", "")) or source_url
        handle_url(source_url, title)
    return images


def parse_product(
    session: requests.Session,
    url: str,
    output_dir: Path,
    media_url_prefix: str,
    timeout: float,
    retries: int,
    retry_delay: float,
    delay: float,
    should_download: bool,
    image_cache: ImageCache,
    document_cache: DocumentCache,
) -> Product:
    logging.info("Считываю товар: %s", url)
    soup = fetch_soup(session, url, timeout, retries, retry_delay)

    product_id_match = re.search(r"/(\d+)/?$", urlparse(url).path)
    if not product_id_match:
        raise ValueError(f"Не удалось определить ID товара по URL: {url}")
    product_id = product_id_match.group(1)

    name = clean_text((soup.select_one("h1#pagetitle") or soup.select_one("h1")).get_text(" ", strip=True))
    preview_node = soup.select_one(".previewtext")
    preview = clean_text(preview_node.get_text(" ", strip=True)) if preview_node else ""
    description_node = soup.select_one("#desc .content")
    description = clean_text(description_node.get_text(" ", strip=True)) if description_node else preview
    attributes_list = parse_attributes(soup)
    attributes_map = {key: value for key, value in attributes_list}
    sku = attributes_map.get("Артикул", "")
    attributes = [(key, value) for key, value in attributes_list if key != "Артикул"]
    categories = parse_categories(soup, attributes_map)

    files_dir = output_dir
    files_dir.mkdir(parents=True, exist_ok=True)

    images = parse_images(
        soup=soup,
        session=session,
        product_id=product_id,
        sku=sku,
        files_dir=files_dir,
        media_url_prefix=media_url_prefix,
        timeout=timeout,
        retries=retries,
        retry_delay=retry_delay,
        should_download=should_download,
        image_cache=image_cache,
    )
    documents = parse_documents(
        soup=soup,
        session=session,
        product_id=product_id,
        sku=sku,
        files_dir=files_dir,
        media_url_prefix=media_url_prefix,
        timeout=timeout,
        retries=retries,
        retry_delay=retry_delay,
        should_download=should_download,
        document_cache=document_cache,
    )

    if delay:
        time.sleep(delay)

    return Product(
        product_id=product_id,
        url=url,
        name=name,
        sku=sku,
        short_description=description if preview == name else (preview or description),
        description=description or preview,
        categories=categories,
        attributes=attributes,
        images=images,
        documents=documents,
    )


def build_documents_html(documents: Iterable[Asset]) -> str:
    items = []
    for doc in documents:
        title = html.escape(doc.title, quote=True)
        href = html.escape(doc.import_value, quote=True)
        items.append(f'<li><a href="{href}" target="_blank">{title}</a></li>')
    if not items:
        return ""
    return '<ul class="product-documents">' + "".join(items) + "</ul>"


def build_csv_headers(max_attributes: int) -> list[str]:
    headers = list(DEFAULT_COLUMNS)
    for index in range(1, max(max_attributes, 10) + 1):
        headers.extend(
            [
                f"Название атрибута {index}",
                f"Значения атрибутов {index}",
                f"Видимость атрибута {index}",
                f"Глобальный атрибут {index}",
            ]
        )
    headers.extend(
        [
            "_documentation_url",
            "_product_documents_html",
        ]
    )
    return headers


def product_to_row(product: Product, max_attributes: int) -> dict[str, str]:
    row = {
        "ID": "",
        "Тип": "simple",
        "Артикул": product.sku,
        "Имя": product.name,
        "Опубликован": "1",
        "Рекомендуемый?": "0",
        "Видимость в каталоге": "visible",
        "Краткое описание": product.short_description,
        "Описание": product.description,
        "Наличие": "1",
        "Возможен ли предзаказ?": "0",
        "Продано индивидуально?": "0",
        "Разрешить отзывы от клиентов?": "0",
        "Базовая цена": "0",
        "Категории": product.categories,
        "Изображения": ", ".join(asset.import_value for asset in product.images),
        "_documentation_url": ", ".join(asset.import_value for asset in product.documents),
        "_product_documents_html": build_documents_html(product.documents),
    }

    for index in range(1, max(max_attributes, 10) + 1):
        row[f"Название атрибута {index}"] = ""
        row[f"Значения атрибутов {index}"] = ""
        row[f"Видимость атрибута {index}"] = ""
        row[f"Глобальный атрибут {index}"] = ""

    for index, (name, value) in enumerate(product.attributes, start=1):
        row[f"Название атрибута {index}"] = name
        row[f"Значения атрибутов {index}"] = value
        row[f"Видимость атрибута {index}"] = "1"
        row[f"Глобальный атрибут {index}"] = "0"

    return row


def write_products_csv(products: list[Product], destination: Path) -> None:
    max_attributes = max((len(product.attributes) for product in products), default=0)
    headers = build_csv_headers(max_attributes)
    with destination.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers)
        writer.writeheader()
        for product in products:
            writer.writerow(product_to_row(product, max_attributes))


def write_assets_manifest(products: list[Product], destination: Path) -> None:
    headers = [
        "product_id",
        "sku",
        "name",
        "asset_type",
        "asset_title",
        "source_url",
        "local_path",
        "import_value",
        "product_url",
    ]
    with destination.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=headers)
        writer.writeheader()
        for product in products:
            for asset in [*product.images, *product.documents]:
                writer.writerow(
                    {
                        "product_id": product.product_id,
                        "sku": product.sku,
                        "name": product.name,
                        "asset_type": asset.asset_type,
                        "asset_title": asset.title,
                        "source_url": asset.source_url,
                        "local_path": asset.local_path,
                        "import_value": asset.import_value,
                        "product_url": product.url,
                    }
                )


def main() -> int:
    args = parse_args()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    project_dir = output_dir.parent

    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")

    category_session = build_session()
    should_download = not args.no_download_media
    existing_images, existing_documents = discover_existing_assets(project_dir, output_dir)
    image_cache = ImageCache(by_url={}, by_stem={}, existing_assets=existing_images)
    document_cache = DocumentCache(by_url={}, by_stem={}, existing_assets=existing_documents)

    try:
        product_links = crawl_category(
            session=category_session,
            category_url=args.category_url,
            timeout=args.timeout,
            delay=args.delay,
            limit=args.limit,
            retries=args.retries,
            retry_delay=args.retry_delay,
        )
        if not product_links:
            raise RuntimeError("В указанной категории не найдено ни одного товара.")

        products_map: dict[int, Product] = {}

        def worker(index: int, url: str) -> tuple[int, Product]:
            local_session = build_session()
            product = parse_product(
                session=local_session,
                url=url,
                output_dir=output_dir,
                media_url_prefix=args.media_url_prefix,
                timeout=args.timeout,
                retries=args.retries,
                retry_delay=args.retry_delay,
                delay=args.delay,
                should_download=should_download,
                image_cache=image_cache,
                document_cache=document_cache,
            )
            return index, product

        max_workers = max(args.workers, 1)
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(worker, index, url): (index, url)
                for index, url in enumerate(product_links)
            }
            for future in concurrent.futures.as_completed(futures):
                index, url = futures[future]
                try:
                    finished_index, product = future.result()
                    products_map[finished_index] = product
                except Exception as exc:
                    if args.stop_on_error:
                        raise
                    logging.warning("Пропускаю товар из-за ошибки: %s (%s)", url, exc)

        products = [products_map[index] for index in sorted(products_map)]

        csv_path = output_dir / args.csv_name
        manifest_path = output_dir / "assets_manifest.csv"
        write_products_csv(products, csv_path)
        write_assets_manifest(products, manifest_path)

        logging.info("Готово: %s", csv_path)
        logging.info("Связка файлов и товаров: %s", manifest_path)
        if should_download:
            logging.info("Файлы сохранены в: %s", output_dir)
        return 0
    except Exception as exc:  # pragma: no cover
        logging.error("Парсер завершился с ошибкой: %s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
