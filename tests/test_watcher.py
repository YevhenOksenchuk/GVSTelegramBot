import asyncio
import copy
from types import SimpleNamespace
from pathlib import Path

from bot import publisher
from bot.scraper import parse_channel_html
from bot.storage import Storage

HTML = (Path(__file__).parent / "channel_sample.html").read_text(encoding="utf-8")


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_photo(self, chat_id, photo, caption, parse_mode):
        self.sent.append((chat_id, caption))
        return SimpleNamespace(message_id=len(self.sent))

    async def pin_chat_message(self, chat_id, message_id, disable_notification=False):
        pass

    async def unpin_chat_message(self, chat_id, message_id=None):
        pass


def test_watcher_first_run_then_new_and_edited(tmp_path, monkeypatch):
    posts = parse_channel_html(HTML)
    sched = [p for p in posts if "1.1" in p.text and "електропостачання" in p.text][-1]
    feed = [p for p in posts if p.post_id < sched.post_id]

    async def fake_fetch(client, channel):
        return list(feed)

    monkeypatch.setattr(publisher, "fetch_posts", fake_fetch)
    monkeypatch.setattr(publisher, "kyiv_now", lambda: sched.posted_at.astimezone(publisher.KYIV))

    async def scenario():
        storage = Storage(str(tmp_path / "t.db"))
        await storage.open()
        await storage.add_chat(-100, "Канал", "channel", 1)
        await storage.add_chat(-200, "Група", "supergroup", 1)
        try:
            await _run(storage)
        finally:
            await storage.close()

    async def _run(storage):
        bot = FakeBot()
        w = publisher.Watcher(bot, storage, "x", 60)

        await w.check_once(None)            # перший запуск — нічого не шлемо
        assert bot.sent == []
        feed.append(sched)                  # новий пост з графіком
        await w.check_once(None)
        assert sorted(c for c, _ in bot.sent) == [-200, -100]
        await w.check_once(None)            # повторно не шлемо
        assert len(bot.sent) == 2
        sched.text = sched.text.replace("05:00 - 07:00", "06:00 - 07:00", 1)  # редагування
        await w.check_once(None)
        assert len(bot.sent) == 4 and "Оновлений" in bot.sent[-1][1]
        assert "1.1</b>" in bot.sent[-1][1] and "✏️" in bot.sent[-1][1]

        sched.text = sched.text.replace("Через постійні", "Внаслідок")  # правка без зміни годин
        await w.check_once(None)
        assert len(bot.sent) == 4

        repost = copy.copy(sched)                    # окремий пост «Оновлений графік», ті самі години
        repost.post_id = sched.post_id + 1
        repost.text = "Оновлений графік ГПВ на 9 жовтня.\n" + sched.text
        feed.append(repost)
        await w.check_once(None)
        assert len(bot.sent) == 4

        changed = copy.copy(repost)                  # новий пост зі зміненими годинами
        changed.post_id = repost.post_id + 1
        changed.text = repost.text.replace("2.1 09:00 - 11:00", "2.1 09:30 - 11:00")
        feed.append(changed)
        await w.check_once(None)
        assert len(bot.sent) == 6
        cap = bot.sent[-1][1]
        assert "🔄" in cap and "оновлено о" in cap and "09:30–11:00 · 17:00–19:00  ✏️" in cap

    asyncio.run(scenario())


def test_short_evening_update_is_published_and_repaired_after_deploy(tmp_path, monkeypatch):
    """Оновлення з 4 чергами: публікується одразу; пропущене старим кодом — допубліковується після оновлення бота."""
    from datetime import datetime
    from pathlib import Path

    from bot import publisher
    from bot.scraper import Post
    from bot.storage import Storage
    from tests.test_channel import FakeAlerts, FakeBot

    base = Path(__file__).parent
    morning = (base / "real_schedule_2dec.txt").read_text(encoding="utf-8")
    update = (base / "real_update_2dec.txt").read_text(encoding="utf-8")
    monkeypatch.setattr(publisher, "kyiv_now", lambda: datetime(2026, 12, 2, 21, 40, tzinfo=publisher.KYIV))
    feed = []

    async def fake_fetch(client, channel, before=None):
        return list(feed)

    monkeypatch.setattr(publisher, "fetch_posts", fake_fetch)
    alerts = FakeAlerts()
    monkeypatch.setattr(publisher, "ALERTS", alerts)
    t1 = datetime(2026, 12, 1, 20, 28, tzinfo=publisher.KYIV)
    t2 = datetime(2026, 12, 2, 21, 26, tzinfo=publisher.KYIV)

    async def scenario():
        storage = Storage(str(tmp_path / "t.db"))
        await storage.open()
        try:
            await storage.add_chat(-100, "Канал", "channel", 1)
            bot = FakeBot()
            w = publisher.Watcher(bot, storage, "x", 60, owner_ids=frozenset({1}))
            feed.append(Post(2101, morning, t1, "u2101"))
            await w.check_once(None)  # перший запуск — лише запам'ятати
            feed.append(Post(2104, update, t2, "u2104"))
            await w.check_once(None)
            assert len(bot.photos) == 1
            cap = bot.photos[0][1]
            assert "Оновлений графік ГПВ</b> — <b>2 грудня" in cap and "оновлено о 21:26" in cap
            assert "<b>2.1</b>  21:00–24:00" in cap and "<b>3.1</b>  22:00–24:00  ✏️" in cap
            assert "<b>1.1</b>  без відключень  ✏️" in cap  # 20:00–22:00 скасували
            assert "<b>1.2</b>  без відключень\n" in cap    # і так нічого не лишалось — не зміна
            assert alerts.sent == []

            # Як було на сервері: старий код зберіг пост «не графіком» і нічого не надіслав
            await storage.db.execute("UPDATE posts SET is_schedule=0 WHERE post_id=2104")
            await storage.db.execute("DELETE FROM sent_messages")
            await storage.db.commit()
            bot.photos.clear()
            assert await w.reparse_recent() == 1 and len(bot.photos) == 1
            assert "оновлено о 21:26" in bot.photos[0][1]
            assert await w.reparse_recent() == 0 and len(bot.photos) == 1
        finally:
            await storage.close()

    asyncio.run(scenario())
