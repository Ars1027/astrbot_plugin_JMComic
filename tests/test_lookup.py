import asyncio
import copy
import importlib
import io
import tempfile
import types
import unittest
from unittest import mock

from PIL import Image

from test_helpers import _Context, _FakeEvent, _FakePage, _install_astrbot_stubs


class _Image:
    def __init__(self, content):
        self.content = content

    @staticmethod
    def fromBytes(content):
        return _Image(content)


class _LookupEvent(_FakeEvent):
    def __init__(self, *args, message_obj=None, handlers=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.message_obj = message_obj
        self._handlers = handlers or {}

    def get_extra(self, key, default=None):
        if key == "handlers_parsed_params":
            return self._handlers
        return default

    def chain_result(self, chain):
        return chain


def _valid_cover(color=(20, 40, 60)):
    image = Image.new("RGB", (20, 30), color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class LookupTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        _install_astrbot_stubs()
        cls.main = importlib.import_module("main")
        cls.cards = importlib.import_module("album_card")

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.plugin = self.main.JMComicPlugin(
            context=_Context(),
            config={"download": {"download_base_dir": self.tmp.name}},
        )
        self.card_patch = mock.patch.object(
            self.cards.Comp, "Image", _Image, create=True
        )
        self.card_patch.start()
        self.addCleanup(self.card_patch.stop)

    async def _texts(self, operation):
        return [reply async for reply in operation]

    async def test_auto_recognizes_first_embedded_id_and_ignores_false_matches(self):
        card = mock.AsyncMock(return_value=self.main.MessageChain(chain=["card"]))
        with mock.patch.object(self.plugin, "_album_card", card):
            event = _LookupEvent(text="请看中文JM 12345，另一个 JM67890")
            replies = await self._texts(self.plugin.on_jm_message(event))
            self.assertEqual(len(replies), 1)
            card.assert_awaited_once_with("12345")
            self.assertTrue(event.stopped)

            card.reset_mock()
            for text, expected in (("lower jm 7", "7"), ("MiXeD Jm\t89", "89")):
                event = _LookupEvent(text=text)
                self.assertEqual(
                    len(await self._texts(self.plugin.on_jm_message(event))), 1
                )
                card.assert_awaited_once_with(expected)
                card.reset_mock()

            for text in ("abcJM123", "JM123def", "x_jm123", "123", "jm_123"):
                skipped = _LookupEvent(text=text)
                self.assertEqual(
                    await self._texts(self.plugin.on_jm_message(skipped)), []
                )
                self.assertFalse(skipped.stopped)

    async def test_auto_skips_commands_self_registered_handlers_acl_and_config(self):
        card = mock.AsyncMock(return_value=self.main.MessageChain(chain=["card"]))
        with mock.patch.object(self.plugin, "_album_card", card):
            cases = [
                _LookupEvent(text="/jm详情 JM123"),
                _LookupEvent(
                    text="JM123",
                    message_obj=types.SimpleNamespace(message_str="/jm详情 JM123"),
                ),
                _LookupEvent(text="JM123", handlers={"identify": {}}),
                _LookupEvent(
                    sender_id="bot",
                    text="JM123",
                    message_obj=types.SimpleNamespace(self_id="bot"),
                ),
            ]
            for event in cases:
                self.assertEqual(
                    await self._texts(self.plugin.on_jm_message(event)), []
                )
                self.assertFalse(event.stopped)
            denied = _LookupEvent(group_id="blocked", text="JM123")
            self.assertEqual(await self._texts(self.plugin.on_jm_message(denied)), [])
            self.assertFalse(denied.stopped)
            self.plugin.group_whitelist = {"allowed"}
            allowed = _LookupEvent(group_id="allowed", text="JM321")
            self.assertEqual(
                len(await self._texts(self.plugin.on_jm_message(allowed))), 1
            )
            card.assert_awaited_once_with("321")

            card.reset_mock()
            self.plugin.private_whitelist = {"allowed"}
            denied = _LookupEvent(sender_id="denied", text="JM123")
            self.assertEqual(await self._texts(self.plugin.on_jm_message(denied)), [])
            self.assertFalse(denied.stopped)
            self.plugin.auto_recognize_jm = False
            disabled = _LookupEvent(text="JM123")
            self.assertEqual(await self._texts(self.plugin.on_jm_message(disabled)), [])
            self.assertFalse(disabled.stopped)
            card.assert_not_awaited()

    async def test_auto_failure_is_silent_and_cancellation_propagates(self):
        failed = mock.AsyncMock(side_effect=RuntimeError("offline"))
        with mock.patch.object(self.plugin, "_album_card", failed):
            event = _LookupEvent(text="JM123")
            self.assertEqual(await self._texts(self.plugin.on_jm_message(event)), [])
            self.assertTrue(event.stopped)

        cancelled = mock.AsyncMock(side_effect=asyncio.CancelledError())
        with mock.patch.object(self.plugin, "_album_card", cancelled):
            with self.assertRaises(asyncio.CancelledError):
                await self._texts(self.plugin.on_jm_message(_LookupEvent(text="JM123")))

    async def test_album_card_fetches_detail_and_valid_cover_with_all_tags(self):
        cover = _valid_cover()
        album = types.SimpleNamespace(name="标题", tags=[f"tag{i}" for i in range(12)])
        with (
            mock.patch.object(
                self.main, "fetch_album_detail", new=mock.AsyncMock(return_value=album)
            ) as detail,
            mock.patch.object(
                self.main, "fetch_album_cover", new=mock.AsyncMock(return_value=cover)
            ) as fetch_cover,
        ):
            card = await self.plugin._album_card("123")
        detail.assert_awaited_once_with(self.plugin, "123")
        fetch_cover.assert_awaited_once_with(self.plugin, "123")
        self.assertEqual(card.chain[0].content, cover)
        self.assertIn("标题: 标题", card.chain[1].text)
        self.assertIn("ID: JM123", card.chain[1].text)
        self.assertIn("tag11", card.chain[1].text)
        self.assertIn("下载: /jm下载 123", card.chain[1].text)
        for unwanted in ("检测到", "识别到", "每日推荐", "来源:"):
            self.assertNotIn(unwanted, card.chain[1].text)
        self.assertNotIn("封面暂不可用", card.chain[1].text)

    def preview_client(self, count):
        photo = mock.MagicMock()
        photo.__len__.return_value = count
        photo.create_image_detail.side_effect = lambda i: types.SimpleNamespace(
            download_url=str(i), is_gif=True
        )
        client = mock.AsyncMock()
        client.__aenter__.return_value = client
        client.get_photo_detail.return_value = photo
        self.plugin._build_option = mock.Mock()
        self.plugin._build_option.return_value.new_jm_async_client.return_value = client
        return client

    async def test_card_samples_three_interior_pages_and_renders_in_reading_order(self):
        client = self.preview_client(10)
        colors = {"1": "red", "4": "lime", "8": "blue"}
        client.get_jm_image.side_effect = lambda url: types.SimpleNamespace(
            content=_valid_cover(colors[url])
        )
        album = types.SimpleNamespace(
            name="标题", tags=["a"], episode_list=[("77", "1", "")]
        )
        with (
            mock.patch.object(self.main, "fetch_album_detail", return_value=album),
            mock.patch.object(
                self.main, "fetch_album_cover", return_value=_valid_cover("white")
            ),
            mock.patch.object(
                self.cards.random, "sample", return_value=[8, 1, 4]
            ) as sample,
        ):
            card = await self.plugin._album_card("123")
        sample.assert_called_once_with(range(1, 9), 3)
        client.get_photo_detail.assert_awaited_once_with("77", fetch_album=False)
        self.assertEqual(client.get_jm_image.await_count, 3)
        client.__aexit__.assert_awaited_once()
        self.assertEqual(len(card.chain), 2)
        self.assertEqual(
            card.chain[1].text, "标题: 标题\nID: JM123\n标签: a\n下载: /jm下载 123"
        )
        with Image.open(io.BytesIO(card.chain[0].content)) as image:
            self.assertEqual(image.format, "JPEG")
            for (x, y), expected in zip(
                [(1, 1), (3, 1), (1, 3), (3, 3)],
                [(255, 255, 255), (255, 0, 0), (0, 255, 0), (0, 0, 255)],
            ):
                pixel = image.getpixel((image.width * x // 4, image.height * y // 4))
                self.assertTrue(all(abs(a - b) < 4 for a, b in zip(pixel, expected)))

    async def test_short_chapter_partial_failure_and_cover_fallback(self):
        cover = _valid_cover()
        client = self.preview_client(3)
        client.get_jm_image.side_effect = [
            RuntimeError("offline"),
            types.SimpleNamespace(content=_valid_cover("red")),
        ]
        content = await self.cards.album_preview(self.plugin, "77", cover)
        self.assertEqual(client.get_jm_image.await_count, 2)
        with Image.open(io.BytesIO(content)) as image:
            self.assertGreater(image.width, image.height)
        client.get_jm_image.side_effect = lambda _: types.SimpleNamespace(
            content=b"bad"
        )
        self.assertEqual(
            await self.cards.album_preview(self.plugin, "77", cover), cover
        )
        client.get_photo_detail.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.cards.album_preview(self.plugin, "77", cover)

    async def test_single_search_and_ranking_add_image_without_changing_text(self):
        album = types.SimpleNamespace(episode_list=[("77", "1", "")], tags=["a", "b"])
        page = _FakePage([("123", "单本", [])], total=1)
        page.album = album
        self.plugin._fetch_search_page = mock.AsyncMock(return_value=page)
        self.plugin._fetch_ranking_page = mock.AsyncMock(return_value=page)
        self.plugin._album_image = mock.AsyncMock(return_value=_valid_cover())
        with mock.patch.object(self.main, "fetch_album_detail") as detail:
            for handler, text, header in (
                (self.plugin.search, "/jm搜索 单本", "JMComic 搜索: 单本"),
                (self.plugin.ranking, "/jm热门", "JMComic 热门榜: 周榜 / 全部"),
            ):
                replies = await self._texts(handler(_LookupEvent(text=text)))
                image, body = replies[0]
                self.assertEqual(image.content, _valid_cover())
                self.assertEqual(
                    body.text, header + " (第 1/1 页)\n1. JM123  单本\n   标签: a, b"
                )
            detail.assert_not_awaited()
        self.plugin._album_image.assert_awaited_with("123", "77")

        del page.album
        self.plugin.search_enrich_tags = False
        with mock.patch.object(self.main, "fetch_album_detail", return_value=album):
            replies = await self._texts(
                self.plugin.search(_LookupEvent(text="/jm搜索 单本"))
            )
        self.assertIn("标签: -", replies[0][-1].text)

    async def test_multi_result_never_fetches_previews_even_with_page_size_one(self):
        self.plugin.search_page_size = 1
        self.plugin._fetch_search_page = mock.AsyncMock(
            return_value=_FakePage([("1", "a", ["t"]), ("2", "b", ["t"])])
        )
        self.plugin._album_image = mock.AsyncMock()
        first = await self._texts(self.plugin.search(_LookupEvent(text="/jm搜索 多本")))
        last = await self._texts(self.plugin.more(_LookupEvent(text="/jm更多")))
        self.assertIn("JM1", first[0].text)
        self.assertIn("JM2", last[0].text)
        self.plugin._album_image.assert_not_awaited()

    async def test_cover_invalid_or_network_failure_becomes_unavailable_text(self):
        album = types.SimpleNamespace(name="标题", tags=["a", "b"])
        with (
            mock.patch.object(
                self.main, "fetch_album_detail", new=mock.AsyncMock(return_value=album)
            ),
            mock.patch.object(
                self.main,
                "fetch_album_cover",
                new=mock.AsyncMock(return_value=b"not-an-image"),
            ),
        ):
            card = await self.plugin._album_card("123")
        self.assertIn("封面暂不可用", card.chain[-1].text)

        with (
            mock.patch.object(
                self.main, "fetch_album_detail", new=mock.AsyncMock(return_value=album)
            ),
            mock.patch.object(
                self.main,
                "fetch_album_cover",
                new=mock.AsyncMock(side_effect=RuntimeError("offline")),
            ),
        ):
            card = await self.plugin._album_card("123")
        self.assertIn("封面暂不可用", card.chain[-1].text)

    async def test_identify_requires_bare_ascii_argument_and_detail_keeps_embedded_extraction(
        self,
    ):
        card = mock.AsyncMock(return_value=self.main.MessageChain(chain=["card"]))
        with mock.patch.object(self.plugin, "_album_card", card):
            replies = await self._texts(
                self.plugin.identify(_LookupEvent(text="/jm识别 jm 123"))
            )
            self.assertEqual(len(replies), 1)
            card.assert_awaited_once_with("123")
            for text in ("/jm识别 hello JM123", "/jm识别 JM123x", "/jm识别"):
                self.assertIn(
                    "用法",
                    (await self._texts(self.plugin.identify(_LookupEvent(text=text))))[
                        0
                    ].text,
                )

            card.reset_mock()
            replies = await self._texts(
                self.plugin.detail(_LookupEvent(text="/jminfo see JM456 now"))
            )
            card.assert_awaited_once_with("456")
            self.assertEqual(len(replies), 1)

    async def test_explicit_commands_work_with_auto_disabled_and_obey_acl(self):
        self.plugin.auto_recognize_jm = False
        card = mock.AsyncMock(return_value=self.main.MessageChain(chain=["card"]))
        with mock.patch.object(self.plugin, "_album_card", card):
            self.assertEqual(
                len(
                    await self._texts(
                        self.plugin.identify(_LookupEvent(text="/jm识别 123"))
                    )
                ),
                1,
            )
            self.assertEqual(
                len(
                    await self._texts(
                        self.plugin.detail(_LookupEvent(text="/jm详情 123"))
                    )
                ),
                1,
            )
        self.plugin.private_whitelist = {"allowed"}
        for operation, command in (
            (self.plugin.identify, "/jm识别 123"),
            (self.plugin.detail, "/jm详情 123"),
        ):
            event = _LookupEvent(sender_id="denied", text=command)
            replies = await self._texts(operation(event))
            self.assertIn("白名单", replies[0].text)

    async def test_missing_title_is_an_explicit_card_error(self):
        with mock.patch.object(
            self.main,
            "fetch_album_detail",
            new=mock.AsyncMock(return_value=types.SimpleNamespace(name="", tags=[])),
        ):
            replies = await self._texts(
                self.plugin.detail(_LookupEvent(text="/jm详情 123"))
            )
        self.assertIn("缺少标题", replies[0].text)

    async def test_explicit_command_errors_are_visible_and_do_not_touch_daily_state(
        self,
    ):
        recommendation = importlib.import_module("recommendation")
        self.plugin.recommendation.state = recommendation.DailyPick(
            "2026-09-28",
            "99",
            title="existing",
            attempted_targets=["a"],
            sent_targets=["a"],
        )
        self.plugin.recommendation.cache_dir.mkdir(parents=True, exist_ok=True)
        marker = self.plugin.recommendation.cache_dir / "marker.jpg"
        marker.write_bytes(b"keep")
        self.plugin.get_kv_data = mock.AsyncMock()
        self.plugin.put_kv_data = mock.AsyncMock()
        before = copy.deepcopy(
            (
                dict(self.plugin.tasks),
                dict(self.plugin.query_sessions),
                self.plugin.recommendation.state,
                marker.read_bytes(),
            )
        )
        with mock.patch.object(
            self.plugin,
            "_album_card",
            new=mock.AsyncMock(side_effect=RuntimeError("offline")),
        ):
            identify = await self._texts(
                self.plugin.identify(_LookupEvent(text="/jm识别 123"))
            )
            detail = await self._texts(
                self.plugin.detail(_LookupEvent(text="/jm详情 123"))
            )
        self.assertIn("offline", identify[0].text)
        self.assertIn("offline", detail[0].text)
        with (
            mock.patch.object(
                self.main,
                "fetch_album_detail",
                new=mock.AsyncMock(
                    return_value=types.SimpleNamespace(name="new", tags=[])
                ),
            ),
            mock.patch.object(
                self.main,
                "fetch_album_cover",
                new=mock.AsyncMock(return_value=_valid_cover()),
            ),
        ):
            for operation, text in (
                (self.plugin.identify, "/jm识别 123"),
                (self.plugin.detail, "/jm详情 123"),
                (self.plugin.on_jm_message, "看看 JM123"),
            ):
                replies = await self._texts(operation(_LookupEvent(text=text)))
                self.assertEqual(len(replies), 1)
                self.assertEqual(len(replies[0]), 2)
                self.assertIn("暂无标签", replies[0][-1].text)
                self.assertIn("ID: JM123", replies[0][-1].text)
        self.assertEqual(
            (
                self.plugin.tasks,
                self.plugin.query_sessions,
                self.plugin.recommendation.state,
                marker.read_bytes(),
            ),
            before,
        )
        self.plugin.get_kv_data.assert_not_awaited()
        self.plugin.put_kv_data.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
