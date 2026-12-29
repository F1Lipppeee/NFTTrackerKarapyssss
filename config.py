import os

BOT_TOKEN = os.getenv("BOT_TOKEN", "")
WEBAPP_URL = os.getenv("WEBAPP_URL", "").rstrip("/")  # публичный HTTPS-адрес сервиса
DB_PATH = os.getenv("DB_PATH", "data/sniper.db")      # на хостинге укажите путь на постоянном диске
PORT = int(os.getenv("PORT", "8000"))

# slug -> стартовый номер. Это только подсказка: при первом запуске парсер
# сам находит последний выпущенный номер и дальше хранит позицию в БД.
COLLECTIONS = {
    "IceCream": 250000,
    "SwagBag": 200000,
    "SnoopDogg": 500000,
}

# оформление фильтра в Mini App
COLLECTION_META = {
    "IceCream": {"title": "Ice Cream", "icon": "🍦", "color": "#FCECE4"},
    "SwagBag": {"title": "Swag Bag", "icon": "🎒", "color": "#E8F0FC"},
    "SnoopDogg": {"title": "Snoop Dogg", "icon": "🐶", "color": "#F1EBFA"},
}

CHECK_INTERVAL = 1.5      # сек между проверками одной коллекции
HOLE_PROBE_EVERY = 20     # раз в N промахов заглянуть на несколько номеров вперёд
TRIAL_SECONDS = 24 * 3600
SUB_SECONDS = 30 * 24 * 3600
SUB_PRICE_STARS = 100
CLAIM_TTL = 180           # сек на нажатие «Написать в ЛС»
MAX_PENDING_CLAIMS = 3    # защита от скупки всей ленты одним пользователем
INIT_DATA_MAX_AGE = 24 * 3600

USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64; rv:131.0) Gecko/20100101 Firefox/131.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_6 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148",
]
