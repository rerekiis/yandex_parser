"""
Yandex Maps Reviews Parser
==========================
Парсит отзывы с Yandex Maps через перехват API запросов (fetchReviews).

Реальная структура API ответа (fetchReviews):
{
  "data": {
    "reviews": [
      {
        "reviewId": "FaNJCMhc6MfhPqvdX2C5qWxzYXBuCRK0",
        "businessId": "6992377255",
        "author": {
          "name": "Али Танирбергенов",
          "avatarUrl": "https://avatars.mds.yandex.net/get-yapic/.../{size}",
          "publicId": "dga6ca4zz8qtwk1f99trrejpdr",
          "professionLevel": "Знаток города 3 уровня"
        },
        "text": "...",
        "rating": 5,
        "updatedTime": "2022-01-25T07:48:56.038Z",   <- ISO строка
        "reactions": {"likes": 3, "dislikes": 0},
        "photos": [],
        "videos": []
      }
    ],
    "params": {"page": 2, "totalPages": 10, "count": 497}
  }
}

Ссылки:
  Профиль автора: https://yandex.com/maps/user/{publicId}
  Ссылка на отзыв: https://yandex.com/maps/org/{business_id}/reviews/?reviewId={reviewId}
  Аватар: {avatarUrl}.replace('{size}', 'islands-68')
"""

import asyncio
import json
import logging
import os
import random
import re
import sys
import argparse
import warnings
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

import aiomysql
from playwright.async_api import async_playwright, Page, Response
from playwright_stealth import Stealth
from dotenv import load_dotenv

warnings.filterwarnings("ignore", category=Warning)
load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[logging.StreamHandler(sys.stdout)]
)
logger = logging.getLogger("yandex_parser")


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

class DatabaseManager:
    def __init__(self, pool):
        self.pool = pool

    async def init_tables(self):
        """Создаёт таблицы если не существуют."""
        queries = [
            """CREATE TABLE IF NOT EXISTS locations (
                id              INT AUTO_INCREMENT PRIMARY KEY,
                location_id     VARCHAR(255) UNIQUE NOT NULL,
                location_name   VARCHAR(512),
                rating          DECIMAL(3,1),
                review_count    INT DEFAULT 0,
                photo_url       TEXT,
                last_update     DATETIME DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",

            """CREATE TABLE IF NOT EXISTS authors (
                id              INT AUTO_INCREMENT PRIMARY KEY,
                profile_id      VARCHAR(255) UNIQUE NOT NULL,  -- publicId из API
                author_name     VARCHAR(512),
                profile_link    VARCHAR(512),                  -- https://yandex.com/maps/user/{publicId}
                profile_img     TEXT                           -- avatarUrl с заменой {size}
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;""",

            """CREATE TABLE IF NOT EXISTS reviews (
                id              INT AUTO_INCREMENT PRIMARY KEY,
                review_id       VARCHAR(255) UNIQUE NOT NULL,  -- reviewId из API (не хэш!)
                sys_location_id INT,
                sys_author_id   INT,
                content         TEXT,
                rating          TINYINT,
                likes           INT DEFAULT 0,
                dislikes        INT DEFAULT 0,
                review_date     DATETIME,
                review_link     VARCHAR(512),
                photo_urls      TEXT,                          -- JSON массив URL фото вложений
                created_at      DATETIME DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (sys_location_id) REFERENCES locations(id) ON DELETE CASCADE,
                FOREIGN KEY (sys_author_id)   REFERENCES authors(id)   ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;"""
        ]
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                for q in queries:
                    await cur.execute(q)
        logger.info("Таблицы БД инициализированы.")

    async def save_location(self, loc_id: str, name: str) -> int:
        """Upsert локации, возвращает sys id."""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "INSERT INTO locations (location_id, location_name) VALUES (%s, %s) "
                    "ON DUPLICATE KEY UPDATE location_name=VALUES(location_name)",
                    (loc_id, name)
                )
                await cur.execute("SELECT id FROM locations WHERE location_id = %s", (loc_id,))
                row = await cur.fetchone()
                return row[0]

    async def update_location_stats(self, sys_loc_id: int, rating: float, review_count: int, photo_url: str):
        """Обновляет рейтинг, кол-во отзывов и фото локации."""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "UPDATE locations SET rating=%s, review_count=%s, photo_url=%s WHERE id=%s",
                    (rating, review_count, photo_url, sys_loc_id)
                )

    async def save_author(self, data: dict) -> int:
        """Upsert автора, возвращает sys id."""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    """INSERT INTO authors (profile_id, author_name, profile_link, profile_img)
                       VALUES (%s, %s, %s, %s)
                       ON DUPLICATE KEY UPDATE
                           author_name  = VALUES(author_name),
                           profile_link = VALUES(profile_link),
                           profile_img  = VALUES(profile_img)""",
                    (data['profile_id'], data['author_name'],
                     data['profile_link'], data['profile_img'])
                )
                await cur.execute(
                    "SELECT id FROM authors WHERE profile_id = %s", (data['profile_id'],)
                )
                row = await cur.fetchone()
                return row[0]

    async def save_review(self, data: dict, sys_loc_id: int, sys_auth_id: int) -> bool:
        """Сохраняет отзыв. Возвращает True если новый, False если дубликат."""
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                try:
                    result = await cur.execute(
                        """INSERT IGNORE INTO reviews
                           (review_id, sys_location_id, sys_author_id, content, rating,
                            likes, dislikes, review_date, review_link, photo_urls)
                           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                        (
                            data['review_id'],
                            sys_loc_id,
                            sys_auth_id,
                            data['content'],
                            data['rating'],
                            data['likes'],
                            data['dislikes'],
                            data['review_date'],
                            data.get('review_link'),
                            data.get('photo_urls'),
                        )
                    )
                    return result == 1  # 1 = inserted, 0 = ignored (duplicate)
                except Exception as e:
                    logger.error(f"Ошибка сохранения отзыва {data.get('review_id')}: {e}")
                    return False

    async def review_exists(self, review_id: str) -> bool:
        async with self.pool.acquire() as conn:
            async with conn.cursor() as cur:
                await cur.execute(
                    "SELECT 1 FROM reviews WHERE review_id = %s LIMIT 1", (review_id,)
                )
                return await cur.fetchone() is not None


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

class YandexParser:

    AVATAR_SIZE = "islands-68"

    def __init__(self, db: DatabaseManager, url: str, location_id: str,
                 location_name: str, headless: bool = True):
        self.db = db
        self.url = url
        self.location_id = location_id
        self.location_name = location_name
        self.headless = headless

        self.processed_ids: set = set()
        self.is_running = True
        self.sys_loc_id: Optional[int] = None
        self.total_pages: Optional[int] = None
        self.current_page: int = 0
        self.save_count: int = 0
        self.skip_count: int = 0

        # Извлекаем business_id из URL для построения ссылок на отзывы
        match = re.search(r'/org/[^/]+/(\d+)', url)
        self.business_id = match.group(1) if match else self.location_id

    # ------------------------------------------------------------------
    # Утилиты
    # ------------------------------------------------------------------

    def _parse_avatar_url(self, avatar_url: str) -> str:
        """Заменяет плейсхолдер {size} в URL аватара."""
        if not avatar_url:
            return ''
        return avatar_url.replace('{size}', self.AVATAR_SIZE)

    def _parse_date(self, time_str: str) -> Optional[str]:
        """
        Парсит дату из ISO строки: '2022-01-25T07:48:56.038Z'
        Возвращает строку в формате MySQL DATETIME.
        """
        if not time_str:
            return None
        try:
            # Python 3.11+ поддерживает Z напрямую, для 3.10- заменяем
            dt = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
            return dt.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            try:
                # Fallback: unix timestamp (иногда бывает число)
                ts = float(time_str)
                if ts > 1e10:
                    ts /= 1000
                return datetime.fromtimestamp(ts).strftime('%Y-%m-%d %H:%M:%S')
            except Exception:
                return None

    def _make_review_link(self, review_id: str) -> str:
        """Строит ссылку на отзыв."""
        return f"https://yandex.com/maps/org/{self.business_id}/reviews/?reviewId={review_id}"

    def _extract_photo_urls(self, photos: list) -> Optional[str]:
        """
        Извлекает URL фото из массива photos.
        Возвращает JSON-строку или None если фото нет.
        """
        urls = []
        for photo in photos:
            if isinstance(photo, dict):
                # Yandex обычно даёт urlTemplate или url
                url = (photo.get('urlTemplate') or
                       photo.get('url') or
                       photo.get('thumbnailUrl') or
                       photo.get('previewUrl') or '')
                if url:
                    # Если есть размерный плейсхолдер
                    url = url.replace('{size}', 'L').replace('{width}x{height}', '800x600')
                    urls.append(url)
        return json.dumps(urls, ensure_ascii=False) if urls else None

    # ------------------------------------------------------------------
    # API Response Handler
    # ------------------------------------------------------------------

    async def handle_response(self, response: Response):
        """Перехватывает ответы fetchReviews API."""
        if 'fetchReviews' not in response.url:
            return
        if response.status != 200:
            return

        try:
            body = await response.json()
        except Exception:
            return

        data = body.get('data', {})
        reviews = data.get('reviews', [])
        params = data.get('params', {})

        # Обновляем информацию о пагинации
        if params:
            self.total_pages = params.get('totalPages', self.total_pages)
            self.current_page = params.get('page', self.current_page)
            logger.info(
                f"API: страница {self.current_page}/{self.total_pages}, "
                f"получено {len(reviews)} отзывов"
            )

        for item in reviews:
            review_id = item.get('reviewId')
            if not review_id:
                continue
            if review_id in self.processed_ids:
                self.skip_count += 1
                continue

            # Проверяем в БД (на случай повторного запуска)
            if await self.db.review_exists(review_id):
                self.processed_ids.add(review_id)
                self.skip_count += 1
                continue

            self.processed_ids.add(review_id)
            await self._save_review_from_api(item)

    async def _save_review_from_api(self, item: dict):
        """Сохраняет один отзыв из API ответа."""
        author = item.get('author', {})

        # --- Автор ---
        public_id = author.get('publicId', '')
        if not public_id:
            # Анонимный автор - не сохраняем (или можно генерить уникальный ID)
            logger.debug("Отзыв без publicId, пропускаем")
            return

        author_data = {
            'profile_id':   public_id,
            'author_name':  author.get('name', 'Unknown'),
            'profile_link': f"https://yandex.com/maps/user/{public_id}",
            'profile_img':  self._parse_avatar_url(author.get('avatarUrl', '')),
        }

        # --- Дата ---
        review_date = self._parse_date(
            item.get('updatedTime') or item.get('createdTime') or item.get('time', '')
        )

        # --- Реакции ---
        reactions = item.get('reactions', {})
        likes = reactions.get('likes', 0) or 0
        dislikes = reactions.get('dislikes', 0) or 0

        # --- Фото вложения ---
        photo_urls = self._extract_photo_urls(item.get('photos', []))

        # --- Текст ---
        text = item.get('text', '') or ''

        # --- Сохраняем ---
        try:
            sys_auth_id = await self.db.save_author(author_data)
            inserted = await self.db.save_review(
                {
                    'review_id':   item['reviewId'],
                    'content':     text,
                    'rating':      item.get('rating', 0),
                    'likes':       likes,
                    'dislikes':    dislikes,
                    'review_date': review_date,
                    'review_link': self._make_review_link(item['reviewId']),
                    'photo_urls':  photo_urls,
                },
                self.sys_loc_id,
                sys_auth_id
            )
            if inserted:
                self.save_count += 1
                logger.info(
                    f"[+] {author.get('name', '?')} | "
                    f"Rating:{item.get('rating', '?')} | "
                    f"Likes:{likes} | "
                    f"{review_date or '?'} | "
                    f"ID: {item['reviewId'][:12]}..."
                )
        except Exception as e:
            logger.error(f"Ошибка при сохранении отзыва {item.get('reviewId')}: {e}")

    # ------------------------------------------------------------------
    # Location stats from DOM
    # ------------------------------------------------------------------

    async def _extract_location_stats(self, page: Page):
        """Извлекает рейтинг, кол-во отзывов и фото здания из DOM."""
        try:
            stats = await page.evaluate(r"""() => {
                const result = {rating: null, review_count: null, photo_url: null};

                // Рейтинг
                let ratingEl = document.querySelector(
                    '.business-summary-rating-badge-view__rating-value, ' +
                    '[class*="rating-value"], ' +
                    '.business-rating-badge-view__rating-text, ' +
                    '[class*="business-rating-amount"], ' +
                    'span[itemprop="ratingValue"], ' +
                    'meta[itemprop="ratingValue"]'
                );
                let ratingVal = null;
                if (ratingEl) {
                    ratingVal = ratingEl.innerText || ratingEl.content;
                }
                if (!ratingVal) {
                    // Fallback: ищем элемент содержащий ровно одно дробное число (например "5,0" или "4.8")
                    const badBadges = Array.from(document.querySelectorAll('span, div')).filter(el =>
                        el.childNodes.length === 1 &&
                        el.innerText &&
                        el.innerText.trim().match(/^\d[,.]\d$/)
                    );
                    if (badBadges.length > 0) ratingVal = badBadges[0].innerText.trim();
                }

                if (ratingVal) {
                    const strVal = String(ratingVal).trim();
                    // Попробуем найти значение вида 5,0 или 4.8 внутри текста
                    const formatMatch = strVal.match(/([1-5])[,.]([0-9])/);
                    let val = null;
                    
                    if (formatMatch) {
                        val = parseFloat(formatMatch[1] + '.' + formatMatch[2]);
                    } else {
                        val = parseFloat(strVal.replace(',', '.'));
                    }

                    if (!isNaN(val) && val >= 1.0 && val <= 5.0) {
                        result.rating = val;
                    }
                }

                // Кол-во отзывов
                const countEl = document.querySelector(
                    '.business-summary-rating-badge-view__rating-count, ' +
                    '[class*="rating-count"], ' +
                    '.business-rating-amount-view, ' +
                    '[class*="rating-amount"]'
                );
                if (countEl) {
                    const match = countEl.innerText.replace(/\s/g, '').match(/\d+/);
                    if (match) result.review_count = parseInt(match[0]);
                }

                // Фото здания
                let photoEl = document.querySelector(
                    'img[class*="business-card-gallery"], ' +
                    'img[class*="gallery-image"], ' +
                    '.business-card-media-view img, ' +
                    '[class*="photo-thumbnail"] img, ' +
                    '.orgpage-photos__photo img, ' +
                    '.media-grid img, ' +
                    'div[class*="photos-"] img'
                );
                if (photoEl && photoEl.src && !photoEl.src.includes('data:image')) {
                    result.photo_url = photoEl.src;
                } else {
                    const metaImg = document.querySelector('meta[property="og:image"]');
                    if (metaImg && metaImg.content) result.photo_url = metaImg.content;
                }

                return result;
            }""")
            return stats
        except Exception as e:
            logger.debug(f"Ошибка извлечения статистики локации: {e}")
            return {}

    # ------------------------------------------------------------------
    # Scroll
    # ------------------------------------------------------------------

    async def _scroll_reviews(self, page: Page):
        """Прокручивает список отзывов вниз."""
        await page.evaluate("""() => {
            // Пробуем найти контейнер скролла отзывов
            const selectors = [
                '.scroll__container',
                '.sidebar-panel-layout__content',
                '.business-reviews-card-view',
                '[class*="reviews-view__content"]',
            ];
            let scrolled = false;
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el && el.scrollHeight > el.clientHeight) {
                    el.scrollTop += 2500;
                    scrolled = true;
                    break;
                }
            }
            if (!scrolled) window.scrollBy(0, 2000);
        }""")

    # ------------------------------------------------------------------
    # Main run loop
    # ------------------------------------------------------------------

    async def run(self):
        """Основной запуск парсера."""
        # Сохраняем локацию
        self.sys_loc_id = await self.db.save_location(self.location_id, self.location_name)
        logger.info(f"Локация: {self.location_name} (sys_id={self.sys_loc_id})")

        async with async_playwright() as p:
            browser = await p.chromium.launch(
                headless=self.headless,
                args=[
                    '--no-sandbox',
                    '--disable-blink-features=AutomationControlled',
                ]
            )
            context = await browser.new_context(
                viewport={'width': 1920, 'height': 1080},
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                locale='ru-RU',
            )
            page = await context.new_page()

            try:
                await Stealth().apply_stealth_async(page)
            except Exception as e:
                logger.warning(f"Stealth не применён: {e}")

            # Слушатель API ответов — ставим ДО goto
            page.on("response", self.handle_response)

            logger.info(f"Открываю страницу: {self.url}")
            try:
                await page.goto(self.url, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                logger.error(f"Ошибка загрузки страницы: {e}")
                await browser.close()
                return

            # Проверка капчи
            await asyncio.sleep(3)
            if "captcha" in page.url or await page.query_selector(".smart-captcha, #captcha"):
                logger.warning("КАПЧА! Жди решения вручную...")
                if self.headless:
                    logger.error("В headless режиме капчу не решить. Запусти без --headless.")
                    await browser.close()
                    return
                # Ждём пока не уйдёт капча
                for _ in range(60):
                    if "captcha" not in page.url:
                        break
                    await asyncio.sleep(2)

            # Ждём загрузки контента
            await asyncio.sleep(4)

            # Извлекаем статистику локации
            stats = await self._extract_location_stats(page)
            if stats.get('rating') or stats.get('review_count'):
                await self.db.update_location_stats(
                    self.sys_loc_id,
                    stats.get('rating'),
                    stats.get('review_count', 0),
                    stats.get('photo_url', '')
                )
                logger.info(
                    f"Локация: рейтинг={stats.get('rating')}, "
                    f"отзывов={stats.get('review_count')}"
                )

            # Скролл для загрузки всех страниц отзывов
            logger.info("Начинаю скроллинг для загрузки отзывов...")
            idle_scrolls = 0
            max_idle = 20  # Максимум "пустых" скроллов без новых отзывов

            while self.is_running:
                old_count = len(self.processed_ids)

                await self._scroll_reviews(page)
                await asyncio.sleep(random.uniform(2.0, 3.5))

                if len(self.processed_ids) > old_count:
                    idle_scrolls = 0
                    logger.info(
                        f"Прогресс: {self.save_count} новых | "
                        f"{self.skip_count} дублей | "
                        f"страница {self.current_page}/{self.total_pages or '?'}"
                    )
                else:
                    idle_scrolls += 1

                # Проверяем условия остановки
                if self.total_pages and self.current_page >= self.total_pages:
                    logger.info("Все страницы отзывов загружены.")
                    break
                if idle_scrolls >= max_idle:
                    logger.info(f"Нет новых отзывов после {max_idle} скроллов. Завершаю.")
                    break

            logger.info(
                f"\n{'='*50}\n"
                f"Готово!\n"
                f"  Новых отзывов сохранено: {self.save_count}\n"
                f"  Дублей пропущено:        {self.skip_count}\n"
                f"  Всего обработано ID:      {len(self.processed_ids)}\n"
                f"{'='*50}"
            )
            await browser.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Yandex Maps Reviews Parser",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Примеры:
  python main.py --location-id 6992377255 --location-name "Казына Семей"
  python main.py --url "https://yandex.com/maps/org/qazyna/6992377255/reviews/..." \\
                 --location-id 6992377255 --location-name "Казына"
  python main.py --init-db
        """
    )
    parser.add_argument(
        "--url",
        help="URL страницы отзывов Yandex Maps",
        default=os.getenv('TARGET_URL')
    )
    parser.add_argument(
        "--location-id",
        help="ID локации (business ID из URL)",
        default=os.getenv('LOCATION_ID')
    )
    parser.add_argument(
        "--location-name",
        help="Название локации для записи в БД",
        default=os.getenv('LOCATION_NAME', 'Unknown')
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Headless режим (без окна браузера)",
        default=os.getenv('HEADLESS_MODE', 'false').lower() == 'true'
    )
    parser.add_argument(
        "--init-db",
        action="store_true",
        help="Инициализировать схему БД и выйти"
    )
    return parser.parse_args()


async def main():
    args = parse_args()

    db_config = {
        'host':      os.getenv('DB_HOST', '127.0.0.1'),
        'port':      int(os.getenv('DB_PORT', 3306)),
        'user':      os.getenv('DB_USER', 'root'),
        'password':  os.getenv('DB_PASSWORD', ''),
        'db':        os.getenv('DB_NAME', 'reviews_db'),
        'charset':   os.getenv('DB_CHARSET', 'utf8mb4'),
        'autocommit': True,
    }

    pool = None
    try:
        pool = await aiomysql.create_pool(**db_config)
        db = DatabaseManager(pool)
        await db.init_tables()

        if args.init_db:
            logger.info("БД инициализирована.")
            if not args.url and not args.location_id:
                return

        # Строим URL если не задан явно
        url = args.url
        location_id = args.location_id

        if not url and not location_id:
            logger.error(
                "Нужно указать --url или --location-id.\n"
                "Пример: python main.py --location-id 6992377255 --location-name 'Казына'"
            )
            return

        # Если задан только location-id — строим URL
        if not url and location_id:
            url = f"https://yandex.com/maps/org/{location_id}/reviews/?tab=reviews"

        # Если нет location_id — берём из URL
        if not location_id and url:
            match = re.search(r'/org/[^/]+/(\d+)', url)
            location_id = match.group(1) if match else 'UNKNOWN'

        parser = YandexParser(
            db=db,
            url=url,
            location_id=location_id,
            location_name=args.location_name,
            headless=args.headless,
        )
        await parser.run()

    except KeyboardInterrupt:
        logger.info("Прерван пользователем.")
    except Exception as e:
        logger.error(f"Критическая ошибка: {e}", exc_info=True)
    finally:
        if pool:
            pool.close()
            await pool.wait_closed()


if __name__ == "__main__":
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    asyncio.run(main())
