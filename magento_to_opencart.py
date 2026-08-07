#!/usr/bin/env python3
"""
Magento -> OpenCart CSV Converter
==================================
Converts Magento exported CSV files into OpenCart compatible CSV import
format. This mirrors the companion BigCommerce -> OpenCart converter's
architecture (same output layout, same start-ID prompts, same
extension-friendly CSVs) but reads Magento's own export schemas instead.

Magento doesn't ship its product/customer/order exports as three neat rows
each carrying everything (like BigCommerce's single-row product export
does) -- it splits customers and their addresses into two DIFFERENT
CSVs, and Magento's admin order grid export doesn't carry line items at
all. To keep this a genuine drop-in converter this script expects THREE
possible input files, auto-detected by header the same way the
BigCommerce script does:

  products file         (System > Data Transfer > Export, Entity Type =
                         Products) ->
    sku, product_type, attribute_set_code, name, description,
    short_description, price, special_price, weight, qty, is_in_stock,
    product_online, visibility, categories, base_image, small_image,
    thumbnail_image, additional_images, url_key, meta_title,
    meta_keywords, meta_description, additional_attributes, created_at,
    updated_at

  customers file          (a customer-grid report export -- one row per
                          customer, with the address built into the same
                          row rather than a separate file) ->
    ID, Name, Email, Group, Phone, ZIP, Country, State/Province,
    Customer Since, Web Site, Confirmed email, Account Created in,
    Billing Address, Shipping Address, Date of Birth, Tax VAT Number,
    Gender, Street Address, City, Fax, VAT Number, Company, Billing
    Firstname, Billing Lastname, Account Lock, Mailchimp, Approval
    Status
  `Street Address` may itself contain an embedded newline separating
  address line 1 and line 2. `Billing Address`/`Shipping Address` are
  the same address pre-flattened into one string and aren't used for
  anything other than a fallback, since `Street Address` + `City` +
  `State/Province` + `ZIP` + `Country` are already broken into fields.
  `Account Lock` ('Locked'/'Unlocked') maps to the customer's status.

  orders file             (Sales > Orders grid "Export" button, or a
                          custom report) -> one row per order:
    Order #, Purchase Date, Status, Customer Email, Customer Group,
    Bill-to Name, Ship-to Name, Grand Total, Subtotal, Shipping and
    Handling, Tax Amount, Discount Amount, Payment Method, Shipping
    Method, Billing Address, Shipping Address, Items
  Magento does not ship one fixed universal export layout for orders
  (there is no built-in "line items" column in the admin grid export --
  that view is order-header-only), so `Items` above is the most common
  shape produced by custom order-export reports/extensions: one or more
  "SKU: x, Name: y, Qty: n, Price: p, Row Total: t" segments joined by
  `|`. If your export's headers differ, either rename your CSV's header
  row to match, or adjust the `.get(...)` calls in OrderConverter below.

Two product columns pack multiple values into a single cell:
  - `categories`: one or more full paths such as
    "Default Category/Men/Shirts" separated by `,`. Each `/`-separated
    segment becomes its own parent-linked oc_category row (deduplicated
    across products by full path), and the product is linked to every
    listed leaf category (Magento allows a product in several
    categories at once, unlike BigCommerce's export).
  - `additional_images`: one or more image paths/URLs separated by `,`.
    Combined with `base_image`/`small_image`/`thumbnail_image` (each a
    single path/URL) to build the product's full image list; the first
    resolved image becomes the product's main image.

Image values from Magento can be either a bare relative path (e.g.
"/m/y/myimage.jpg", the normal Magento product-image column format) or a
full URL (some export tools resolve them to the live media URL). Both are
handled -- see ImageDownloader below.

`additional_attributes` packs custom/EAV attributes as `key=value` pairs
joined by `,`. This script looks for a `manufacturer` key inside it (the
common convention for brand data on Magento catalogs) and turns distinct
values into real oc_manufacturer rows, linked via
oc_product.manufacturer_id. Any other keys in that column are ignored.

Notes on other columns:
  - `attribute_set_code`, `visibility`, `url_key`, `updated_at` have no
    oc_product equivalent and are not written anywhere (`product_online`
    / `is_in_stock` DO map to oc_product.status / stock_status_id).

Author: AI Assistant
Version: 1.0.0 (Magento edition)
Python: 3.8+
"""

import csv
import logging
import os
import re
import sys
import urllib.request
import urllib.error
from collections import defaultdict, OrderedDict
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Any, Tuple
import hashlib

# Configure logging
# On Windows, the console's default codepage (cp1252) can't encode some
# characters, which previously caused "UnicodeEncodeError" logging errors.
# Forcing UTF-8 on the file handler and reconfiguring stdout (Python 3.7+)
# avoids that regardless of platform.
if hasattr(sys.stdout, 'reconfigure'):
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='backslashreplace')
    except Exception:
        pass

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger(__name__)


class Config:
    """Configuration class for the converter."""

    INPUT_DIR = "input"
    OUTPUT_DIR = "output"
    REFERENCE_DIR = "output"
    EXTENSION_OUTPUT_DIR = "output_for_extension"

    # Input files no longer need specific names. Every *.csv placed inside
    # INPUT_DIR is opened and auto-classified as a product/customer/
    # customer-address/order file by looking at its header row (see
    # MagentoToOpenCartConverter._detect_input_files).

    # If a Magento image column holds a bare relative path (e.g.
    # "/m/y/photo.jpg") rather than a full URL, it gets downloaded from
    # this base (Magento's public media/catalog/product root). Leave
    # blank to skip bare-path images entirely (they'll be logged and
    # skipped rather than crash the run).
    MAGENTO_MEDIA_BASE_URL = ""  # e.g. "https://mystore.com/media/catalog/product"

    # OpenCart default values
    DEFAULT_LANGUAGE_ID = 1
    DEFAULT_STORE_ID = 0
    DEFAULT_CUSTOMER_GROUP_ID = 1
    DEFAULT_ORDER_STATUS_ID = 1  # Pending
    DEFAULT_STOCK_STATUS_ID = 7  # In Stock
    DEFAULT_TAX_CLASS_ID = 0
    DEFAULT_WEIGHT_CLASS_ID = 1  # kg
    DEFAULT_LENGTH_CLASS_ID = 1  # cm
    DEFAULT_SORT_ORDER = 0
    DEFAULT_ATTRIBUTE_GROUP_ID = 1
    DEFAULT_PRICE = 0.0
    DEFAULT_ADDRESS_ZONE_ID = 0
    DEFAULT_ADDRESS_COUNTRY_ID = 0

    ORDER_STATUS_NAMES = {
        1: 'Pending',
        3: 'Completed',
        10: 'Cancelled',
        11: 'Refunded',
        12: 'Partially Fulfilled',
    }


class CSVReader:
    """Handles reading and parsing CSV files with robust error handling."""

    @staticmethod
    def read_csv(file_path: str, encoding: str = 'utf-8-sig') -> List[Dict[str, str]]:
        """
        Read CSV file and return list of dictionaries, preserving row order.
        """
        data = []

        if not os.path.exists(file_path):
            logger.error(f"File not found: {file_path}")
            return data

        try:
            with open(file_path, 'r', encoding=encoding, errors='ignore') as file:
                sample = file.read(4096)
                file.seek(0)

                # Only the DELIMITER is taken from csv.Sniffer() -- its
                # quoting/doublequote/escapechar guesses are unreliable on
                # real-world exports (e.g. Magento description HTML often
                # contains doubled quotes like `style=""font-family...`,
                # which is standard Excel-style `""` escaping of a literal
                # `"`; csv.Sniffer sometimes wrongly guesses
                # doublequote=False for these, which makes the parser stop
                # trusting that escaping, terminate the quoted field
                # early, and spill the rest of a multi-line description
                # into bogus extra rows). Always parsing with the
                # standard 'excel' quoting rules (quotechar='"',
                # doublequote=True) avoids that regardless of what the
                # sniffer guessed.
                dialect = 'excel'
                try:
                    sniffed = csv.Sniffer().sniff(sample)
                    if sniffed.delimiter in (',', ';', '\t', '|') and sniffed.delimiter != ',':
                        class _DetectedDialect(csv.excel):
                            delimiter = sniffed.delimiter
                        dialect = _DetectedDialect
                except csv.Error:
                    logger.warning(
                        f"Could not sniff CSV delimiter for {file_path}, "
                        f"falling back to default comma-delimited dialect"
                    )

                reader = csv.DictReader(file, dialect=dialect)

                for row in reader:
                    cleaned_row = {}
                    for key, value in row.items():
                        if key is None:
                            continue
                        if value is None:
                            cleaned_row[key.strip()] = ''
                        else:
                            cleaned_row[key.strip()] = value.strip()
                    data.append(cleaned_row)

                logger.info(f"Successfully read {len(data)} rows from {file_path}")
                return data

        except Exception as e:
            logger.error(f"Error reading CSV file {file_path}: {e}")
            return data


class CSVWriter:
    """Handles writing CSV files in OpenCart format for MySQL import."""

    @staticmethod
    def write_csv(file_path: str, headers: List[str], data: List[Dict[str, Any]],
                  use_auto_increment: bool = False, id_field: str = 'product_id'):
        try:
            os.makedirs(os.path.dirname(file_path), exist_ok=True)

            data_to_write = data.copy()

            if use_auto_increment and id_field in headers:
                pass  # explicit IDs are needed to maintain relationships across CSV files

            with open(file_path, 'w', newline='', encoding='utf-8') as file:
                writer = csv.DictWriter(file, fieldnames=headers, quoting=csv.QUOTE_ALL, lineterminator='\n')
                writer.writeheader()

                for row in data_to_write:
                    row_data = {}
                    for header in headers:
                        value = row.get(header, '')
                        if value is None:
                            value = ''
                        row_data[header] = value
                    writer.writerow(row_data)

            logger.info(f"Successfully wrote {len(data)} rows to {file_path}")

        except Exception as e:
            logger.error(f"Error writing CSV file {file_path}: {e}")
            raise


class DataNormalizer:
    """Handles data normalization and transformation between formats."""

    @staticmethod
    def clean_handle(handle: str) -> str:
        if not handle:
            return ''
        cleaned = re.sub(r'[^a-zA-Z0-9\s-]', '', handle.lower())
        cleaned = re.sub(r'\s+', '-', cleaned)
        return cleaned.strip('-')

    @staticmethod
    def clean_html_description(html: str) -> str:
        if not html:
            return ''
        html = re.sub(r'<script.*?>.*?</script>', '', html, flags=re.DOTALL)
        html = re.sub(r'<style.*?>.*?</style>', '', html, flags=re.DOTALL)
        return html

    @staticmethod
    def clean_title(title: str) -> str:
        if not title:
            return ''
        clean = re.sub(r'<[^>]+>', '', title)
        clean = re.sub(r'\s+', ' ', clean).strip()
        if not re.search(r'[a-zA-Z0-9]', clean):
            return ''
        return clean[:255]

    @staticmethod
    def is_valid_title(title: str) -> bool:
        if not title:
            return False
        clean_title = DataNormalizer.clean_title(title)
        if not clean_title:
            return False
        if title.startswith('<') and len(clean_title) < 3:
            return False
        if len(clean_title) < 2:
            return False
        return True

    @staticmethod
    def parse_price(price_str: str) -> float:
        if not price_str or str(price_str).strip() == '':
            return 0.0
        try:
            cleaned = re.sub(r'[^0-9.\-]', '', str(price_str).strip())
            if cleaned:
                return float(cleaned)
            return 0.0
        except (ValueError, TypeError):
            logger.debug(f"Could not parse price: '{price_str}', using default 0.0")
            return 0.0

    @staticmethod
    def parse_int(value: str, default: int = 0) -> int:
        if not value:
            return default
        try:
            cleaned = re.sub(r'[^0-9-]', '', str(value).strip())
            return int(cleaned) if cleaned not in ('', '-') else default
        except (ValueError, TypeError):
            return default

    @staticmethod
    def parse_bool(value: str, default: bool = True) -> bool:
        if value is None or str(value).strip() == '':
            return default
        return str(value).strip().lower() in ('true', '1', 'yes', 'y')

    @staticmethod
    def parse_magento_date(value: str, default: Optional[str] = None) -> str:
        """
        Magento exports dates in ISO-ish forms, most commonly
        'YYYY-MM-DD HH:MM:SS' (its own DB format) but sometimes just
        'YYYY-MM-DD' or 'MM/DD/YYYY' from custom report exports. Returns
        'YYYY-MM-DD HH:MM:SS' for OpenCart's datetime columns; falls back
        to `default` (or now) if unparseable.
        """
        if default is None:
            default = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        if not value or not str(value).strip():
            return default
        value = str(value).strip()
        for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d', '%m/%d/%Y', '%m/%d/%Y %H:%M:%S',
                    '%b %d, %Y %I:%M:%S %p', '%b %d, %Y', '%d-%m-%Y %H:%M', '%d-%m-%Y'):
            try:
                return datetime.strptime(value, fmt).strftime('%Y-%m-%d %H:%M:%S')
            except ValueError:
                continue
        logger.debug(f"Could not parse Magento date: '{value}', using default")
        return default

    @staticmethod
    def generate_password_hash(email: str) -> str:
        if not email:
            return ''
        salt = "opencart_salt_2024"
        return hashlib.sha256(f"{email}{salt}".encode()).hexdigest()


class ImageDownloader:
    """
    Resolves Magento product image references (either full URLs from an
    export tool, or Magento's usual bare relative paths like
    "/m/y/photo.jpg") into a local folder structured the way OpenCart
    expects, and returns the RELATIVE path OpenCart's database columns
    actually need.

    This exists because OpenCart's `oc_product.image` / `oc_product_image.image`
    columns are NEVER a full URL, and never Magento's own
    `/m/y/photo.jpg` media-path shape either -- they're a path relative
    to the store's local `image/` folder (the shipped demo value
    `catalog/demo/canon_eos_5d_2.jpg` is an example of exactly this).

    Downloaded/copied files are saved under
    OUTPUT_DIR/images/catalog/magento/, and the CSV columns get the
    matching relative path 'catalog/magento/<filename>'. After running
    this script, copy that images/catalog/magento/ folder into your live
    OpenCart install's `image/catalog/magento/` folder (via FTP/hosting
    file manager) so the relative path actually resolves to a real file.
    """

    RELATIVE_PREFIX = "catalog/magento"

    def __init__(self, output_dir: str, media_base_url: str = ""):
        self.local_dir = os.path.join(output_dir, "images", "catalog", "magento")
        os.makedirs(self.local_dir, exist_ok=True)
        self.media_base_url = media_base_url.rstrip('/')
        self.url_to_relative_path: Dict[str, Optional[str]] = {}
        self.failed_urls: List[str] = []
        self.downloaded_count = 0

    def get_local_path(self, image_ref: str) -> Optional[str]:
        """
        Return the relative path for this image reference, downloading it
        if needed. `image_ref` may be a full URL, or a bare Magento
        relative path (e.g. "/m/y/photo.jpg") which gets resolved against
        Config.MAGENTO_MEDIA_BASE_URL.
        """
        if not image_ref:
            return None

        if image_ref in self.url_to_relative_path:
            return self.url_to_relative_path[image_ref]

        if image_ref.lower().startswith(('http://', 'https://')):
            download_url = image_ref
        elif self.media_base_url:
            download_url = f"{self.media_base_url}/{image_ref.lstrip('/')}"
        else:
            logger.warning(
                f"Image '{image_ref}' is a bare Magento path and no "
                f"MAGENTO_MEDIA_BASE_URL is configured -- skipping it. Set "
                f"Config.MAGENTO_MEDIA_BASE_URL to your store's media/catalog/"
                f"product URL to enable downloading these."
            )
            self.url_to_relative_path[image_ref] = None
            return None

        filename = self._safe_filename(image_ref)
        local_full_path = os.path.join(self.local_dir, filename)
        relative_path = f"{self.RELATIVE_PREFIX}/{filename}"

        try:
            request = urllib.request.Request(download_url, headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(request, timeout=20) as response:
                data = response.read()
            with open(local_full_path, 'wb') as f:
                f.write(data)
            self.url_to_relative_path[image_ref] = relative_path
            self.downloaded_count += 1
            logger.info(f"Downloaded image: {download_url} -> {relative_path}")
            return relative_path
        except Exception as e:
            logger.warning(f"Failed to download image {download_url}: {e}")
            self.failed_urls.append(download_url)
            self.url_to_relative_path[image_ref] = None
            return None

    @staticmethod
    def _safe_filename(ref: str) -> str:
        """Keep the original filename where possible, but make it collision-safe."""
        raw_name = ref.split('/')[-1].split('?')[0]
        raw_name = re.sub(r'[^a-zA-Z0-9._-]', '_', raw_name)
        if not raw_name or '.' not in raw_name:
            raw_name = (raw_name or 'image') + '.jpg'

        name, ext = os.path.splitext(raw_name)
        digest = hashlib.md5(ref.encode()).hexdigest()[:8]
        return f"{name}_{digest}{ext}"


class ProductConverter:
    """
    Converts Magento products to OpenCart product format.

    Targets Magento's standard "Products" data-export template (System >
    Data Transfer > Export): one row per simple product (columns: sku,
    product_type, name, description, short_description, price,
    special_price, weight, qty, is_in_stock, product_online, visibility,
    categories, base_image, small_image, thumbnail_image,
    additional_images, additional_attributes, ...).

    Configurable products / their child variations are out of scope for
    this converter (Magento represents them across multiple rows linked
    by `configurable_variations`, which has no equivalent in OpenCart's
    flat oc_product_option model without significant custom mapping) --
    every row here is written as a single simple product
    (`variant='0'`), same as the source BigCommerce converter did for its
    export shape.

    - `categories`: one or more full paths (e.g.
      "Default Category/Men/Shirts") separated by `,`. Each `/`-separated
      segment becomes its own parent-linked oc_category row (deduplicated
      across products by full path), and the product is linked to EVERY
      listed leaf category.
    - Images: `base_image`, `small_image`, `thumbnail_image` (single
      path/URL each) plus `additional_images` (`,`-separated path/URL
      list) are combined, deduplicated, and downloaded/resolved via
      ImageDownloader. The first resolved image becomes the product's
      main image.
    - `additional_attributes` packs custom EAV attributes as `key=value`
      pairs joined by `,`. A `manufacturer` key (case-insensitive) is
      pulled out and turned into a real oc_manufacturer row.
    """

    # Matches one "key=value" pair inside additional_attributes.
    _ATTR_PAIR_RE = re.compile(r'(?P<key>[^=,]+)=(?P<value>[^,]*)')

    def __init__(self, start_id=None, use_auto_increment=True, image_downloader: 'ImageDownloader' = None, **kwargs):
        self.sku_to_product_id: Dict[str, int] = {}    # SKU -> OpenCart product_id (used to link orders)
        self.sku_to_price: Dict[str, float] = {}        # SKU -> price (used for order line pricing fallback)
        # Kept for interface-compatibility with OrderConverter; this
        # converter doesn't map configurable-product options, so this
        # always stays empty.
        self.sku_to_option_resolution: Dict[str, List[Tuple[str, str, int, int]]] = {}

        # category path tuple (e.g. ('Default Category','Men','Shirts'))
        # -> category_id, so repeated paths across products reuse one row
        # and each `/`-segment gets its own parent-linked category.
        self.category_path_map: Dict[Tuple[str, ...], int] = {}
        self.categories_out: List[Dict] = []             # rows for oc_category.csv
        self.category_descriptions_out: List[Dict] = []  # rows for oc_category_description.csv

        self.manufacturer_map: Dict[str, int] = {}       # manufacturer name -> manufacturer_id
        self.manufacturers_out: List[Dict] = []          # rows for oc_manufacturer.csv

        self.image_downloader = image_downloader

        self.current_product_id = start_id or 1
        self.current_category_id = kwargs.get('start_category_id', 1)
        self.current_manufacturer_id = kwargs.get('start_manufacturer_id', 1)

        self.current_product_image_id = 1

        self.use_auto_increment = use_auto_increment

        self.stats = {
            'total_products': 0,
            'total_rows': 0,
            'successful_conversions': 0,
            'failed_conversions': 0,
            'skipped_products': 0,
            'failed_handles': [],
            'skipped_handles': []
        }

        logger.info(f"ProductConverter initialized: use_auto_increment={use_auto_increment}, "
                    f"start_id={self.current_product_id}")

    def convert_products(self, magento_rows: List[Dict]) -> Dict[str, List]:
        self.stats['total_rows'] = len(magento_rows)
        self.stats['total_products'] = len(magento_rows)

        logger.info(f"Converting {len(magento_rows)} products (one row per product)...")

        result = {
            'products': [],
            'product_descriptions': [],
            'product_images': [],
            'product_options': [],
            'product_option_values': [],
            'product_to_category': [],
            'product_attributes': [],
            'product_codes': [],
            'attributes': [],
            'attribute_descriptions': [],
        }

        for idx, row in enumerate(magento_rows, 1):
            label = row.get('name', '').strip() or row.get('sku', '').strip() or f"product_{idx}"
            try:
                # Configurable-product parent rows describe the family, not
                # a sellable item on their own -- skip them; their simple
                # child rows (product_type='simple') carry the real data.
                if row.get('product_type', 'simple').strip().lower() == 'configurable':
                    logger.info(f"Skipping configurable parent row: {label}")
                    self.stats['skipped_products'] += 1
                    self.stats['skipped_handles'].append(label)
                    continue

                if not self._is_valid_product(row, label):
                    logger.warning(f"Skipping product with invalid data: {label}")
                    self.stats['skipped_products'] += 1
                    self.stats['skipped_handles'].append(label)
                    continue

                self._convert_product(label, row, result)
                self.stats['successful_conversions'] += 1

                if idx % 50 == 0:
                    logger.info(f"Processed {idx}/{len(magento_rows)} products...")

            except Exception as e:
                logger.error(f"Error converting product {label}: {e}")
                self.stats['failed_conversions'] += 1
                self.stats['failed_handles'].append(label)
                continue

        logger.info(f"Product conversion complete: {self.stats['successful_conversions']} successful, "
                    f"{self.stats['failed_conversions']} failed, {self.stats['skipped_products']} skipped")

        if self.stats['failed_handles']:
            logger.warning(f"Failed products: {', '.join(self.stats['failed_handles'][:10])}"
                           f"{'...' if len(self.stats['failed_handles']) > 10 else ''}")

        if self.stats['skipped_handles']:
            logger.warning(f"Skipped products: {', '.join(self.stats['skipped_handles'][:10])}"
                           f"{'...' if len(self.stats['skipped_handles']) > 10 else ''}")

        return result

    def _is_valid_product(self, row: Dict, label: str) -> bool:
        name = row.get('name', '')
        if not DataNormalizer.is_valid_title(name):
            return False
        return True

    def _convert_product(self, label: str, row: Dict, result: Dict):
        raw_title = row.get('name', '')
        title = DataNormalizer.clean_title(raw_title) or label

        body_html = row.get('description', '') or row.get('short_description', '')
        sku = row.get('sku', '').strip()

        weight = DataNormalizer.parse_price(row.get('weight', '0'))

        display_product_id = self.current_product_id
        self.current_product_id += 1

        if sku:
            self.sku_to_product_id[sku] = display_product_id

        retail_price = DataNormalizer.parse_price(row.get('price', '0'))
        special_price = DataNormalizer.parse_price(row.get('special_price', '0'))
        base_price = special_price if special_price > 0 else retail_price

        if sku:
            self.sku_to_price[sku] = base_price

        stock_level = DataNormalizer.parse_int(row.get('qty', '0'), default=0)
        in_stock = DataNormalizer.parse_bool(row.get('is_in_stock', '1'), default=True)
        is_online = DataNormalizer.parse_bool(row.get('product_online', '1'), default=True)

        manufacturer_name = self._extract_manufacturer(row.get('additional_attributes', ''))
        manufacturer_id = self._get_or_create_manufacturer(manufacturer_name)

        product = {
            'product_id': display_product_id,
            'master_id': display_product_id,
            'model': sku or self._generate_model(label),
            'sku': sku or '',
            'upc': '',
            'ean': '',
            'jan': '',
            'isbn': '',
            'mpn': '',
            'location': '',
            'variant': '0',   # configurable/child variants are not mapped
            'override': '0',
            'quantity': stock_level,
            'stock_status_id': Config.DEFAULT_STOCK_STATUS_ID if in_stock else 5,  # 5 = 'Out Of Stock' in OC default data
            'image': '',
            'manufacturer_id': manufacturer_id,
            'shipping': '1',
            'price': f"{base_price:.2f}",
            'points': '0',
            'tax_class_id': Config.DEFAULT_TAX_CLASS_ID,
            'date_available': datetime.now().strftime('%Y-%m-%d'),
            'weight': f"{weight:.4f}",
            'weight_class_id': Config.DEFAULT_WEIGHT_CLASS_ID,
            'length': '0.0000',
            'width': '0.0000',
            'height': '0.0000',
            'length_class_id': Config.DEFAULT_LENGTH_CLASS_ID,
            'subtract': '1',
            'minimum': '1',
            'rating': '0',
            'sort_order': Config.DEFAULT_SORT_ORDER,
            'status': '1' if is_online else '0',
            'viewed': '0',
            'date_added': DataNormalizer.parse_magento_date(row.get('created_at', '')),
            'date_modified': DataNormalizer.parse_magento_date(row.get('updated_at', ''))
        }
        result['products'].append(product)

        description = {
            'product_id': display_product_id,
            'language_id': Config.DEFAULT_LANGUAGE_ID,
            'name': title[:255],
            'description': DataNormalizer.clean_html_description(body_html)[:65535],
            'tag': '',
            'meta_title': (row.get('meta_title', '') or title)[:255],
            'meta_description': row.get('meta_description', '')[:255],
            'meta_keyword': row.get('meta_keywords', '')[:255]
        }
        result['product_descriptions'].append(description)

        # Images: base_image / small_image / thumbnail_image (each a
        # single path/URL) plus additional_images (`,`-separated). Each
        # is resolved via self.image_downloader (see its docstring for
        # why Magento's raw path/URL alone doesn't render in OpenCart)
        # and swapped for the relative path OpenCart's database columns
        # actually need.
        images = self._parse_images(row)
        for idx, image_ref in enumerate(images):
            if not image_ref:
                continue

            local_path = self.image_downloader.get_local_path(image_ref) if self.image_downloader else None
            image_value = local_path or ''  # skip broken/undownloadable images rather than store a raw path

            if not image_value:
                continue

            product_image = {
                'product_image_id': self.current_product_image_id,
                'product_id': display_product_id,
                'image': image_value[:255],
                'sort_order': idx
            }
            result['product_images'].append(product_image)
            self.current_product_image_id += 1

            if idx == 0 and not product['image']:
                product['image'] = image_value[:255]

        leaf_category_ids = self._parse_categories(row.get('categories', ''))
        for category_id in leaf_category_ids:
            result['product_to_category'].append({
                'product_id': display_product_id,
                'category_id': category_id
            })

    def _generate_model(self, label: str) -> str:
        if label:
            clean_label = re.sub(r'[^a-zA-Z0-9]', '', label)[:10].upper()
            return f"MOD-{self.current_product_id}-{clean_label}"
        return f"MOD-{self.current_product_id}"

    def _parse_images(self, row: Dict) -> List[str]:
        """
        Combines base_image, small_image, thumbnail_image (each a single
        cell) with additional_images (a `,`-separated list -- Magento's
        System Export always joins multiple additional images with a
        plain comma, not `|`), in that order, deduplicated, keeping the
        base image first so it becomes the product's main image.
        """
        refs = []
        for col in ('base_image', 'small_image', 'thumbnail_image'):
            val = (row.get(col) or '').strip()
            if val and val.lower() not in ('no_selection', 'none'):
                refs.append(val)

        additional = row.get('additional_images', '') or ''
        for part in additional.split(','):
            part = part.strip()
            if part:
                refs.append(part)

        seen = set()
        deduped = []
        for ref in refs:
            if ref not in seen:
                seen.add(ref)
                deduped.append(ref)
        return deduped

    def _extract_manufacturer(self, additional_attributes: str) -> str:
        """
        Pulls a `manufacturer=X` pair out of the `additional_attributes`
        cell (Magento's convention for packing custom/EAV attributes as
        `key=value` pairs joined by `,`). Returns '' if not present.
        """
        if not additional_attributes:
            return ''
        for match in self._ATTR_PAIR_RE.finditer(additional_attributes):
            if match.group('key').strip().lower() == 'manufacturer':
                return match.group('value').strip()
        return ''

    def _parse_categories(self, categories_raw: str) -> List[int]:
        """
        `categories` packs one or more full paths (e.g. "Default
        Category/Men/Shirts") separated by `,`. Each `/`-separated
        segment of every path becomes its own parent-linked oc_category
        row (deduplicated across all products by full path), and the
        product is linked to EVERY listed leaf category (unlike the
        BigCommerce converter, Magento products commonly sit in more than
        one category at once).
        Returns the leaf category_id for each path.
        """
        if not categories_raw or not categories_raw.strip():
            return []

        leaf_ids = []
        for path_raw in categories_raw.split(','):
            path_raw = path_raw.strip()
            if not path_raw:
                continue
            path_parts = tuple(p.strip() for p in path_raw.split('/') if p.strip())
            if not path_parts:
                continue
            leaf_id = self._get_or_create_category_path(path_parts)
            leaf_ids.append(leaf_id)
        return leaf_ids

    def _get_or_create_category_path(self, path_parts: Tuple[str, ...]) -> int:
        """
        Walk a category path (e.g. ('Default Category', 'Men',
        'Shirts')) creating any missing ancestor categories along the
        way, linked via parent_id, and returns the leaf category's id.
        Full paths are cached so the same path reused by another product
        resolves to the same category rows instead of duplicating them.
        """
        if path_parts in self.category_path_map:
            return self.category_path_map[path_parts]

        parent_id = 0
        built_so_far: Tuple[str, ...] = ()
        category_id = None
        for segment_name in path_parts:
            built_so_far = built_so_far + (segment_name,)
            if built_so_far in self.category_path_map:
                category_id = self.category_path_map[built_so_far]
                parent_id = category_id
                continue

            category_id = self.current_category_id
            self.current_category_id += 1
            self.category_path_map[built_so_far] = category_id

            now = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            self.categories_out.append({
                'category_id': category_id,
                'image': '',
                'parent_id': parent_id,
                'top': '1' if parent_id == 0 else '0',
                'column': '1',
                'sort_order': Config.DEFAULT_SORT_ORDER,
                'status': '1',
                'date_added': now,
                'date_modified': now,
            })
            self.category_descriptions_out.append({
                'category_id': category_id,
                'language_id': Config.DEFAULT_LANGUAGE_ID,
                'name': segment_name[:255],
                'description': '',
                'meta_title': segment_name[:255],
                'meta_description': '',
                'meta_keyword': '',
            })
            parent_id = category_id

        return category_id

    def _get_or_create_manufacturer(self, brand_name: str) -> int:
        if not brand_name:
            return 0
        if brand_name in self.manufacturer_map:
            return self.manufacturer_map[brand_name]

        manufacturer_id = self.current_manufacturer_id
        self.current_manufacturer_id += 1
        self.manufacturer_map[brand_name] = manufacturer_id
        self.manufacturers_out.append({
            'manufacturer_id': manufacturer_id,
            'name': brand_name[:255],
            'image': '',
            'sort_order': Config.DEFAULT_SORT_ORDER,
        })
        return manufacturer_id


class CustomerConverter:
    """
    Converts Magento customers to OpenCart customer format.

    Targets a customer-grid report export: ONE ROW PER CUSTOMER with the
    address built directly into that same row (there is no separate
    addresses file to join against) --
    `ID, Name, Email, Group, Phone, ZIP, Country, State/Province,
    Customer Since, Web Site, Confirmed email, Account Created in,
    Billing Address, Shipping Address, Date of Birth, Tax VAT Number,
    Gender, Street Address, City, Fax, VAT Number, Company, Billing
    Firstname, Billing Lastname, Account Lock, Mailchimp, Approval
    Status`.

    Each customer gets exactly one oc_address row, built from `Street
    Address` / `City` / `State/Province` / `ZIP` / `Country` / `Company`
    (the already-broken-out fields) -- `Billing Address` / `Shipping
    Address` are the same address pre-flattened into one string and are
    only used as a fallback if `Street Address` is blank.

    `Name` is split into first/last as a fallback; `Billing Firstname`
    / `Billing Lastname` are preferred when present since they're already
    split. `Account Lock` ('Locked' / 'Unlocked') maps to the customer's
    enabled/disabled status. `Customer Since` is parsed via
    DataNormalizer.parse_magento_date (handles Magento admin-grid's own
    "Sep 30, 2019 09:28:47 AM" format).
    """

    def __init__(self, use_auto_increment=True, start_id=1, start_address_id=1):
        self.customer_id_map = {}      # email (lowercased) -> oc customer_id
        self.current_customer_id = start_id
        self.current_address_id = start_address_id
        self.use_auto_increment = use_auto_increment

        self.stats = {
            'total_customers': 0,
            'successful_conversions': 0,
            'failed_conversions': 0,
            'skipped_customers': 0
        }

        logger.info(f"CustomerConverter initialized: use_auto_increment={use_auto_increment}")

    def convert_customers(self, magento_customers: List[Dict]) -> Dict[str, List]:
        logger.info(f"Converting {len(magento_customers)} customers...")
        self.stats['total_customers'] = len(magento_customers)

        oc_customers = []
        oc_addresses = []

        for customer_data in magento_customers:
            try:
                oc_customer, customer_address = self._convert_single_customer(customer_data)
                if oc_customer:
                    oc_customers.append(oc_customer)
                    if customer_address:
                        oc_addresses.append(customer_address)
                    self.stats['successful_conversions'] += 1
                else:
                    self.stats['skipped_customers'] += 1
            except Exception as e:
                email = customer_data.get('Email', 'unknown')
                logger.error(f"Error converting customer {email}: {e}")
                self.stats['failed_conversions'] += 1
                continue

        logger.info(f"Customer conversion complete: {self.stats['successful_conversions']} successful, "
                   f"{self.stats['failed_conversions']} failed, {self.stats['skipped_customers']} skipped")

        return {'customers': oc_customers, 'addresses': oc_addresses}

    def _convert_single_customer(self, customer_data: Dict) -> Tuple[Optional[Dict], Optional[Dict]]:
        email = customer_data.get('Email', '').strip()
        if not email:
            logger.warning("Skipping customer with no email")
            return None, None

        name_first, name_last = self._split_name(customer_data.get('Name', ''))
        first_name = DataNormalizer.clean_title(customer_data.get('Billing Firstname', '') or name_first)
        last_name = DataNormalizer.clean_title(customer_data.get('Billing Lastname', '') or name_last)

        password_hash = DataNormalizer.generate_password_hash(email)

        lock_status = customer_data.get('Account Lock', '').strip().lower()
        status = 0 if lock_status == 'locked' else 1

        customer_id = self.current_customer_id
        created_at = DataNormalizer.parse_magento_date(customer_data.get('Customer Since', ''))

        oc_address = self._convert_address(customer_data, customer_id, first_name, last_name)
        address_id = oc_address['address_id'] if oc_address else 0

        phone = customer_data.get('Phone', '')

        oc_customer = {
            'customer_id': customer_id,
            'customer_group_id': Config.DEFAULT_CUSTOMER_GROUP_ID,
            'store_id': Config.DEFAULT_STORE_ID,
            'language_id': Config.DEFAULT_LANGUAGE_ID,
            'firstname': first_name[:32],
            'lastname': last_name[:32],
            'email': email[:96],
            'telephone': phone[:32] if phone else '',
            'fax': customer_data.get('Fax', '')[:32],
            'password': password_hash,
            'salt': '',
            'cart': '',
            'wishlist': '',
            'newsletter': 0,
            'address_id': address_id,
            'custom_field': '',
            'ip': '',
            'status': status,
            'safe': 0,
            'token': '',
            'code': '',
            'date_added': created_at
        }

        self.customer_id_map[email.lower()] = customer_id
        self.current_customer_id += 1

        return oc_customer, oc_address

    @staticmethod
    def _split_name(full_name: str) -> Tuple[str, str]:
        full_name = DataNormalizer.clean_title(full_name)
        if not full_name:
            return '', ''
        parts = full_name.split(' ', 1)
        return parts[0], parts[1] if len(parts) > 1 else ''

    def _convert_address(self, customer_data: Dict, customer_id: int,
                          fallback_first: str, fallback_last: str) -> Optional[Dict]:
        """
        Builds one oc_address row from a customer row's already-broken-out
        address fields (`Street Address`, `City`, `State/Province`,
        `ZIP`, `Country`, `Company`). `Street Address` may itself contain
        an embedded newline separating line 1 / line 2. Falls back to
        parsing `Billing Address` (a single flattened string) only if
        `Street Address` is blank. Returns None if there's no address
        data at all worth writing a row for.
        """
        street = customer_data.get('Street Address', '') or ''
        city = customer_data.get('City', '') or ''
        zone = customer_data.get('State/Province', '') or ''
        postcode = customer_data.get('ZIP', '') or ''
        country = customer_data.get('Country', '') or ''
        company = customer_data.get('Company', '') or ''

        if not any([street, city, zone, postcode, country]):
            return None

        if '\n' in street:
            address1, address2 = street.split('\n', 1)
        else:
            address1, address2 = street, ''

        address_id = self.current_address_id
        self.current_address_id += 1

        return {
            'address_id': address_id,
            'customer_id': customer_id,
            'firstname': fallback_first[:32],
            'lastname': fallback_last[:32],
            'company': company.strip()[:60],
            'address_1': DataNormalizer.clean_title(address1)[:128],
            'address_2': DataNormalizer.clean_title(address2)[:128] if address2 else '',
            'city': DataNormalizer.clean_title(city)[:128],
            'postcode': str(postcode).strip()[:10],
            'country': country.strip()[:128],
            'country_id': Config.DEFAULT_ADDRESS_COUNTRY_ID,
            'zone': zone.strip()[:128],
            'zone_id': Config.DEFAULT_ADDRESS_ZONE_ID,
            'custom_field': ''
        }


class OrderConverter:
    """
    Converts Magento orders to OpenCart order format.

    Targets Magento's own admin Sales > Orders grid "Export" button
    output -- the format most people actually have, since building line
    items into a CSV requires a custom report/extension Magento doesn't
    ship out of the box. That grid export is header-only (ONE ROW PER
    ORDER, NO LINE ITEMS AT ALL):
      ID, Purchase Point, Purchase Date, Bill-to Name, Ship-to Name,
      Grand Total (Base), Grand Total (Purchased), Status, Billing
      Address, Shipping Address, Shipping Information, Customer Email,
      Customer Group, Subtotal, Shipping and Handling, Customer Name,
      Payment Method, Total Refunded, Allocated sources, Pickup Location
      Code, Mailchimp Sync, Sales Staff, Braintree Transaction Source,
      Dispute State

    Because there's no line-item data in this export, no oc_order_product
    rows can be generated from it (there is no SKU/product/quantity
    information to draw from) -- only the order header and its totals
    (sub_total / shipping / total) are written. If you separately have a
    custom order-items export (some report/extension with an `Items`
    column: `SKU: x, Name: y, Qty: n, Price: p, Row Total: t` segments
    joined by `|`, matched back to an order by its `ID`/`Order #`), this
    converter will pick that up too and add oc_order_product rows for any
    order it can match -- but it will not fail or warn if that data
    simply isn't present, since the standard grid export never has it.

    `Billing Address` / `Shipping Address` are each a single
    comma-separated free-text string of VARIABLE length (Magento just
    joins whatever address fields exist, so some rows have 4 parts,
    others up to 8, e.g. when a company name or a second street line adds
    extra commas). This is parsed generically: last part = postcode,
    second-last = region, first part = address line 1, and everything in
    between is joined into the city -- see `_parse_address`. There is no
    separate country column in this export.

    If your export's headers differ from any of this, either rename your
    CSV's header row to match, or adjust the `.get(...)` calls below.
    """

    # Matches one "SKU: ..., Name: ..., Qty: ..., Price: ..., Row Total: ..." segment,
    # for the OPTIONAL custom-report `Items` column (see class docstring --
    # the standard Magento order-grid export never has this column).
    _LINE_ITEM_RE = re.compile(
        r'SKU:\s*(?P<sku>.*?),\s*'
        r'Name:\s*(?P<name>.*?),\s*'
        r'Qty:\s*(?P<qty>.*?),\s*'
        r'Price:\s*(?P<price>.*?),\s*'
        r'Row Total:\s*(?P<row_total>[^|]*)'
    )

    def __init__(self, customer_id_map: Dict = None,
                 sku_to_product_id: Dict = None, sku_to_price: Dict = None,
                 sku_to_option_resolution: Dict = None,
                 start_ids: Dict = None):
        self.customer_id_map = customer_id_map or {}          # email -> oc customer_id
        self.sku_to_product_id = sku_to_product_id or {}
        self.sku_to_price = sku_to_price or {}
        self.sku_to_option_resolution = sku_to_option_resolution or {}
        start_ids = start_ids or {}
        self.current_order_id = start_ids.get('order_id', 1)
        self.current_order_product_id = start_ids.get('order_product_id', 1)
        self.current_order_total_id = start_ids.get('order_total_id', 1)
        self.current_order_history_id = start_ids.get('order_history_id', 1)
        self.current_order_option_id = start_ids.get('order_option_id', 1)
        self.statuses_used: set = set()
        self.has_items_column = False

    def convert_orders(self, magento_orders: List[Dict]) -> Dict:
        logger.info(f"Converting {len(magento_orders)} orders...")

        # The standard Magento order-grid export has no `Items` column at
        # all (see class docstring) -- check once up front so we log a
        # single, accurate message instead of one spurious warning per
        # order when that column simply isn't part of this export.
        self.has_items_column = any('Items' in row for row in magento_orders)
        if not self.has_items_column:
            logger.info(
                "No 'Items' column found in the orders file -- this looks like Magento's "
                "standard admin order-grid export, which never includes line items. Order "
                "headers and totals will still be converted, but no oc_order_product rows "
                "can be generated without a line-item source (see OrderConverter's docstring)."
            )

        result = {
            'orders': [],
            'order_products': [],
            'order_totals': [],
            'order_history': [],
            'order_options': []
        }

        for order_data in magento_orders:
            try:
                self._convert_single_order(order_data, result)
            except Exception as e:
                logger.error(f"Error converting order {order_data.get('ID', 'unknown')}: {e}")
                continue

        return result

    def _resolve_customer_id(self, email: str) -> int:
        return self.customer_id_map.get(email, 0)

    @staticmethod
    def _parse_address(address_raw: str) -> Dict[str, str]:
        """
        Splits Magento's flattened, comma-joined address string into
        parts. Magento just joins whatever address fields exist for that
        order, so the number of parts VARIES row to row (a company name
        or a second street line adds extra commas) -- there's no fixed
        6-field layout to rely on, and no separate country column at all
        in this export. Convention used here: the LAST part is the
        postcode, the SECOND-TO-LAST is the region/state, the FIRST part
        is address line 1, and everything in between becomes the city.
        """
        parts = [p.strip() for p in (address_raw or '').split(',') if p.strip() != '' or True]
        parts = [p for p in parts if p != ''] or ['']
        n = len(parts)

        if n == 1:
            return {'address_1': parts[0], 'address_2': '', 'city': '', 'region': '', 'postcode': '', 'country': ''}
        if n == 2:
            return {'address_1': parts[0], 'address_2': '', 'city': '', 'region': '', 'postcode': parts[1], 'country': ''}
        if n == 3:
            return {'address_1': parts[0], 'address_2': '', 'city': parts[1], 'region': '', 'postcode': parts[2], 'country': ''}

        address_1 = parts[0]
        postcode = parts[-1]
        region = parts[-2]
        city = ', '.join(parts[1:-2])
        return {'address_1': address_1, 'address_2': '', 'city': city, 'region': region, 'postcode': postcode, 'country': ''}

    @staticmethod
    def _split_name(full_name: str) -> Tuple[str, str]:
        full_name = (full_name or '').strip()
        if not full_name:
            return '', ''
        parts = full_name.split(' ', 1)
        return parts[0], parts[1] if len(parts) > 1 else ''

    def _convert_single_order(self, order_data: Dict, result: Dict):
        order_id = self.current_order_id
        self.current_order_id += 1

        order_number = order_data.get('ID') or order_data.get('Order #') or f'Order-{order_id}'
        email = order_data.get('Customer Email', '').strip().lower()
        customer_id = self._resolve_customer_id(email)

        subtotal = DataNormalizer.parse_price(order_data.get('Subtotal', '0'))
        shipping = DataNormalizer.parse_price(order_data.get('Shipping and Handling', '0'))
        tax = DataNormalizer.parse_price(order_data.get('Tax Amount', '0'))
        discount = DataNormalizer.parse_price(order_data.get('Discount Amount', '0'))
        total = DataNormalizer.parse_price(
            order_data.get('Grand Total') or order_data.get('Grand Total (Base)')
            or order_data.get('Grand Total (Purchased)') or '0')

        billing_first, billing_last = self._split_name(
            order_data.get('Bill-to Name', '') or order_data.get('Customer Name', ''))
        shipping_first, shipping_last = self._split_name(
            order_data.get('Ship-to Name', '') or order_data.get('Bill-to Name', '')
            or order_data.get('Customer Name', ''))
        phone = order_data.get('Telephone', '')

        billing_addr = self._parse_address(order_data.get('Billing Address', ''))
        shipping_addr = self._parse_address(order_data.get('Shipping Address', '') or order_data.get('Billing Address', ''))

        order_status = self._get_order_status(order_data)
        self.statuses_used.add(order_status)
        created_at = DataNormalizer.parse_magento_date(order_data.get('Purchase Date', ''))

        oc_order = {
            'order_id': order_id,
            'invoice_no': '0',
            'invoice_prefix': 'INV-',
            'store_id': Config.DEFAULT_STORE_ID,
            'store_name': (order_data.get('Purchase Point', '') or 'Default Store').split('\t')[0].strip(),
            'store_url': '',
            'customer_id': customer_id,
            'customer_group_id': Config.DEFAULT_CUSTOMER_GROUP_ID,
            'firstname': billing_first[:32],
            'lastname': billing_last[:32],
            'email': email[:96],
            'telephone': phone[:32] if phone else '',
            'fax': '',
            'custom_field': '',
            'payment_firstname': billing_first[:32],
            'payment_lastname': billing_last[:32],
            'payment_company': '',
            'payment_address_1': billing_addr['address_1'][:128],
            'payment_address_2': billing_addr['address_2'][:128],
            'payment_city': billing_addr['city'][:128],
            'payment_postcode': billing_addr['postcode'][:10],
            'payment_country': billing_addr['country'][:128],
            'payment_country_id': '0',
            'payment_zone': billing_addr['region'][:128],
            'payment_zone_id': '0',
            'payment_address_format': '',
            'payment_custom_field': '',
            'payment_method': order_data.get('Payment Method', '')[:128],
            'payment_code': '',
            'shipping_firstname': shipping_first[:32],
            'shipping_lastname': shipping_last[:32],
            'shipping_company': '',
            'shipping_address_1': shipping_addr['address_1'][:128],
            'shipping_address_2': shipping_addr['address_2'][:128],
            'shipping_city': shipping_addr['city'][:128],
            'shipping_postcode': shipping_addr['postcode'][:10],
            'shipping_country': shipping_addr['country'][:128],
            'shipping_country_id': '0',
            'shipping_zone': shipping_addr['region'][:128],
            'shipping_zone_id': '0',
            'shipping_address_format': '',
            'shipping_custom_field': '',
            'shipping_method': (order_data.get('Shipping Method', '') or order_data.get('Shipping Information', ''))[:128],
            'shipping_code': '',
            'comment': '',
            'total': f"{total:.2f}",
            'order_status_id': order_status,
            'affiliate_id': '0',
            'commission': '0.0000',
            'marketing_id': '0',
            'tracking': '',
            'language_id': Config.DEFAULT_LANGUAGE_ID,
            'language_code': 'en',
            'currency_id': '0',
            'currency_code': (order_data.get('Order Currency', '') or 'USD')[:3],
            'currency_value': '1.0000',
            'ip': '',
            'forwarded_ip': '',
            'user_agent': '',
            'accept_language': '',
            'date_added': created_at,
            'date_modified': datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        }
        result['orders'].append(oc_order)

        self._process_order_products(order_data, order_id, result)
        self._process_order_totals(order_data, order_id, subtotal, shipping, tax, discount, total, result)

        if order_status:
            order_history = {
                'order_history_id': self.current_order_history_id,
                'order_id': order_id,
                'order_status_id': order_status,
                'notify': '0',
                'comment': f'Order imported from Magento: {order_number}',
                'date_added': created_at
            }
            result['order_history'].append(order_history)
            self.current_order_history_id += 1

    def _get_order_status(self, order_data: Dict) -> int:
        """
        Magento's `Status` column typically holds values like "pending",
        "processing", "complete", "closed", "canceled", "holded",
        "payment_review".
        """
        status = order_data.get('Status', '').strip().lower()

        if 'cancel' in status:
            return 10
        elif 'closed' in status or 'refund' in status:
            return 11
        elif status in ('complete', 'shipped'):
            return 3
        elif 'processing' in status or 'partial' in status:
            return 12
        elif 'pending' in status or 'review' in status or 'hold' in status or not status:
            return 1
        else:
            return 1

    def _process_order_products(self, order_data: Dict, order_id: int, result: Dict):
        # The standard Magento order-grid export has no `Items` column at
        # all -- that's expected and NOT worth a warning (see class
        # docstring / the one-time notice logged in convert_orders). Only
        # warn if the column is actually present but failed to parse.
        if not self.has_items_column:
            return

        items_raw = order_data.get('Items', '')
        matches = list(self._LINE_ITEM_RE.finditer(items_raw))

        if not matches:
            logger.warning(f"Order {order_data.get('ID', order_data.get('Order #', '?'))}: "
                           f"'Items' column present but no parseable line items found in it")
            return

        for match in matches:
            sku = match.group('sku').strip()
            quantity = DataNormalizer.parse_int(match.group('qty'), default=1) or 1
            unit_price = DataNormalizer.parse_price(match.group('price'))
            row_total = DataNormalizer.parse_price(match.group('row_total'))
            name = match.group('name').strip()

            if unit_price <= 0 and quantity > 0 and row_total > 0:
                unit_price = row_total / quantity
            if unit_price <= 0:
                unit_price = self.sku_to_price.get(sku, 0.0)

            line_total = row_total if row_total > 0 else unit_price * quantity
            product_id = self.sku_to_product_id.get(sku, 0)
            product_name = name or sku or 'Product'

            order_product_id = self.current_order_product_id
            self.current_order_product_id += 1

            order_product = {
                'order_product_id': order_product_id,
                'order_id': order_id,
                'product_id': product_id,
                'master_id': product_id,
                'name': product_name[:255],
                'model': sku,
                'quantity': quantity,
                'price': f"{unit_price:.2f}",
                'total': f"{line_total:.2f}",
                'tax': '0.0000',
                'reward': '0'
            }
            result['order_products'].append(order_product)

            # Kept for interface-compatibility with the ProductConverter;
            # configurable-product option mapping isn't supported by this
            # converter, so sku_to_option_resolution is always empty and
            # this loop never actually runs.
            resolutions = self.sku_to_option_resolution.get(sku, [])
            for opt_name, opt_value, product_option_id, product_option_value_id in resolutions:
                result['order_options'].append({
                    'order_option_id': self.current_order_option_id,
                    'order_id': order_id,
                    'order_product_id': order_product_id,
                    'product_option_id': product_option_id,
                    'product_option_value_id': product_option_value_id,
                    'name': opt_name[:128],
                    'value': opt_value[:255],
                    'type': 'select'
                })
                self.current_order_option_id += 1

    def _process_order_totals(self, order_data: Dict, order_id: int, subtotal: float, shipping: float,
                               tax: float, discount: float, total: float, result: Dict):
        sort_order = 0

        if subtotal > 0:
            result['order_totals'].append({
                'order_total_id': self.current_order_total_id,
                'order_id': order_id,
                'extension': 'total',
                'code': 'sub_total',
                'title': 'Sub-Total',
                'value': f"{subtotal:.2f}",
                'sort_order': sort_order
            })
            sort_order += 10
            self.current_order_total_id += 1

        if shipping > 0:
            result['order_totals'].append({
                'order_total_id': self.current_order_total_id,
                'order_id': order_id,
                'extension': 'shipping',
                'code': 'shipping',
                'title': 'Shipping',
                'value': f"{shipping:.2f}",
                'sort_order': sort_order
            })
            sort_order += 10
            self.current_order_total_id += 1

        if discount > 0:
            result['order_totals'].append({
                'order_total_id': self.current_order_total_id,
                'order_id': order_id,
                'extension': 'total',
                'code': 'discount',
                'title': 'Discount',
                'value': f"{-discount:.2f}",
                'sort_order': sort_order
            })
            sort_order += 10
            self.current_order_total_id += 1

        if tax > 0:
            result['order_totals'].append({
                'order_total_id': self.current_order_total_id,
                'order_id': order_id,
                'extension': 'total',
                'code': 'tax',
                'title': 'Tax',
                'value': f"{tax:.2f}",
                'sort_order': sort_order
            })
            sort_order += 10
            self.current_order_total_id += 1

        result['order_totals'].append({
            'order_total_id': self.current_order_total_id,
            'order_id': order_id,
            'extension': 'total',
            'code': 'total',
            'title': 'Total',
            'value': f"{total:.2f}",
            'sort_order': sort_order + 10
        })
        self.current_order_total_id += 1


class MagentoToOpenCartConverter:
    """Main converter class that orchestrates the entire conversion process."""

    def __init__(self, start_ids: Dict[str, int] = None):
        start_ids = start_ids or {}
        self.csv_reader = CSVReader()
        self.csv_writer = CSVWriter()
        self.start_ids = start_ids
        self.image_downloader = ImageDownloader(Config.OUTPUT_DIR, Config.MAGENTO_MEDIA_BASE_URL)

        self.product_converter = ProductConverter(
            start_id=start_ids.get('product_id', 1000),
            use_auto_increment=True,
            start_category_id=start_ids.get('category_id', 1000),
            start_manufacturer_id=start_ids.get('manufacturer_id', 1000),
            start_option_id=start_ids.get('option_id', 1000),
            start_option_value_id=start_ids.get('option_value_id', 1000),
            image_downloader=self.image_downloader,
        )
        self.customer_converter = CustomerConverter(
            use_auto_increment=True,
            start_id=start_ids.get('customer_id', 1000),
            start_address_id=start_ids.get('address_id', 1000)
        )

    def run(self):
        logger.info("=" * 60)
        logger.info("Magento -> OpenCart CSV Converter")
        logger.info("=" * 60)

        try:
            detected_files = self._detect_input_files()
            products_data = self._read_input_file('product', detected_files)
            customers_data = self._read_input_file('customer', detected_files)
            orders_data = self._read_input_file('order', detected_files)

            if not products_data:
                logger.warning("No product data found. Exiting.")
                return

            os.makedirs(Config.OUTPUT_DIR, exist_ok=True)

            logger.info("Starting product conversion...")
            product_result = self.product_converter.convert_products(products_data)
            self._write_product_outputs(product_result)

            logger.info("Starting customer conversion...")
            customer_result = self.customer_converter.convert_customers(customers_data)
            oc_customers = customer_result['customers']
            oc_addresses = customer_result['addresses']

            customer_map = dict(self.customer_converter.customer_id_map)  # email -> customer_id

            if oc_customers:
                self.csv_writer.write_csv(
                    os.path.join(Config.OUTPUT_DIR, 'oc_customer.csv'),
                    ['customer_id', 'customer_group_id', 'store_id', 'language_id', 'firstname',
                     'lastname', 'email', 'telephone', 'fax', 'password', 'salt', 'cart', 'wishlist',
                     'newsletter', 'address_id', 'custom_field', 'ip', 'status', 'safe', 'token',
                     'code', 'date_added'],
                    oc_customers,
                    use_auto_increment=True,
                    id_field='customer_id'
                )

            if oc_addresses:
                self.csv_writer.write_csv(
                    os.path.join(Config.OUTPUT_DIR, 'oc_address.csv'),
                    ['address_id', 'customer_id', 'firstname', 'lastname', 'company', 'address_1',
                     'address_2', 'city', 'postcode', 'country_id', 'zone_id',
                     'custom_field'],
                    oc_addresses,
                    use_auto_increment=True,
                    id_field='address_id'
                )

            if orders_data:
                logger.info("Starting order conversion...")
                order_start_ids = {
                    'order_id': self.start_ids.get('order_id', 1000),
                    'order_product_id': self.start_ids.get('order_product_id', 1000),
                    'order_total_id': self.start_ids.get('order_total_id', 1000),
                    'order_history_id': self.start_ids.get('order_history_id', 1000),
                    'order_option_id': self.start_ids.get('order_option_id', 1000)
                }
                order_converter = OrderConverter(
                    start_ids=order_start_ids,
                    customer_id_map=customer_map,
                    sku_to_product_id=self.product_converter.sku_to_product_id,
                    sku_to_price=self.product_converter.sku_to_price,
                    sku_to_option_resolution=self.product_converter.sku_to_option_resolution,
                )
                order_result = order_converter.convert_orders(orders_data)
                self._write_order_outputs(order_result)
            else:
                logger.info("No orders to convert.")
                order_result = {'orders': [], 'order_products': []}

            self._write_extension_outputs(product_result, oc_customers, oc_addresses, order_result)

            logger.info("=" * 60)
            logger.info("Conversion completed successfully!")
            logger.info(f"Output directory: {os.path.abspath(Config.OUTPUT_DIR)}")
            logger.info(f"Images downloaded: {self.image_downloader.downloaded_count}, "
                        f"failed: {len(self.image_downloader.failed_urls)}")
            if self.image_downloader.downloaded_count:
                images_path = os.path.abspath(os.path.join(Config.OUTPUT_DIR, "images", "catalog", "magento"))
                logger.info(f"IMPORTANT: upload the contents of {images_path}")
                logger.info(f"           into your live OpenCart's image/catalog/magento/ folder")
                logger.info(f"           (via FTP or your hosting file manager) so the image paths")
                logger.info(f"           written into oc_product.csv / oc_product_image.csv resolve.")
            logger.info("=" * 60)

        except Exception as e:
            logger.error(f"Fatal error during conversion: {e}")
            raise

    # Header keywords used to classify an unknown CSV's file type. A file is
    # scored against each type by counting how many of that type's marker
    # columns are present in its header row; the type with the highest score
    # wins (ties/zero-matches are logged as unclassified and skipped).
    _TYPE_MARKER_COLUMNS = {
        'product': ['sku', 'product_type', 'categories', 'additional_images', 'price',
                    'is_in_stock', 'qty', 'additional_attributes'],
        'customer': ['ID', 'Name', 'Email', 'Group', 'Street Address', 'Billing Address',
                     'Customer Since', 'Account Lock', 'Billing Firstname', 'Billing Lastname'],
        'order': ['Order #', 'Customer Email', 'Grand Total', 'Bill-to Name', 'Ship-to Name',
                  'Items', 'Purchase Date'],
    }

    def _detect_input_files(self) -> Dict[str, str]:
        """
        Scan every *.csv in INPUT_DIR and classify each as 'product',
        'customer', or 'order' by matching its header row against the
        marker columns for each type. Filenames don't matter -- this
        lets the user drop in exports with any name.
        """
        detected: Dict[str, str] = {}
        scores_log = []

        if not os.path.isdir(Config.INPUT_DIR):
            logger.warning(f"Input directory not found: {Config.INPUT_DIR}")
            return detected

        csv_paths = sorted(Path(Config.INPUT_DIR).glob('*.csv'))
        if not csv_paths:
            logger.warning(f"No CSV files found in {Config.INPUT_DIR}/")
            return detected

        for csv_path in csv_paths:
            try:
                with open(csv_path, 'r', encoding='utf-8-sig', errors='ignore') as f:
                    reader = csv.reader(f)
                    header = next(reader, [])
                header_set = {h.strip() for h in header}
            except Exception as e:
                logger.warning(f"Could not read header of {csv_path}: {e}")
                continue

            best_type, best_score = None, 0
            row_scores = {}
            for file_type, markers in self._TYPE_MARKER_COLUMNS.items():
                score = sum(1 for m in markers if m in header_set)
                row_scores[file_type] = score
                if score > best_score:
                    best_type, best_score = file_type, score

            scores_log.append(f"{csv_path.name}: {row_scores} -> {best_type or 'UNRECOGNIZED'}")

            if best_score == 0:
                logger.warning(f"Could not classify {csv_path.name} (no matching columns); skipping it.")
                continue

            if best_type in detected:
                logger.warning(
                    f"Both {detected[best_type]} and {csv_path.name} look like '{best_type}' files; "
                    f"keeping {detected[best_type]} and ignoring {csv_path.name}. "
                    f"Rename/remove one if this is wrong."
                )
                continue

            detected[best_type] = str(csv_path)

        for line in scores_log:
            logger.info(f"File detection: {line}")

        for file_type in ('product', 'customer', 'order'):
            if file_type not in detected:
                logger.warning(f"No {file_type} file detected in {Config.INPUT_DIR}/")

        return detected

    def _read_input_file(self, file_type: str, detected_files: Dict[str, str]) -> List[Dict]:
        file_path = detected_files.get(file_type)

        if not file_path:
            return []

        logger.info(f"Reading {file_type} data from: {file_path}")
        return self.csv_reader.read_csv(file_path)

    def _write_product_outputs(self, product_result: Dict):
        if self.product_converter.categories_out:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_category.csv'),
                ['category_id', 'image', 'parent_id', 'top', 'column', 'sort_order',
                 'status', 'date_added', 'date_modified'],
                self.product_converter.categories_out,
                use_auto_increment=True,
                id_field='category_id'
            )

        if self.product_converter.category_descriptions_out:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_category_description.csv'),
                ['category_id', 'language_id', 'name', 'description', 'meta_title',
                 'meta_description', 'meta_keyword'],
                self.product_converter.category_descriptions_out
            )

        if self.product_converter.manufacturers_out:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_manufacturer.csv'),
                ['manufacturer_id', 'name', 'image', 'sort_order'],
                self.product_converter.manufacturers_out,
                use_auto_increment=True,
                id_field='manufacturer_id'
            )

        self.csv_writer.write_csv(
            os.path.join(Config.OUTPUT_DIR, 'oc_product.csv'),
            ['product_id', 'model', 'sku', 'upc', 'ean', 'jan', 'isbn', 'mpn',
             'location', 'quantity', 'stock_status_id', 'image',
             'manufacturer_id', 'shipping', 'price', 'points', 'tax_class_id', 'date_available',
             'weight', 'weight_class_id', 'length', 'width', 'height', 'length_class_id',
             'subtract', 'minimum', 'sort_order', 'status', 'viewed', 'date_added', 'date_modified'],
            product_result['products'],
            use_auto_increment=True,
            id_field='product_id'
        )

        if product_result['product_descriptions']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_product_description.csv'),
                ['product_id', 'language_id', 'name', 'description', 'tag', 'meta_title', 'meta_description', 'meta_keyword'],
                product_result['product_descriptions']
            )

        if product_result['product_images']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_product_image.csv'),
                ['product_image_id', 'product_id', 'image', 'sort_order'],
                product_result['product_images']
            )

        if product_result['product_to_category']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_product_to_category.csv'),
                ['product_id', 'category_id'],
                product_result['product_to_category']
            )

        if product_result['product_options']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_product_option.csv'),
                ['product_option_id', 'product_id', 'option_id', 'value', 'required'],
                product_result['product_options']
            )

        if product_result['product_option_values']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_product_option_value.csv'),
                ['product_option_value_id', 'product_option_id', 'product_id', 'option_id',
                 'option_value_id', 'quantity', 'subtract', 'price', 'price_prefix',
                 'points', 'points_prefix', 'weight', 'weight_prefix'],
                product_result['product_option_values']
            )

    def _write_order_outputs(self, order_result: Dict):
        if order_result['orders']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_order.csv'),
                ['order_id', 'invoice_no', 'invoice_prefix',
                 'store_id', 'store_name', 'store_url', 'customer_id', 'customer_group_id',
                 'firstname', 'lastname', 'email', 'telephone', 'fax', 'custom_field',
                 'payment_firstname', 'payment_lastname', 'payment_company',
                 'payment_address_1', 'payment_address_2', 'payment_city', 'payment_postcode',
                 'payment_country', 'payment_country_id', 'payment_zone', 'payment_zone_id',
                 'payment_address_format', 'payment_custom_field', 'payment_method', 'payment_code',
                 'shipping_firstname', 'shipping_lastname', 'shipping_company',
                 'shipping_address_1', 'shipping_address_2', 'shipping_city', 'shipping_postcode',
                 'shipping_country', 'shipping_country_id', 'shipping_zone', 'shipping_zone_id',
                 'shipping_address_format', 'shipping_custom_field', 'shipping_method', 'shipping_code',
                 'comment', 'total', 'order_status_id', 'affiliate_id', 'commission',
                 'marketing_id', 'tracking', 'language_id', 'currency_id',
                 'currency_code', 'currency_value', 'ip', 'forwarded_ip', 'user_agent',
                 'accept_language', 'date_added', 'date_modified'],
                order_result['orders']
            )

        if order_result['order_products']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_order_product.csv'),
                ['order_product_id', 'order_id', 'product_id', 'name', 'model',
                 'quantity', 'price', 'total', 'tax', 'reward'],
                order_result['order_products']
            )

        if order_result['order_totals']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_order_total.csv'),
                ['order_total_id', 'order_id', 'code', 'title', 'value', 'sort_order'],
                order_result['order_totals']
            )

        if order_result['order_history']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_order_history.csv'),
                ['order_history_id', 'order_id', 'order_status_id', 'notify', 'comment', 'date_added'],
                order_result['order_history']
            )

        if order_result['order_options']:
            self.csv_writer.write_csv(
                os.path.join(Config.OUTPUT_DIR, 'oc_order_option.csv'),
                ['order_option_id', 'order_id', 'order_product_id', 'product_option_id',
                 'product_option_value_id', 'name', 'value', 'type'],
                order_result['order_options']
            )

    def _category_full_path(self, category_id: int) -> str:
        """
        Walk oc_category's parent_id chain to build a readable 'Parent >
        Child' path for one category_id, using the rows already collected
        in ProductConverter (categories_out / category_descriptions_out).
        """
        id_to_name = {c['category_id']: c['name'] for c in self.product_converter.category_descriptions_out}
        id_to_parent = {c['category_id']: c['parent_id'] for c in self.product_converter.categories_out}

        names = []
        current = category_id
        seen = set()
        while current and current != 0 and current not in seen:
            seen.add(current)
            name = id_to_name.get(current)
            if not name:
                break
            names.append(name)
            current = id_to_parent.get(current, 0)

        return ' > '.join(reversed(names))

    def _write_extension_outputs(self, product_result: Dict, oc_customers: List[Dict],
                                  oc_addresses: List[Dict], order_result: Dict):
        """
        Writes a second, separate output_for_extension/ folder containing
        simplified, human-readable CSVs (opencart_products.csv,
        opencart_orders.csv, opencart_customers.csv). These are NOT meant
        for direct MySQL import (that's what the oc_*.csv files in
        output/ are for) -- they use readable names instead of internal
        IDs (category/manufacturer names instead of category_id/
        manufacturer_id, full customer names instead of address_id, etc.)
        so they can be fed into a paid/third-party OpenCart product-import
        extension, or used for reporting/spot-checking outside a database.
        """
        os.makedirs(Config.EXTENSION_OUTPUT_DIR, exist_ok=True)

        # --- opencart_products.csv ---
        descriptions_by_id = {d['product_id']: d for d in product_result['product_descriptions']}
        categories_by_product = defaultdict(list)
        for link in product_result['product_to_category']:
            categories_by_product[link['product_id']].append(link['category_id'])
        images_by_product = defaultdict(list)
        for img in product_result['product_images']:
            images_by_product[img['product_id']].append(img['image'])
        manufacturer_id_to_name = {v: k for k, v in self.product_converter.manufacturer_map.items()}

        product_rows = []
        for prod in product_result['products']:
            pid = prod['product_id']
            desc = descriptions_by_id.get(pid, {})
            category_names = [self._category_full_path(cid) for cid in categories_by_product.get(pid, [])]
            images = images_by_product.get(pid) or ([prod['image']] if prod['image'] else [])

            product_rows.append({
                'Product Name': desc.get('name', ''),
                'SKU': prod.get('sku', ''),
                'Model': prod.get('model', ''),
                'Price': prod['price'],
                'Quantity': prod['quantity'],
                'Status': 'Enabled' if str(prod['status']) == '1' else 'Disabled',
                'Manufacturer': manufacturer_id_to_name.get(prod.get('manufacturer_id'), ''),
                'Categories': ' | '.join(c for c in category_names if c),
                'Weight': prod['weight'],
                'Image': images[0] if images else '',
                'Additional Images': ' | '.join(images[1:]),
                'Description': desc.get('description', ''),
                'Meta Title': desc.get('meta_title', ''),
                'Meta Keyword': desc.get('meta_keyword', ''),
                'Meta Description': desc.get('meta_description', ''),
                'Date Added': prod['date_added'],
            })

        if product_rows:
            self.csv_writer.write_csv(
                os.path.join(Config.EXTENSION_OUTPUT_DIR, 'opencart_products.csv'),
                ['Product Name', 'SKU', 'Model', 'Price', 'Quantity', 'Status', 'Manufacturer',
                 'Categories', 'Weight', 'Image', 'Additional Images', 'Description', 'Meta Title',
                 'Meta Keyword', 'Meta Description', 'Date Added'],
                product_rows
            )

        # --- opencart_customers.csv ---
        addresses_by_customer = defaultdict(list)
        for addr in oc_addresses:
            addresses_by_customer[addr['customer_id']].append(addr)

        customer_rows = []
        for cust in oc_customers:
            cid = cust['customer_id']
            primary_address = None
            for addr in addresses_by_customer.get(cid, []):
                if addr['address_id'] == cust.get('address_id'):
                    primary_address = addr
                    break
            if not primary_address and addresses_by_customer.get(cid):
                primary_address = addresses_by_customer[cid][0]
            primary_address = primary_address or {}

            customer_rows.append({
                'First Name': cust['firstname'],
                'Last Name': cust['lastname'],
                'Email': cust['email'],
                'Telephone': cust['telephone'],
                'Company': primary_address.get('company', ''),
                'Address 1': primary_address.get('address_1', ''),
                'Address 2': primary_address.get('address_2', ''),
                'City': primary_address.get('city', ''),
                'State/Zone': primary_address.get('zone', ''),
                'Postcode': primary_address.get('postcode', ''),
                'Country': primary_address.get('country', ''),
                'Newsletter': 'Yes' if str(cust['newsletter']) == '1' else 'No',
                'Status': 'Enabled' if str(cust['status']) == '1' else 'Disabled',
                'Date Added': cust['date_added'],
            })

        if customer_rows:
            self.csv_writer.write_csv(
                os.path.join(Config.EXTENSION_OUTPUT_DIR, 'opencart_customers.csv'),
                ['First Name', 'Last Name', 'Email', 'Telephone', 'Company', 'Address 1',
                 'Address 2', 'City', 'State/Zone', 'Postcode', 'Country', 'Newsletter',
                 'Status', 'Date Added'],
                customer_rows
            )

        # --- opencart_orders.csv ---
        products_by_order = defaultdict(list)
        for op in order_result.get('order_products', []):
            products_by_order[op['order_id']].append(op)

        order_rows = []
        for order in order_result.get('orders', []):
            oid = order['order_id']
            line_items = products_by_order.get(oid, [])
            products_summary = ' | '.join(
                f"{op['model'] or op['name']} x{op['quantity']} @ {op['price']}"
                for op in line_items
            )

            order_rows.append({
                'Order ID': oid,
                'Customer Name': f"{order['firstname']} {order['lastname']}".strip(),
                'Email': order['email'],
                'Telephone': order['telephone'],
                'Status': Config.ORDER_STATUS_NAMES.get(order['order_status_id'], str(order['order_status_id'])),
                'Products': products_summary,
                'Total': order['total'],
                'Payment Method': order['payment_method'],
                'Shipping Method': order['shipping_method'],
                'Shipping Address': ', '.join(filter(None, [
                    order['shipping_address_1'], order['shipping_city'],
                    order['shipping_zone'], order['shipping_postcode'], order['shipping_country']
                ])),
                'Date Added': order['date_added'],
            })

        if order_rows:
            self.csv_writer.write_csv(
                os.path.join(Config.EXTENSION_OUTPUT_DIR, 'opencart_orders.csv'),
                ['Order ID', 'Customer Name', 'Email', 'Telephone', 'Status', 'Products', 'Total',
                 'Payment Method', 'Shipping Method', 'Shipping Address', 'Date Added'],
                order_rows
            )

        if product_rows or customer_rows or order_rows:
            logger.info(f"Extension-compatible CSVs written to: {os.path.abspath(Config.EXTENSION_OUTPUT_DIR)}")


def prompt_start_id(label: str, default: int = 1000) -> int:
    """
    Ask the user for a starting ID for one OpenCart table. Pressing Enter
    (or piping empty/no input, e.g. when run non-interactively) falls back
    to `default` (1000) instead of blocking or crashing.
    """
    try:
        raw = input(f"  {label} [default {default}]: ").strip()
    except EOFError:
        raw = ''

    if not raw:
        return default

    try:
        value = int(raw)
        if value < 0:
            print(f"  -> Negative value not allowed, using default {default}.")
            return default
        return value
    except ValueError:
        print(f"  -> Not a valid number, using default {default}.")
        return default


# (table key, human-readable prompt label) -- order shown matches the order
# these IDs are actually consumed in when writing the output CSVs.
START_ID_PROMPTS = [
    ('product_id', 'oc_product (product_id)'),
    ('category_id', 'oc_category (category_id)'),
    ('manufacturer_id', 'oc_manufacturer (manufacturer_id)'),
    ('option_id', 'oc_product_option (option_id)'),
    ('option_value_id', 'oc_product_option_value (option_value_id)'),
    ('customer_id', 'oc_customer (customer_id)'),
    ('address_id', 'oc_address (address_id)'),
    ('order_id', 'oc_order (order_id)'),
    ('order_product_id', 'oc_order_product (order_product_id)'),
    ('order_total_id', 'oc_order_total (order_total_id)'),
    ('order_history_id', 'oc_order_history (order_history_id)'),
    ('order_option_id', 'oc_order_option (order_option_id)'),
]


def collect_start_ids() -> Dict[str, int]:
    print("Enter the starting ID for each table (press Enter to use the default 1000).")
    print("This matters when importing into an OpenCart database that already has data,")
    print("so the new rows don't collide with existing primary keys.\n")

    start_ids = {}
    for key, label in START_ID_PROMPTS:
        start_ids[key] = prompt_start_id(label)
    print()
    return start_ids


def main():
    try:
        if sys.version_info < (3, 8):
            print("Error: Python 3.8 or higher is required.")
            sys.exit(1)

        os.makedirs(Config.INPUT_DIR, exist_ok=True)

        print("=" * 60)
        print("Magento -> OpenCart CSV Converter")
        print("=" * 60)
        print(f"\nReading Magento export CSVs (products, customers, orders) from:")
        print(f"  {os.path.abspath(Config.INPUT_DIR)}/")
        print(f"\nFilenames don't matter -- each CSV is auto-detected by its column")
        print(f"headers (product / customer / order).\n")

        start_ids = collect_start_ids()

        converter = MagentoToOpenCartConverter(start_ids=start_ids)
        converter.run()

    except KeyboardInterrupt:
        print("\n\nOperation interrupted by user.")
        sys.exit(1)
    except Exception as e:
        print(f"\nFatal error: {e}")
        logger.error(f"Fatal error: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()