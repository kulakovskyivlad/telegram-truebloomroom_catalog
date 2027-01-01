import os
import re
import json
import asyncio
import threading
import io
import secrets
import time
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit, urlunsplit

import gspread
from google.oauth2.service_account import Credentials
from google.auth.transport.requests import AuthorizedSession
from flask import Flask, request, jsonify

from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    ContextTypes,
    filters,
)


# ============================================================
# НАСТРОЙКИ
# ============================================================

TELEGRAM_BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
SPREADSHEET_ID = os.environ["SPREADSHEET_ID"]
ADMIN_CHAT_IDS = [
    int(chat_id.strip())
    for chat_id in os.environ["ADMIN_CHAT_IDS"].split(",")
    if chat_id.strip()
]

SHEET_NAME = os.environ.get("SHEET_NAME", "Склад")
RENDER_EXTERNAL_URL = os.environ["RENDER_EXTERNAL_URL"]
PORT = int(os.environ.get("PORT", 10000))

GOOGLE_SERVICE_ACCOUNT_JSON = os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
CONSULTATION_ADMIN_ID = os.environ["CONSULTATION_ADMIN_ID"].strip()
TELEGRAM_WEBHOOK_SECRET_TOKEN = os.environ[
    "TELEGRAM_WEBHOOK_SECRET_TOKEN"
]

REVIEWS_SITE_API_URL = os.environ.get(
    "REVIEWS_SITE_API_URL",
    ""
).strip()

REVIEWS_INTERNAL_API_SECRET = os.environ.get(
    "REVIEWS_INTERNAL_API_SECRET",
    ""
).strip()
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]

CATEGORY_ORDER = [
    "Підлітки орхідеї",
    "Підлітки орхідеї - уцінка",
    "Добрива та стимулятори",
    "Супутні товари",
    "Горщики та кашпо",
]

def forward_review_to_site(data):
    if not REVIEWS_SITE_API_URL or not REVIEWS_INTERNAL_API_SECRET:
        raise RuntimeError(
            "Reviews site API is not configured"
        )

    body = json.dumps(
        data,
        ensure_ascii=False,
    ).encode("utf-8")

    req = Request(
        REVIEWS_SITE_API_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {REVIEWS_INTERNAL_API_SECRET}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(req, timeout=15) as response:
            response_body = response.read(4096).decode(
                "utf-8",
                errors="replace",
            )

            if response.status not in (200, 202):
                raise RuntimeError(
                    f"Reviews API returned HTTP {response.status}"
                )

            return response.status, response_body

    except HTTPError as error:
        raise RuntimeError(
            f"Reviews API returned HTTP {error.code}"
        ) from error

    except URLError as error:
        raise RuntimeError(
            f"Reviews API connection failed: {error.reason}"
        ) from error

ORCHID_TEENAGERS_IMAGE_URL = (
    "https://drive.google.com/file/d/"
    "15z9qRwpdChEFm4xr6iT9ipT3Mm4TtbJe/view?usp=drive_link"
)

ORCHID_TEENAGERS_SECOND_IMAGE_URL = (
    "https://drive.google.com/file/d/"
    "17xG-FNHG99ocf99_YlnriAmYzDSeNxNr/view?usp=drive_link"
)

# ============================================================
# GOOGLE SHEETS
# ============================================================

def get_credentials():
    return Credentials.from_service_account_info(
        json.loads(GOOGLE_SERVICE_ACCOUNT_JSON),
        scopes=SCOPES,
    )


def get_spreadsheet():
    credentials = get_credentials()
    return gspread.authorize(credentials).open_by_key(SPREADSHEET_ID)


def get_stock_sheet():
    spreadsheet = get_spreadsheet()
    return spreadsheet.worksheet(SHEET_NAME)

def get_flowers_sheet():
    spreadsheet = get_spreadsheet()
    return spreadsheet.worksheet("Цветы")

def get_drive_file_id(url):
    if not url:
        return ""

    match = re.search(r"/file/d/([^/]+)", url)

    if match:
        return match.group(1)

    return ""

def download_drive_photo(url):
    file_id = get_drive_file_id(url)

    if not file_id:
        return None

    try:
        credentials_info = json.loads(
            os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"]
        )

        credentials = Credentials.from_service_account_info(
            credentials_info,
            scopes=SCOPES,
        )

        session = AuthorizedSession(credentials)

        response = session.get(
            f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
        )

        if response.status_code != 200:
            print(
                f"Ошибка загрузки фото из Google Drive: "
                f"{response.status_code} {response.text}"
            )
            return None

        return io.BytesIO(response.content)

    except Exception as error:
        print(f"Ошибка получения фото из Google Drive: {error}")
        return None

def get_orders_sheet():
    spreadsheet = get_spreadsheet()
    return spreadsheet.worksheet("Заказы_бот")

async def notify_admins(
    context: ContextTypes.DEFAULT_TYPE,
    order_number,
    cart,
    customer,
    telegram_id,
    telegram_username,
    telegram_name,
    order_date,
):
    total = 0

    text = (
        f"🔔 НОВЫЙ ЗАКАЗ №{order_number}\n\n"
        f"👤 Покупатель: {customer.get('name', '')}\n"
        f"📞 Телефон: {customer.get('phone', '')}\n"
        f"📍 Город: {customer.get('city', '')}\n\n"
        f"💬 Telegram:\n"
        f"ID: {telegram_id}\n"
        f"Username: {telegram_username or 'нет'}\n"
        f"Имя: {telegram_name}\n\n"
        f"🛒 Товары:\n"
    )

    for item in cart:
        quantity = item["quantity"]
        price = item["price"]
        line_total = quantity * price

        total += line_total

        text += (
            f"• {item['name']}\n"
            f"  {quantity} × "
            f"{format_price(price)} грн = "
            f"{format_price(line_total)} грн\n"
        )

    text += (
        f"\n💰 Итого: {format_price(total)} грн\n"
        f"📅 {order_date}"
    )

    for chat_id in ADMIN_CHAT_IDS:
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=text,
            )

            print(
                f"Уведомление отправлено: {chat_id}",
                flush=True
            )

        except Exception as error:
            print(
                f"ОШИБКА ОТПРАВКИ УВЕДОМЛЕНИЯ "
                f"{chat_id}: "
                f"{type(error).__name__}: {error}",
                flush=True
            )

def get_next_order_number():
    worksheet = get_orders_sheet()

    values = worksheet.col_values(1)

    if len(values) <= 1:
        return 1001

    numbers = []

    for value in values[1:]:
        try:
            numbers.append(int(str(value).strip()))
        except ValueError:
            continue

    if not numbers:
        return 1001

    return max(numbers) + 1

# ============================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ
# ============================================================

def parse_number(value):
    """
    Преобразует значения типа:

    100
    100.00
    100,00
    "1 250,50"

    в число.
    """

    if value is None:
        return 0.0

    text = str(value).strip()

    if not text:
        return 0.0

    text = text.replace(" ", "")
    text = text.replace(",", ".")

    try:
        return float(text)
    except ValueError:
        return 0.0


def normalize_product_name(value):
    """
    Нормализация названия для поиска одинаковых товаров.

    Например:

    "Лейка"
    " лейка "
    "ЛЕЙКА"

    будут считаться одним товаром.
    """

    text = str(value or "").strip()

    text = re.sub(r"\s+", " ", text)

    return text.casefold()


def format_price(value):
    """
    Красивое отображение цены.
    """

    number = float(value)

    if number.is_integer():
        return str(int(number))

    return f"{number:.2f}".replace(".", ",")


# ============================================================
# ФОРМИРОВАНИЕ КАТАЛОГА
# ============================================================

def load_catalog():
    """
    Читает лист Склад и формирует каталог.

    Правила:
    1. Одинаковые товары объединяются.
    2. Остаток суммируется по всем строкам.
    3. Цена берется из последней строки этого товара.
    4. Категория берется из последней строки этого товара.
    5. Товар показывается только если:
       - суммарный остаток > 0
       - цена из последней строки > 0
    6. Остаток клиенту не показываем.
    """

    worksheet = get_stock_sheet()

    rows = worksheet.get_all_values()

    if len(rows) < 2:
        return []

    # Заголовки находятся во второй строке
    headers = rows[1]

    # Определяем номера нужных колонок
    try:
        product_index = headers.index("Товар")
        catalog_product_index = headers.index("Товар для каталога")
        stock_index = headers.index("Осталось")
        price_index = headers.index("Цена продажи")
        category_index = headers.index("Категория")
        photo_index = headers.index("Фото")
        description_index = headers.index("Описание для каталога")
    except ValueError as error:
        raise ValueError(
            f"Не найдена необходимая колонка в листе '{SHEET_NAME}'. "
            f"Нужны колонки: Товар, Осталось, Цена продажи, Категория. "
            f"Найдено: {headers}"
        ) from error

    products = {}

    # Товары начинаются с третьей строки
    for row in rows[2:]:

        if len(row) <= max(
            product_index,
            stock_index,
            price_index,
            category_index,
            catalog_product_index,
            photo_index
        ):
            row = row + [""] * (
                max(
                    product_index,
                    stock_index,
                    price_index,
                    category_index,
                    catalog_product_index,
                    photo_index
                ) + 1 - len(row)
            )

        product_name = str(
            row[product_index]
        ).strip()

        catalog_product_name = str(
            row[catalog_product_index]
        ).strip()

        if not product_name:
            continue

        if not catalog_product_name:
            catalog_product_name = product_name

        stock = parse_number(
            row[stock_index]
        )

        price = parse_number(
            row[price_index]
        )

        if product_name in [
            "Катана для корней",
            "Катана для цветения",
            "Катана Start",
            "Катана Zenzym",
        ]:
            price = round(price * 30)

        category = str(
            row[category_index]
        ).strip()

        photo = str(
            row[photo_index]
        ).strip()

        description = (
            str(row[description_index]).strip()
            if len(row) > description_index
            else ""
        )

        key = normalize_product_name(
            product_name
        )

        if key not in products:
            products[key] = {
                "name": product_name,
                "catalog_name": catalog_product_name,
                "stock": 0.0,
                "price": 0.0,
                "category": category,
                "photo": photo,
                "description": description,
            }

        # Остаток суммируем по всем строкам
        products[key]["stock"] += stock

        # Цена берется из последней строки
        products[key]["price"] = price

        # Название берем из последней строки
        products[key]["name"] = product_name

        products[key]["catalog_name"] = catalog_product_name

        # Категория берем из последней строки
        products[key]["category"] = category
        
        # Фото берем из последней строки
        products[key]["photo"] = photo

        products[key]["description"] = description

    # Формируем итоговый каталог
    catalog = []

    for product in products.values():

        if product["stock"] <= 0:
            continue

        if product["price"] <= 0:
            continue

        if not product["category"]:
            continue

        catalog.append({
            "name": product["catalog_name"],
            "original_name": product["name"],
            "price": product["price"],
            "category": product["category"],
            "photo": product["photo"],
            "description": product["description"],
        })

    flowers_catalog = load_flowers_catalog()
    catalog.extend(flowers_catalog)

    return catalog

def load_flowers_catalog():
    worksheet = get_flowers_sheet()
    values = worksheet.get_all_values()

    if len(values) < 3:
        return []

    headers = values[1]
    rows = values[2:]

    variety_index = headers.index("Сорт")
    stock_index = headers.index("Остаток")
    price_index = headers.index("Цена продажи")
    category_index = headers.index("Категория")
    catalog_product_index = headers.index("Товар для каталога")
    photo_index = headers.index("Фото")

    flowers = {}

    for row in rows:
        row = row + [""] * (len(headers) - len(row))

        variety = str(row[variety_index]).strip()

        if not variety:
            continue

        catalog_name = str(row[catalog_product_index]).strip()

        if not catalog_name:
            catalog_name = variety

        stock = parse_number(row[stock_index])
        price = parse_number(row[price_index])
        category = str(row[category_index]).strip()
        photo = str(row[photo_index]).strip()

        key = normalize_product_name(variety)

        if key not in flowers:
            flowers[key] = {
                "name": variety,
                "catalog_name": catalog_name,
                "stock": 0.0,
                "price": 0.0,
                "category": category,
                "photo": photo,
            }

        flowers[key]["stock"] += stock
        flowers[key]["price"] = price
        flowers[key]["name"] = variety
        flowers[key]["catalog_name"] = catalog_name
        flowers[key]["category"] = category
        flowers[key]["photo"] = photo

    catalog = []

    for flower in flowers.values():
        if flower["stock"] <= 0:
            continue

        if flower["price"] <= 0:
            continue

        if not flower["category"]:
            continue

        catalog.append({
            "name": flower["catalog_name"],
            "original_name": flower["name"],
            "price": flower["price"],
            "category": flower["category"],
            "photo": flower["photo"],
        })

    return catalog


# ============================================================
# TELEGRAM
# ============================================================

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    print("=== START COMMAND ===", flush=True)

    try:
        print("Пробуем загрузить каталог...", flush=True)

        catalog = load_catalog()

        print(
            f"Каталог загружен. Товаров: {len(catalog)}",
            flush=True
        )

    except Exception as error:
        import traceback

        print(
            f"ОШИБКА ЗАГРУЗКИ КАТАЛОГА: {type(error).__name__}: {error}",
            flush=True
        )

        traceback.print_exc()

        await update.message.reply_text(
            "Не вдалося завантажити каталог. Спробуйте ще раз пізніше."
        )

        return

    if not catalog:
        print("Каталог пустой", flush=True)

        await update.message.reply_text(
            "Зараз у каталозі немає доступних товарів."
        )

        return

    # Сохраняем каталог для дальнейшей работы с кнопками
    context.user_data["catalog"] = catalog

    # Собираем уникальные категории
    categories = []

    for product in catalog:
        category = product["category"]

        if category not in categories:
            categories.append(category)

    categories.sort(
        key=lambda category: (
            CATEGORY_ORDER.index(category)
            if category in CATEGORY_ORDER
            else len(CATEGORY_ORDER)
        )
    )

    # Создаем кнопки категорий
    keyboard = []

    for index, category in enumerate(categories):
        keyboard.append([
            InlineKeyboardButton(
                category,
                callback_data=f"category:{index}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "💬 Консультація по каталогу",
            url=f"tg://user?id={CONSULTATION_ADMIN_ID}"
        )
    ])

    keyboard.append([
        InlineKeyboardButton(
            "🛒 Кошик",
            callback_data="show_cart"
        )
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    await update.message.reply_text(
        "🌿 Каталог\n\nОберіть категорію:",
        reply_markup=reply_markup,
    )

    print(
        f"Категорий: {len(categories)}",
        flush=True
    )

    print("Каталог отправлен пользователю", flush=True)

async def category_button(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    print("=== CATEGORY BUTTON ===", flush=True)

    try:
        category_index = int(
            query.data.split(":")[1]
        )

    except (ValueError, IndexError):
        await query.edit_message_text(
            "Не вдалося визначити категорію."
        )

        return

    catalog = context.user_data.get("catalog")

    if not catalog:
        await query.edit_message_text(
            "Каталог застарів. Натисніть /start і спробуйте ще раз."
        )

        return

    categories = []

    for product in catalog:
        category = product["category"]

        if category not in categories:
            categories.append(category)

    categories.sort(
        key=lambda category: (
            CATEGORY_ORDER.index(category)
            if category in CATEGORY_ORDER
            else len(CATEGORY_ORDER)
        )
    )

    if category_index >= len(categories):
        await query.edit_message_text(
            "Категорія більше недоступна. Натисніть /start."
        )

        return

    selected_category = categories[category_index]

    products = [
        product
        for product in catalog
        if product["category"] == selected_category
    ]

    if not products:
        await query.edit_message_text(
            "У цій категорії зараз немає товарів."
        )

        return

    # Сохраняем товары выбранной категории
    context.user_data["category_products"] = products

    context.user_data["category_message_ids"] = []
    context.user_data["category_header_message_id"] = None
    context.user_data["category_back_message_id"] = None

    # Удаляем старое сообщение с категориями
    try:
        await query.message.delete()
    except Exception:
        pass

    # Заголовок категории
    header_message = await query.message.chat.send_message(
        f"🌿 {selected_category}\n\n"
        "Оберіть товар:"
    )

    context.user_data["category_header_message_id"] = (
        header_message.message_id
    )

    if selected_category == "Підлітки орхідеї":
        category_photo = await asyncio.to_thread(
            download_drive_photo,
            ORCHID_TEENAGERS_IMAGE_URL,
        )

        if category_photo:
            category_photo.name = "orchid_teenagers.jpg"

            sent_message = await query.message.chat.send_photo(
                photo=category_photo,
            )

            context.user_data.setdefault(
                "category_message_ids",
                []
            ).append(sent_message.message_id)

        second_category_photo = await asyncio.to_thread(
            download_drive_photo,
            ORCHID_TEENAGERS_SECOND_IMAGE_URL,
        )

        if second_category_photo:
            second_category_photo.name = "orchid_teenagers_second.jpg"

            sent_message = await query.message.chat.send_photo(
                photo=second_category_photo,
            )

            context.user_data.setdefault(
                "category_message_ids",
                []
            ).append(sent_message.message_id)

    # Показываем каждый товар отдельным сообщением
    for index, product in enumerate(products):
        product_text = (
            f"🌿 {product['name']}\n\n"
            f"Ціна: {format_price(product['price'])} грн"
        )

        if (
            product["category"] == "Добрива та стимулятори"
            and product.get("description")
        ):
            product_text += (
                f"\n\n{product['description']}"
            )

        keyboard = [
            [
                InlineKeyboardButton(
                    "Обрати товар",
                    callback_data=f"product:{index}"
                )
            ]
        ]

        reply_markup = InlineKeyboardMarkup(keyboard)

        photo_url = product.get("photo", "")

        if photo_url:
            photo = await asyncio.to_thread(
                download_drive_photo,
                photo_url,
            )

            if photo:
                photo.name = "product.jpg"

                if len(product_text) <= 1024:
                    sent_message = await query.message.chat.send_photo(
                        photo=photo,
                        caption=product_text,
                        reply_markup=reply_markup,
                    )
                else:
                    sent_message = await query.message.chat.send_photo(
                        photo=photo,
                        reply_markup=reply_markup,
                    )

                    description_message = await query.message.chat.send_message(
                        product_text
                    )

                    context.user_data.setdefault(
                        "category_message_ids",
                        []
                    ).append(description_message.message_id)

                context.user_data.setdefault(
                    "category_message_ids",
                    []
                ).append(sent_message.message_id)

            else:
                # Если фото не загрузилось — показываем товар без фото
                sent_message = await query.message.chat.send_message(
                    product_text,
                    reply_markup=reply_markup,
                )

                context.user_data.setdefault(
                    "category_message_ids",
                    []
                ).append(sent_message.message_id)

        else:
            # Если фото в таблице не указано
                sent_message = await query.message.chat.send_message(
                    product_text,
                    reply_markup=reply_markup,
                )

                context.user_data.setdefault(
                    "category_message_ids",
                    []
                ).append(sent_message.message_id)

    # Кнопка возврата к категориям
    back_message = await query.message.chat.send_message(
        "Оберіть дію:",
        reply_markup=InlineKeyboardMarkup([
            [
                InlineKeyboardButton(
                    "← Назад до категорій",
                    callback_data="back_categories"
                )
            ]
        ])
    )

    context.user_data["category_back_message_id"] = (
        back_message.message_id
    )

    print(
        f"Выбрана категория: {selected_category}",
        flush=True
    )

async def product_button(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()
    
    print("=== PRODUCT BUTTON ===", flush=True)

    try:
        product_index = int(
            query.data.split(":")[1]
        )

    except (ValueError, IndexError):
        await query.edit_message_text(
            "Не вдалося визначити товар."
        )

        return

    products = context.user_data.get(
        "category_products"
    )

    if not products:
        await query.edit_message_text(
            "Список товарів застарів. Натисніть /start."
        )

        return

    if product_index >= len(products):
        await query.edit_message_text(
            "Цей товар більше недоступний. Натисніть /start."
        )

        return

    product = products[product_index]

    # Запоминаем выбранный товар
    context.user_data["selected_product"] = product

    # Начальное количество
    context.user_data["selected_quantity"] = 1

    keyboard = [
        [
            InlineKeyboardButton(
                "−",
                callback_data="quantity_minus"
            ),
            InlineKeyboardButton(
                "1",
                callback_data="quantity_current"
            ),
            InlineKeyboardButton(
                "+",
                callback_data="quantity_plus"
            ),
        ],
        [
            InlineKeyboardButton(
                "🛒 Додати до кошика",
                callback_data="add_to_cart"
            )
        ],
        [
            InlineKeyboardButton(
                "← Назад до товарів",
                callback_data="back_products"
            )
        ],
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    photo_url = product.get("photo", "")

    if photo_url:
        photo = await asyncio.to_thread(
            download_drive_photo,
            photo_url,
        )

        if photo:
            photo.name = "product.jpg"

            await query.message.chat.send_photo(
                photo=photo,
                caption=(
                    f"🌿 {product['name']}\n\n"
                    f"Ціна: {format_price(product['price'])} грн\n\n"
                    "Оберіть кількість:"
                ),
                reply_markup=reply_markup,
            )
        else:
            await query.message.chat.send_message(
                f"🌿 {product['name']}\n\n"
                f"Ціна: {format_price(product['price'])} грн\n\n"
                "Оберіть кількість:",
                reply_markup=reply_markup,
            )
    else:
        await query.message.chat.send_message(
            f"🌿 {product['name']}\n\n"
            f"Ціна: {format_price(product['price'])} грн\n\n"
            "Оберіть кількість:",
            reply_markup=reply_markup,
        )

    print(
        f"Выбран товар: {product['name']}",
        flush=True
    )

async def quantity_button(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    product = context.user_data.get(
        "selected_product"
    )

    if not product:
        await query.edit_message_text(
            "Товар не вибрано. Натисніть /start."
        )

        return

    quantity = context.user_data.get(
        "selected_quantity",
        1
    )

    if query.data == "quantity_plus":
        quantity += 1

    elif query.data == "quantity_minus":
        quantity = max(1, quantity - 1)

    context.user_data["selected_quantity"] = quantity

    keyboard = [
        [
            InlineKeyboardButton(
                "−",
                callback_data="quantity_minus"
            ),
            InlineKeyboardButton(
                str(quantity),
                callback_data="quantity_current"
            ),
            InlineKeyboardButton(
                "+",
                callback_data="quantity_plus"
            ),
        ],
        [
            InlineKeyboardButton(
                "🛒 Додати до кошика",
                callback_data="add_to_cart"
            )
        ],
        [
            InlineKeyboardButton(
                "← Назад до товарів",
                callback_data="back_products"
            )
        ],
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_reply_markup(
        reply_markup=reply_markup
    )

async def add_to_cart(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer("Додано до кошика ✅")

    product = context.user_data.get(
        "selected_product"
    )

    quantity = context.user_data.get(
        "selected_quantity",
        1
    )

    if not product:
        await query.edit_message_text(
            "Товар не вибрано. Натисніть /start."
        )

        return

    cart = context.user_data.setdefault(
        "cart",
        []
    )

    # Проверяем, есть ли уже этот товар
    existing_item = None

    for item in cart:
        if item["name"] == product["name"]:
            existing_item = item
            break

    if existing_item:
        existing_item["quantity"] += quantity
    else:
        cart.append({
            "name": product["name"],
            "price": product["price"],
            "quantity": quantity,
        })

    keyboard = [
        [
            InlineKeyboardButton(
                "🛒 Перейти до кошика",
                callback_data="show_cart"
            )
        ],
        [
            InlineKeyboardButton(
                "← Назад до товарів",
                callback_data="back_products"
            )
        ],
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    photo_url = product.get("photo", "")

    if query.message.photo:
        await query.message.edit_caption(
            caption=(
                f"✅ Додано до кошика\n\n"
                f"{product['name']}\n"
                f"Кількість: {quantity}\n"
                f"Ціна: {format_price(product['price'])} грн"
            ),
            reply_markup=reply_markup,
        )
    else:
        await query.edit_message_text(
            f"✅ Додано до кошика\n\n"
            f"{product['name']}\n"
            f"Кількість: {quantity}\n"
            f"Ціна: {format_price(product['price'])} грн",
            reply_markup=reply_markup,
        )

    print(
        f"Добавлено в корзину: "
        f"{product['name']} x {quantity}",
        flush=True
    )

async def show_cart(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    cart = context.user_data.get(
        "cart",
        []
    )

    # Если корзина пустая
    if not cart:
        keyboard = [
            [
                InlineKeyboardButton(
                    "← Назад до каталогу",
                    callback_data="back_categories"
                )
            ]
        ]

        reply_markup = InlineKeyboardMarkup(keyboard)

        try:
            await query.message.delete()
        except Exception:
            pass

        await query.message.chat.send_message(
            "🛒 Кошик порожній.",
            reply_markup=reply_markup,
        )

        return

    text = "🛒 Ваш кошик\n\n"

    total = 0

    keyboard = []

    for index, item in enumerate(cart):

        line_total = (
            item["price"] *
            item["quantity"]
        )

        total += line_total

        text += (
            f"• {item['name']}\n"
            f"  {item['quantity']} × "
            f"{format_price(item['price'])} грн = "
            f"{format_price(line_total)} грн\n\n"
        )

        # Кнопка удаления конкретного товара
        keyboard.append([
            InlineKeyboardButton(
                f"🗑 Видалити: {item['name']}",
                callback_data=f"remove_cart:{index}"
            )
        ])

    text += (
        f"Разом: **{format_price(total)} грн**"
    )

    keyboard.append([
        InlineKeyboardButton(
            "🛍 Оформити замовлення",
            callback_data="checkout"
        )
    ])

    # Кнопка полной очистки корзины
    keyboard.append([
        InlineKeyboardButton(
            "🗑 Очистити кошик",
            callback_data="clear_cart"
        )
    ])

    # Возврат к каталогу
    keyboard.append([
        InlineKeyboardButton(
            "← Назад до каталогу",
            callback_data="back_categories"
        )
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    try:
        await query.message.delete()
    except Exception:
        pass

    await query.message.chat.send_message(
        text,
        reply_markup=reply_markup,
        parse_mode="Markdown",
    )

async def remove_cart_item(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer("Товар видалено 🗑")

    try:
        item_index = int(
            query.data.split(":")[1]
        )

    except (ValueError, IndexError):
        await query.edit_message_text(
            "Не вдалося визначити товар."
        )

        return

    cart = context.user_data.get(
        "cart",
        []
    )

    if item_index >= len(cart):
        await query.edit_message_text(
            "Товар уже відсутній у кошику."
        )

        return

    removed_item = cart.pop(item_index)

    print(
        f"Удалён из корзины: "
        f"{removed_item['name']}",
        flush=True
    )

    # Если корзина стала пустой
    if not cart:
        keyboard = [
            [
                InlineKeyboardButton(
                    "← Назад до каталогу",
                    callback_data="back_categories"
                )
            ]
        ]

        reply_markup = InlineKeyboardMarkup(keyboard)

        await query.edit_message_text(
            "🛒 Кошик порожній.",
            reply_markup=reply_markup,
        )

        return

    # Показываем обновлённую корзину
    text = "🛒 Ваш кошик\n\n"

    total = 0

    keyboard = []

    for index, item in enumerate(cart):

        line_total = (
            item["price"] *
            item["quantity"]
        )

        total += line_total

        text += (
            f"• {item['name']}\n"
            f"  {item['quantity']} × "
            f"{format_price(item['price'])} грн = "
            f"{format_price(line_total)} грн\n\n"
        )

        keyboard.append([
            InlineKeyboardButton(
                f"🗑 Видалити: {item['name']}",
                callback_data=f"remove_cart:{index}"
            )
        ])

    text += (
        f"Разом: **{format_price(total)} грн**"
    )

    keyboard.append([
        InlineKeyboardButton(
            "🛍 Оформити замовлення",
            callback_data="checkout"
        )
    ])

    keyboard.append([
        InlineKeyboardButton(
            "🗑 Очистити кошик",
            callback_data="clear_cart"
        )
    ])

    keyboard.append([
        InlineKeyboardButton(
            "← Назад до каталогу",
            callback_data="back_categories"
        )
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        text,
        reply_markup=reply_markup,
        parse_mode="Markdown",
    )

async def clear_cart(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer("Кошик очищено 🗑")

    context.user_data["cart"] = []

    print(
        "=== CART CLEARED ===",
        flush=True
    )

    keyboard = [
        [
            InlineKeyboardButton(
                "← Назад до каталогу",
                callback_data="back_categories"
            )
        ]
    ]

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        "🛒 Кошик порожній.",
        reply_markup=reply_markup,
    )

async def checkout(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    cart = context.user_data.get(
        "cart",
        []
    )

    if not cart:
        await query.edit_message_text(
            "🛒 Кошик порожній."
        )

        return

    # Начинаем оформление заказа
    context.user_data["checkout_step"] = "name"
    context.user_data["customer"] = {}

    await query.edit_message_text(
        "📝 Оформлення замовлення\n\n"
        "Як вас звати?"
    )

    print(
        "=== CHECKOUT STARTED ===",
        flush=True
    )

async def checkout_message(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    step = context.user_data.get(
        "checkout_step"
    )

    if not step:
        return

    text = update.message.text.strip()

    if not text:
        return

    customer = context.user_data.setdefault(
        "customer",
        {}
    )

    # -------------------------
    # ИМЯ
    # -------------------------

    if step == "name":

        customer["name"] = text

        context.user_data["checkout_step"] = "phone"

        await update.message.reply_text(
            "📞 Вкажіть номер телефону:"
        )

        return

    # -------------------------
    # ТЕЛЕФОН
    # -------------------------

    if step == "phone":

        customer["phone"] = text

        context.user_data["checkout_step"] = "city"

        await update.message.reply_text(
            "📍 Вкажіть місто:"
        )

        return

    # -------------------------
    # ГОРОД
    # -------------------------

    if step == "city":

        customer["city"] = text

        context.user_data["checkout_step"] = None

        await show_order_confirmation(
            update,
            context
        )

        return

async def show_order_confirmation(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    customer = context.user_data.get(
        "customer",
        {}
    )

    cart = context.user_data.get(
        "cart",
        []
    )

    if not cart:
        await update.message.reply_text(
            "🛒 Кошик порожній."
        )

        return

    text = (
        "📝 Перевірте замовлення\n\n"
        f"👤 {customer.get('name', '')}\n"
        f"📞 {customer.get('phone', '')}\n"
        f"📍 {customer.get('city', '')}\n\n"
    )

    total = 0

    for item in cart:

        line_total = (
            item["price"] *
            item["quantity"]
        )

        total += line_total

        text += (
            f"• {item['name']}\n"
            f"  {item['quantity']} × "
            f"{format_price(item['price'])} грн = "
            f"{format_price(line_total)} грн\n\n"
        )

    text += (
        f"Разом: **{format_price(total)} грн**"
    )

    keyboard = [
        [
            InlineKeyboardButton(
                "✅ Підтвердити замовлення",
                callback_data="confirm_order"
            )
        ],
        [
            InlineKeyboardButton(
                "✏️ Змінити дані",
                callback_data="edit_customer"
            )
        ],
        [
            InlineKeyboardButton(
                "❌ Скасувати",
                callback_data="cancel_checkout"
            )
        ],
    ]

    reply_markup = InlineKeyboardMarkup(
        keyboard
    )

    await update.message.reply_text(
        text,
        reply_markup=reply_markup,
        parse_mode="Markdown",
    )

async def confirm_order(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    cart = context.user_data.get(
        "cart",
        []
    )

    customer = context.user_data.get(
        "customer",
        {}
    )

    if not cart:
        await query.edit_message_text(
            "🛒 Кошик порожній."
        )

        return

    try:
        # Получаем номер нового заказа
        order_number = get_next_order_number()

        # Получаем данные Telegram-профиля
        telegram_user = update.effective_user

        telegram_id = telegram_user.id

        telegram_username = (
            f"@{telegram_user.username}"
            if telegram_user.username
            else ""
        )

        telegram_name = (
            telegram_user.full_name
            or ""
        )

        # Дата и время заказа
        from datetime import datetime

        order_date = datetime.now().strftime(
            "%d.%m.%Y %H:%M:%S"
        )

        # Получаем лист заказов
        worksheet = get_orders_sheet()

        rows_to_add = []

        for item in cart:

            quantity = item["quantity"]
            price = item["price"]

            revenue = quantity * price

            rows_to_add.append([
                order_number,
                item["name"],
                quantity,
                price,
                revenue,
                customer.get("name", ""),
                customer.get("phone", ""),
                customer.get("city", ""),
                order_date,
                telegram_id,
                telegram_username,
                telegram_name,
            ])

        # Записываем заказ в Google Sheets
        worksheet.append_rows(
            rows_to_add,
            value_input_option="USER_ENTERED"
        )

        print(
            f"=== ORDER SAVED: {order_number} ===",
            flush=True
        )

        print(
            f"Telegram ID: {telegram_id}",
            flush=True
        )

        print(
            f"Telegram username: {telegram_username}",
            flush=True
        )

        print(
            f"Customer: {customer}",
            flush=True
        )

        print(
            f"Cart: {cart}",
            flush=True
        )

        # Отправляем уведомление администраторам.
        # Ошибка уведомления НЕ должна отменять заказ.
        try:
            await notify_admins(
                context=context,
                order_number=order_number,
                cart=cart,
                customer=customer,
                telegram_id=telegram_id,
                telegram_username=telegram_username,
                telegram_name=telegram_name,
                order_date=order_date,
            )

        except Exception as error:
            print(
                f"=== ADMIN NOTIFICATION ERROR: "
                f"{type(error).__name__}: {error}",
                flush=True
            )

        # Очищаем корзину после успешной записи
        context.user_data["cart"] = []
        context.user_data["checkout_step"] = None
        context.user_data["customer"] = {}

        # Кнопка возврата в каталог
        keyboard = [
            [
                InlineKeyboardButton(
                    "← Повернутися до каталогу",
                    callback_data="back_categories"
                )
            ]
        ]

        reply_markup = InlineKeyboardMarkup(
            keyboard
        )

        # Сообщение клиенту
        await query.edit_message_text(
            f"✅ Замовлення №{order_number} успішно оформлено!\n\n"
            "Дякуємо за замовлення 🌿\n"
            "Ми зв'яжемося з вами для підтвердження "
            "наявності товарів.",
            reply_markup=reply_markup,
        )

    except Exception as error:

        print(
            f"=== ORDER SAVE ERROR: "
            f"{type(error).__name__}: {error}",
            flush=True
        )

        await query.edit_message_text(
            "❌ Не вдалося оформити замовлення.\n\n"
            "Спробуйте ще раз трохи пізніше."
        )

async def cancel_checkout(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    context.user_data["checkout_step"] = None
    context.user_data["customer"] = {}

    catalog = context.user_data.get("catalog")

    if not catalog:
        await query.edit_message_text(
            "Каталог застарів. Натисніть /start і спробуйте ще раз."
        )

        return

    categories = []

    for product in catalog:
        category = product["category"]

        if category not in categories:
            categories.append(category)

    categories.sort(
        key=lambda category: (
            CATEGORY_ORDER.index(category)
            if category in CATEGORY_ORDER
            else len(CATEGORY_ORDER)
        )
    )

    keyboard = []

    for index, category in enumerate(categories):
        keyboard.append([
            InlineKeyboardButton(
                category,
                callback_data=f"category:{index}"
            )
        ])

    keyboard.append([
        InlineKeyboardButton(
            "💬 Консультація по каталогу",
            url=f"tg://user?id={CONSULTATION_ADMIN_ID}"
        )
    ])

    keyboard.append([
        InlineKeyboardButton(
            "🛒 Кошик",
            callback_data="show_cart"
        )
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.edit_message_text(
        "❌ Оформлення замовлення скасовано.\n\n"
        "🌿 Каталог\n\n"
        "Оберіть категорію:",
        reply_markup=reply_markup,
    )

    print(
        "=== CHECKOUT CANCELLED ===",
        flush=True
    )

async def edit_customer(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    context.user_data["checkout_step"] = "name"
    context.user_data["customer"] = {}

    await query.edit_message_text(
        "📝 Введіть ім'я ще раз:"
    )

async def back_products(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    try:
        await query.message.delete()
    except Exception:
        pass

async def back_categories(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE
):
    query = update.callback_query

    await query.answer()

    # Удаляем текущее сообщение
    try:
        await query.message.delete()
    except Exception:
        pass

    # Удаляем сообщения товаров категории
    message_ids = context.user_data.get(
        "category_message_ids",
        []
    )

    for message_id in message_ids:
        try:
            await query.message.chat.delete_message(
                message_id
            )
        except Exception:
            pass

    # Удаляем заголовок категории
    header_message_id = context.user_data.get(
        "category_header_message_id"
    )

    if header_message_id:
        try:
            await query.message.chat.delete_message(
                header_message_id
            )
        except Exception:
            pass

    # Удаляем нижнее сообщение с кнопкой назад
    back_message_id = context.user_data.get(
        "category_back_message_id"
    )

    if back_message_id:
        try:
            await query.message.chat.delete_message(
                back_message_id
            )
        except Exception:
            pass

    # Очищаем сохранённые ID
    context.user_data["category_message_ids"] = []
    context.user_data["category_header_message_id"] = None
    context.user_data["category_back_message_id"] = None

    catalog = context.user_data.get("catalog")

    if not catalog:
        await query.edit_message_text(
            "Каталог застарів. Натисніть /start і спробуйте ще раз."
        )

        return

    categories = []

    for product in catalog:
        category = product["category"]

        if category not in categories:
            categories.append(category)

    categories.sort(
        key=lambda category: (
            CATEGORY_ORDER.index(category)
            if category in CATEGORY_ORDER
            else len(CATEGORY_ORDER)
        )
    )

    keyboard = []

    for index, category in enumerate(categories):
        keyboard.append([
            InlineKeyboardButton(
                category,
                callback_data=f"category:{index}"
            )
        ])

    # Корзина также доступна после возврата к категориям
    keyboard.append([
        InlineKeyboardButton(
            "💬 Консультація по каталогу",
            url=f"tg://user?id={CONSULTATION_ADMIN_ID}"
        )
    ])

    keyboard.append([
        InlineKeyboardButton(
            "🛒 Кошик",
            callback_data="show_cart"
        )
    ])

    reply_markup = InlineKeyboardMarkup(keyboard)

    await query.message.chat.send_message(
        "🌿 Каталог\n\nОберіть категорію:",
        reply_markup=reply_markup,
    )


REVIEWS_MEDIA_POLL_INTERVAL = 15
REVIEWS_MEDIA_RENEW_INTERVAL = 240
REVIEWS_MEDIA_UPLOAD_TIMEOUT = 120
REVIEWS_MEDIA_MAX_FILE_SIZE = 20 * 1024 * 1024



def _reviews_api_request(path, method="GET", payload=None, timeout=30):
    if not REVIEWS_SITE_API_URL or not REVIEWS_INTERNAL_API_SECRET:
        raise RuntimeError("Reviews API is not configured")

    parsed_url = urlsplit(REVIEWS_SITE_API_URL)

    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        raise RuntimeError("Reviews site API URL is invalid")

    base_url = urlunsplit((
        parsed_url.scheme,
        parsed_url.netloc,
        "",
        "",
        "",
    )).rstrip("/")

    if not path.startswith("/"):
        raise ValueError("Reviews API path must start with '/'")

    body = None if payload is None else json.dumps(payload).encode("utf-8")

    req = Request(
        f"{base_url}{path}",
        data=body,
        method=method,
        headers={
            "Authorization": f"Bearer {REVIEWS_INTERNAL_API_SECRET}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )

    with urlopen(req, timeout=timeout) as response:
        raw = response.read()

    return json.loads(raw.decode("utf-8")) if raw else {}


def _reviews_upload_to_r2(upload_url, headers, content):
    req = Request(
        upload_url,
        data=content,
        method="PUT",
        headers=headers,
    )

    with urlopen(req, timeout=REVIEWS_MEDIA_UPLOAD_TIMEOUT) as response:
        return response.status


async def _reviews_renew_lease(task, stop_event):
    while not stop_event.is_set():
        try:
            await asyncio.wait_for(
                stop_event.wait(),
                timeout=REVIEWS_MEDIA_RENEW_INTERVAL,
            )
            return
        except asyncio.TimeoutError:
            pass

        payload = {
            "mediaId": task["mediaId"],
            "generation": task["generation"],
            "leaseToken": task["leaseToken"],
        }

        try:
            await asyncio.to_thread(
                _reviews_api_request,
                "/api/internal/reviews/media/tasks/renew",
                "POST",
                payload,
            )
        except Exception as error:
            print(
                f"Review media lease renewal failed: {error}",
                flush=True,
            )
            stop_event.set()
            return


async def _reviews_process_media_task(bot, task):
    stop_renewal = asyncio.Event()
    renewal_task = asyncio.create_task(
        _reviews_renew_lease(task, stop_renewal)
    )

    success = False
    error_message = None

    try:
        telegram_file = await bot.get_file(task["telegramFileId"])

        expected_size = task.get("fileSize") or 0

        if expected_size > REVIEWS_MEDIA_MAX_FILE_SIZE:
            raise RuntimeError(
                f"File exceeds maximum allowed size: {expected_size} bytes"
            )

        buffer = io.BytesIO()
        await telegram_file.download_to_memory(out=buffer)
        content = buffer.getvalue()

        if not content or len(content) > REVIEWS_MEDIA_MAX_FILE_SIZE:
            raise RuntimeError(
                f"Downloaded file has invalid size: {len(content)} bytes"
            )
        if expected_size > 0 and len(content) != expected_size:
            raise RuntimeError(
                f"Downloaded size mismatch: expected {expected_size}, "
                f"received {len(content)}"
            )

        upload_headers = task["uploadHeaders"]
        upload_url = task["uploadUrl"]

        await asyncio.to_thread(
            _reviews_upload_to_r2,
            upload_url,
            upload_headers,
            content,
        )

        if stop_renewal.is_set():
            raise RuntimeError("Media lease renewal failed; upload result is not trusted")

        success = True

    except Exception as error:
        error_message = str(error)[:1000]
        print(
            f"Review media upload failed "
            f"(mediaId={task.get('mediaId')}): {error_message}",
            flush=True,
        )

    finally:
        stop_renewal.set()
        await renewal_task

    completion = {
        "mediaId": task["mediaId"],
        "generation": task["generation"],
        "leaseToken": task["leaseToken"],
        "success": success,
    }

    if error_message:
        completion["error"] = error_message

    try:
        await asyncio.to_thread(
            _reviews_api_request,
            "/api/internal/reviews/media/tasks/complete",
            "POST",
            completion,
        )
    except Exception as error:
        print(
            f"Review media completion request failed "
            f"(mediaId={task.get('mediaId')}): {error}",
            flush=True,
        )


async def reviews_media_worker(bot):
    if not REVIEWS_SITE_API_URL or not REVIEWS_INTERNAL_API_SECRET:
        print(
            "Review media worker disabled: API configuration is missing",
            flush=True,
        )
        return

    print("Review media worker started", flush=True)

    while True:
        try:
            result = await asyncio.to_thread(
                _reviews_api_request,
                "/api/internal/reviews/media/tasks",
            )

            tasks = result.get("tasks", [])

            for task in tasks:
                await _reviews_process_media_task(bot, task)

        except asyncio.CancelledError:
            raise

        except Exception as error:
            print(
                f"Review media worker polling failed: {error}",
                flush=True,
            )

        await asyncio.sleep(REVIEWS_MEDIA_POLL_INTERVAL)


REVIEWS_INGEST_POLL_INTERVAL = 15
REVIEWS_INGEST_LEASE_SECONDS_DEFAULT = 120
REVIEWS_INGEST_LEASE_SAFETY_MARGIN_SECONDS = 5
REVIEWS_INGEST_HTTP_TIMEOUT_SECONDS = 30
REVIEWS_INGEST_RETRY_BASE_DELAY = 1
REVIEWS_INGEST_RETRY_MAX_DELAY = 10
REVIEWS_INGEST_ERROR_MAX_LENGTH = 1000
REVIEWS_INGEST_CHAT_ID = "-1003668734199"
REVIEWS_INGEST_THREAD_ID = 4


class ReviewsIngestLeaseLost(RuntimeError):
    pass


class ReviewsIngestCompletionRejected(RuntimeError):
    pass


class ReviewsIngestTransientError(RuntimeError):
    pass


class ReviewsIngestStopped(RuntimeError):
    pass


def _reviews_ingest_format_error(error):
    message = str(error).strip() or type(error).__name__
    return message[:REVIEWS_INGEST_ERROR_MAX_LENGTH]


def _reviews_ingest_validate_identity(task):
    if not isinstance(task, dict):
        raise ValueError("Ingest task must be an object")

    group_id = task.get("groupId")
    if (
        not isinstance(group_id, str)
        or not group_id
        or len(group_id) > 128
    ):
        raise ValueError("Ingest task has invalid groupId")

    generation = task.get("generation")
    if (
        isinstance(generation, bool)
        or not isinstance(generation, int)
        or generation < 1
    ):
        raise ValueError("Ingest task has invalid generation")

    lease_token = task.get("leaseToken")
    if (
        not isinstance(lease_token, str)
        or not lease_token
        or len(lease_token) > 128
    ):
        raise ValueError("Ingest task has invalid leaseToken")

    return group_id


def _reviews_process_ingest_group(task):
    """Validate the claimed group and prepare it for completion.

    Next.js performs the actual Review/ReviewMedia persistence using the
    stored Telegram payloads. The bot must only confirm success after it has
    verified that the claimed group is structurally valid and belongs to the
    configured reviews chat/thread.
    """

    group_id = _reviews_ingest_validate_identity(task)
    messages = task.get("messages")

    if not isinstance(messages, list) or not messages:
        raise ValueError("Ingest group has no messages")

    for index, item in enumerate(messages):
        if not isinstance(item, dict):
            raise ValueError(f"Message #{index} must be an object")

        payload = item.get("payload")
        if not isinstance(payload, dict):
            raise ValueError(f"Message #{index} has invalid payload")

        update_id = payload.get("update_id")
        if (
            isinstance(update_id, bool)
            or not isinstance(update_id, int)
            or update_id < 0
            or update_id > 2147483647
        ):
            raise ValueError(f"Message #{index} has invalid update_id")

        message = payload.get("message")
        if not isinstance(message, dict):
            raise ValueError(f"Message #{index} payload has no message")

        message_id = message.get("message_id")
        if (
            isinstance(message_id, bool)
            or not isinstance(message_id, int)
            or message_id <= 0
        ):
            raise ValueError(f"Message #{index} has invalid message_id")

        message_date = message.get("date")
        if (
            isinstance(message_date, bool)
            or not isinstance(message_date, int)
            or message_date < 0
        ):
            raise ValueError(f"Message #{index} has invalid date")

        chat = message.get("chat")
        if not isinstance(chat, dict):
            raise ValueError(f"Message #{index} has no chat")
        if str(chat.get("id")) != REVIEWS_INGEST_CHAT_ID:
            raise ValueError(f"Message #{index} belongs to another chat")
        if message.get("message_thread_id") != REVIEWS_INGEST_THREAD_ID:
            raise ValueError(f"Message #{index} belongs to another thread")

        event_update_id = item.get("updateId")
        if event_update_id is not None and event_update_id != update_id:
            raise ValueError(f"Message #{index} updateId mismatch")

        event_message_id = item.get("messageId")
        if event_message_id is not None and event_message_id != message_id:
            raise ValueError(f"Message #{index} messageId mismatch")

    return {
        "groupId": group_id,
        "messageCount": len(messages),
    }


def _reviews_complete_ingest_task(
    task,
    success,
    error_message=None,
    timeout=REVIEWS_INGEST_HTTP_TIMEOUT_SECONDS,
):
    payload = {
        "groupId": task["groupId"],
        "generation": task["generation"],
        "leaseToken": task["leaseToken"],
        "success": bool(success),
    }

    if not success:
        payload["error"] = (
            error_message or "Task processing failed"
        )[:REVIEWS_INGEST_ERROR_MAX_LENGTH]

    return _reviews_api_request(
        "/api/internal/reviews/telegram/tasks/complete",
        "POST",
        payload,
        timeout=timeout,
    )


def _reviews_ingest_http_status(error):
    return error.code if isinstance(error, HTTPError) else None


def _reviews_ingest_is_transient_status(status):
    return status in (408, 425, 429) or (status is not None and status >= 500)


async def _reviews_ingest_wait(stop_event, timeout):
    if stop_event is None:
        await asyncio.sleep(timeout)
        return

    try:
        await asyncio.wait_for(stop_event.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        pass


async def _reviews_submit_ingest_completion(
    task,
    success,
    error_message,
    task_deadline,
    stop_event=None,
):
    attempt = 0

    while True:
        remaining = task_deadline - time.monotonic()

        if remaining <= 0:
            raise ReviewsIngestLeaseLost(
                "Lease expired before completion was submitted"
            )

        if stop_event is not None and stop_event.is_set():
            raise ReviewsIngestStopped(
                "Worker stopped before completion was submitted"
            )

        timeout = min(REVIEWS_INGEST_HTTP_TIMEOUT_SECONDS, remaining)

        try:
            response = await asyncio.to_thread(
                _reviews_complete_ingest_task,
                task,
                success,
                error_message,
                timeout,
            )

            if not isinstance(response, dict):
                raise ReviewsIngestTransientError(
                    "Invalid completion response"
                )

            return response

        except ReviewsIngestTransientError:
            transient_error = "Invalid completion response"
        except HTTPError as error:
            status = _reviews_ingest_http_status(error)

            if status == 409:
                raise ReviewsIngestLeaseLost(
                    "Task lease is expired or no longer owned"
                ) from error

            if not _reviews_ingest_is_transient_status(status):
                detail = _reviews_ingest_format_error(error)
                raise ReviewsIngestCompletionRejected(
                    f"Completion rejected with HTTP {status}: {detail}"
                ) from error

            transient_error = f"HTTP {status}"
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            transient_error = _reviews_ingest_format_error(error)
        except ReviewsIngestLeaseLost:
            raise
        except ReviewsIngestCompletionRejected:
            raise

        delay = min(
            REVIEWS_INGEST_RETRY_BASE_DELAY * (2 ** attempt),
            REVIEWS_INGEST_RETRY_MAX_DELAY,
        )
        attempt += 1
        remaining = task_deadline - time.monotonic()

        if remaining <= 0 or delay >= remaining:
            raise ReviewsIngestLeaseLost(
                "Task deadline exhausted while retrying completion"
            )

        print(
            f"Review ingest completion retry in {delay}s "
            f"(groupId={task.get('groupId')}): {transient_error}",
            flush=True,
        )
        await _reviews_ingest_wait(stop_event, delay)


async def _reviews_process_ingest_task(
    task,
    task_deadline,
    stop_event=None,
):
    try:
        group_id = _reviews_ingest_validate_identity(task)
    except Exception as error:
        print(
            f"Review ingest task skipped: {_reviews_ingest_format_error(error)}",
            flush=True,
        )
        return False

    success = False
    error_message = None

    try:
        result = _reviews_process_ingest_group(task)
        success = True
    except Exception as error:
        error_message = _reviews_ingest_format_error(error)
        print(
            f"Review ingest group processing failed "
            f"(groupId={group_id}): {error_message}",
            flush=True,
        )

    if time.monotonic() >= task_deadline:
        print(
            f"Review ingest lease expired before completion "
            f"(groupId={group_id})",
            flush=True,
        )
        return False

    try:
        response = await _reviews_submit_ingest_completion(
            task,
            success,
            error_message,
            task_deadline,
            stop_event,
        )
    except ReviewsIngestLeaseLost as error:
        print(
            f"Review ingest lease lost (groupId={group_id}): {error}",
            flush=True,
        )
        return False
    except ReviewsIngestStopped:
        print(
            f"Review ingest worker stopped before completion "
            f"(groupId={group_id})",
            flush=True,
        )
        return False
    except ReviewsIngestCompletionRejected as error:
        print(
            f"Review ingest completion rejected "
            f"(groupId={group_id}): {error}",
            flush=True,
        )
        return False
    except Exception as error:
        print(
            f"Review ingest completion failed "
            f"(groupId={group_id}): {_reviews_ingest_format_error(error)}",
            flush=True,
        )
        return False

    status = response.get("status")
    if success:
        print(
            f"[REVIEWS INGEST COMPLETED] "
            f"groupId={group_id} "
            f"messages={result['messageCount']} "
            f"status={status} "
            f"reviewId={response.get('reviewId')}",
            flush=True,
        )
    else:
        print(
            f"[REVIEWS INGEST FAILURE REPORTED] "
            f"groupId={group_id} status={status}",
            flush=True,
        )

    return True


async def reviews_ingest_worker(stop_event=None):
    if not REVIEWS_SITE_API_URL or not REVIEWS_INTERNAL_API_SECRET:
        print(
            "Review ingest worker disabled: API configuration is missing",
            flush=True,
        )
        return

    print("Review ingest worker started", flush=True)
    active_groups = set()

    while not (stop_event is not None and stop_event.is_set()):
        try:
            request_started_at = time.monotonic()
            result = await asyncio.to_thread(
                _reviews_api_request,
                "/api/internal/reviews/telegram/tasks",
            )

            if not isinstance(result, dict):
                raise RuntimeError("Invalid ingest tasks response")

            tasks = result.get("tasks", [])
            if not isinstance(tasks, list):
                raise RuntimeError("Invalid ingest tasks list")

            lease_seconds = result.get(
                "leaseSeconds",
                REVIEWS_INGEST_LEASE_SECONDS_DEFAULT,
            )
            if (
                isinstance(lease_seconds, bool)
                or not isinstance(lease_seconds, (int, float))
                or lease_seconds <= 0
            ):
                raise RuntimeError("Invalid ingest leaseSeconds")

            lease_budget = max(
                0.0,
                float(lease_seconds)
                - REVIEWS_INGEST_LEASE_SAFETY_MARGIN_SECONDS,
            )
            batch_deadline = request_started_at + lease_budget
            seen_in_batch = set()

            for index, task in enumerate(tasks):
                if stop_event is not None and stop_event.is_set():
                    break

                group_id = task.get("groupId") if isinstance(task, dict) else None
                if not isinstance(group_id, str) or not group_id:
                    print(
                        "Review ingest task skipped: invalid groupId",
                        flush=True,
                    )
                    continue

                if group_id in active_groups or group_id in seen_in_batch:
                    print(
                        f"Review ingest task skipped: duplicate group "
                        f"(groupId={group_id})",
                        flush=True,
                    )
                    continue

                remaining_time = batch_deadline - time.monotonic()
                if remaining_time <= 0:
                    print(
                        "Review ingest batch lease budget expired; "
                        "remaining tasks left for retry",
                        flush=True,
                    )
                    break

                remaining_tasks = len(tasks) - index
                task_deadline = (
                    time.monotonic() + remaining_time / remaining_tasks
                )
                seen_in_batch.add(group_id)
                active_groups.add(group_id)

                try:
                    await _reviews_process_ingest_task(
                        task,
                        task_deadline,
                        stop_event,
                    )
                finally:
                    active_groups.discard(group_id)

        except asyncio.CancelledError:
            raise

        except Exception as error:
            print(
                f"Review ingest worker polling failed: {error}",
                flush=True,
            )

        if stop_event is not None and stop_event.is_set():
            break

        await _reviews_ingest_wait(
            stop_event,
            REVIEWS_INGEST_POLL_INTERVAL,
        )


# ============================================================
# TELEGRAM APPLICATION
# ============================================================

application = None
BOT_LOOP = None
BOT_READY = threading.Event()


def build_application():
    app = (
        Application.builder()
        .token(TELEGRAM_BOT_TOKEN)
        .build()
    )

    app.add_handler(
        CommandHandler("start", start)
    )
    
    app.add_handler(
        CallbackQueryHandler(
            category_button,
            pattern=r"^category:\d+$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            back_categories,
            pattern=r"^back_categories$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(
            product_button,
            pattern=r"^product:\d+$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            quantity_button,
            pattern=r"^quantity_(minus|plus|current)$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            add_to_cart,
            pattern=r"^add_to_cart$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            show_cart,
            pattern=r"^show_cart$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            back_products,
            pattern=r"^back_products$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            remove_cart_item,
            pattern=r"^remove_cart:\d+$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            clear_cart,
            pattern=r"^clear_cart$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            checkout,
            pattern=r"^checkout$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            confirm_order,
            pattern=r"^confirm_order$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            edit_customer,
            pattern=r"^edit_customer$"
        )
    )

    app.add_handler(
        CallbackQueryHandler(
            cancel_checkout,
            pattern=r"^cancel_checkout$"
        )
    )

    app.add_handler(
        MessageHandler(
            filters.TEXT
            & filters.ChatType.PRIVATE
            & ~filters.COMMAND,
            checkout_message
        )
    )

    return app


async def run_bot():

    print("=== RUN_BOT START ===", flush=True)

    global application
    global BOT_LOOP

    BOT_LOOP = asyncio.get_running_loop()

    print("=== EVENT LOOP READY ===", flush=True)

    application = build_application()

    print("=== APPLICATION CREATED ===", flush=True)

    print("=== INITIALIZING TELEGRAM ===", flush=True)

    await application.initialize()

    print("=== TELEGRAM INITIALIZED ===", flush=True)

    print("=== STARTING TELEGRAM APPLICATION ===", flush=True)

    await application.start()

    print("=== TELEGRAM APPLICATION STARTED ===", flush=True)

    reviews_media_worker_task = asyncio.create_task(
        reviews_media_worker(application.bot),
        name="reviews-media-worker",
    )
    reviews_ingest_worker_task = asyncio.create_task(
        reviews_ingest_worker(),
        name="reviews-ingest-worker",
    )

    webhook_url = f"{RENDER_EXTERNAL_URL}/telegram"

    print(
        f"=== SETTING WEBHOOK: {webhook_url} ===",
        flush=True
    )

    await application.bot.set_webhook(
        url=webhook_url,
        secret_token=TELEGRAM_WEBHOOK_SECRET_TOKEN,
        drop_pending_updates=False,
    )

    info = await application.bot.get_webhook_info()

    print(
        "[WEBHOOK INFO] "
        f"allowed_updates={info.allowed_updates} "
        f"pending_update_count={info.pending_update_count} "
        f"last_error_date={info.last_error_date} "
        f"last_error={info.last_error_message}",
        flush=True,
    )

    print("=== WEBHOOK SET ===", flush=True)

    print("Telegram bot started", flush=True)
    print(f"Webhook: {webhook_url}", flush=True)

    BOT_READY.set()

    print("=== BOT READY ===", flush=True)

    await asyncio.Event().wait()

async def run_reviews_media_worker_only():
    application = build_application()

    try:
        await application.initialize()
        print("Telegram client initialized", flush=True)

        print("Reviews media worker started", flush=True)
        await reviews_media_worker(application.bot)

    finally:
        await application.shutdown()

def run_bot_loop():
    print("=== BOT THREAD START ===", flush=True)

    try:
        asyncio.run(run_bot())
    except Exception as error:
        print(
            f"=== BOT THREAD ERROR: {type(error).__name__}: {error}",
            flush=True
        )


# ============================================================
# FLASK
# ============================================================

flask_app = Flask(__name__)


@flask_app.get("/")
def index():
    return "Customer bot is running"


@flask_app.get("/health")
def health():
    return jsonify({
        "status": "ok",
        "bot_ready": BOT_READY.is_set(),
    })


def process_pending_telegram_update(data):
    if not BOT_READY.wait(timeout=120):
        print(
            "Команда Telegram не обработана: "
            "бот не запустился за 120 секунд.",
            flush=True,
        )
        return

    try:
        update = Update.de_json(
            data,
            application.bot,
        )
        
        message = update.effective_message

        if message:
            print(
                "[UPDATE DEBUG] "
                f"update_id={update.update_id} "
                f"message_id={message.message_id} "
                f"chat_type={message.chat.type} "
                f"chat_id={message.chat_id} "
                f"thread_id={message.message_thread_id} "
                f"text={bool(message.text)} "
                f"caption={bool(message.caption)} "
                f"photo={bool(message.photo)} "
                f"photo_sizes={len(message.photo) if message.photo else 0} "
                f"video={bool(message.video)} "
                f"document={bool(message.document)} "
                f"media_group_id={message.media_group_id} "
                f"has_animation={bool(message.animation)}",
                flush=True,
            )
        else:
            print(
                "[UPDATE DEBUG] "
                f"update_id={update.update_id} "
                f"keys={sorted(data.keys())} "
                "effective_message=None",
                flush=True,
            )

        future = asyncio.run_coroutine_threadsafe(
            application.process_update(update),
            BOT_LOOP,
        )

        future.result(timeout=50)

    except Exception as error:
        print(
            f"Ошибка обработки команды Telegram: {error}",
            flush=True,
        )


def _reviews_message_has_supported_content(message):
    if not isinstance(message, dict):
        return False

    text = message.get("text")
    caption = message.get("caption")
    photo = message.get("photo")
    video = message.get("video")

    return (
        (isinstance(text, str) and bool(text.strip()))
        or (isinstance(caption, str) and bool(caption.strip()))
        or (isinstance(photo, list) and bool(photo))
        or (isinstance(video, dict) and bool(video))
    )


@flask_app.post("/telegram")
def telegram_webhook():
    received_secret = request.headers.get(
        "X-Telegram-Bot-Api-Secret-Token",
        ""
    )

    if not secrets.compare_digest(
        received_secret,
        TELEGRAM_WEBHOOK_SECRET_TOKEN
    ):
        return jsonify({
            "status": "unauthorized"
        }), 403

    try:
        data = request.get_json(force=True)

        if not isinstance(data, dict):
            return jsonify({"status": "invalid_payload"}), 400

        print(
            "[WEBHOOK RECEIVED] Telegram request reached Flask",
            flush=True,
        )

        message = data.get("message")
        if isinstance(message, dict):
            chat = message.get("chat")

            is_review = (
                isinstance(chat, dict)
                and str(chat.get("id")) == REVIEWS_INGEST_CHAT_ID
                and message.get("message_thread_id") == REVIEWS_INGEST_THREAD_ID
            )

            if is_review:
                if not _reviews_message_has_supported_content(message):
                    print(
                        f"[REVIEWS IGNORED] "
                        f"update_id={data.get('update_id')} "
                        f"reason=unsupported_message",
                        flush=True,
                    )

                    return jsonify({
                        "status": "review_ignored"
                    }), 200

                try:
                    status, response_body = forward_review_to_site(data)

                    print(
                        f"[REVIEWS FORWARDED] "
                        f"update_id={data.get('update_id')} "
                        f"HTTP {status} "
                        f"response={response_body[:300]}",
                        flush=True,
                    )

                    return jsonify({
                        "status": "review_accepted"
                    }), 200

                except Exception as error:
                    print(
                        "[REVIEWS FORWARD FAILED] "
                        f"update_id={data.get('update_id')} "
                        f"error={error}",
                        flush=True,
                    )

                    return jsonify({
                        "status": "review_forward_failed"
                    }), 503

        threading.Thread(
            target=process_pending_telegram_update,
            args=(data,),
            daemon=True,
        ).start()

        print(
            "[WEBHOOK RESPONSE] Flask returning HTTP 200",
            flush=True,
        )

        return jsonify({
            "status": "accepted"
        }), 200

    except Exception as error:
        print("Webhook error:", error)

        return jsonify({
            "status": "error"
        }), 500


# ============================================================
# ЗАПУСК
# ============================================================

if __name__ == "__main__":

    if os.environ.get("REVIEWS_MEDIA_WORKER_ONLY") == "1":
        print(
            "REVIEWS_MEDIA_WORKER_ONLY is ignored: single Render Web "
            "Service must keep Flask webhook and both review workers running",
            flush=True,
        )

    bot_thread = threading.Thread(
        target=run_bot_loop,
        daemon=True,
    )

    bot_thread.start()

    flask_app.run(
        host="0.0.0.0",
        port=PORT,
        threaded=True,
    )