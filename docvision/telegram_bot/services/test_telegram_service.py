import base64
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import requests

from docvision.telegram_bot.services import telegram_service

TOKEN = "123456:SECRET-bot-token"
PHOTO = b"\xff\xd8\xff\xe0 not a real jpeg"


def settings(token=TOKEN):
    return SimpleNamespace(get_password=lambda *args, **kwargs: token)


def reply(json_data=None, content=b"", status=200):
    return SimpleNamespace(json=lambda: json_data, content=content, status_code=status)


GET_FILE_OK = {"ok": True, "result": {"file_path": "photos/file_7.jpg", "file_size": len(PHOTO)}}


class TestTelegramImage(TestCase):
    def setUp(self):
        patcher = patch.object(telegram_service.frappe, "get_single", return_value=settings())
        patcher.start()
        self.addCleanup(patcher.stop)
        log = patch.object(telegram_service, "log_error")
        self.log_error = log.start()
        self.addCleanup(log.stop)

    def test_photo_comes_back_as_data_url_without_the_token(self):
        with patch.object(telegram_service.requests, "get", side_effect=[reply(GET_FILE_OK), reply(content=PHOTO)]) as get:
            url = telegram_service.get_telegram_image_data_url("file-7")
        self.assertEqual(url, "data:image/jpeg;base64," + base64.b64encode(PHOTO).decode())
        self.assertNotIn(TOKEN, url)
        # the token is used only in our own two requests to Telegram
        self.assertEqual(get.call_args_list[1].args[0], f"https://api.telegram.org/file/bot{TOKEN}/photos/file_7.jpg")

    def test_network_error_is_logged_without_the_token(self):
        error = requests.exceptions.ConnectionError(f"Max retries exceeded with url: /bot{TOKEN}/getFile")
        with patch.object(telegram_service.requests, "get", side_effect=error):
            self.assertIsNone(telegram_service.get_telegram_image_data_url("file-7"))
        logged = repr(self.log_error.call_args)
        self.assertIn("ConnectionError", logged)
        self.assertNotIn(TOKEN, logged)

    def test_no_token_or_large_photo_gives_no_image(self):
        with patch.object(telegram_service.frappe, "get_single", return_value=settings(None)):
            with patch.object(telegram_service.requests, "get") as get:
                self.assertIsNone(telegram_service.get_telegram_image_data_url("file-7"))
            get.assert_not_called()
        large = {"ok": True, "result": {"file_path": "photos/big.jpg", "file_size": 11 * 1024 * 1024}}
        with patch.object(telegram_service.requests, "get", return_value=reply(large)) as get:
            self.assertIsNone(telegram_service.get_telegram_image_data_url("file-7"))
        self.assertEqual(get.call_count, 1)  # never downloaded
        with patch.object(telegram_service.requests, "get", side_effect=[reply(GET_FILE_OK), reply(status=404)]):
            self.assertIsNone(telegram_service.get_telegram_image_data_url("file-7"))
