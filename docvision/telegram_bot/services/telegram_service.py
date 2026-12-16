"""
Telegram API service
Handles all communication with Telegram API
"""
import base64
import mimetypes

import frappe
import requests

from docvision.telegram_bot.utils.logging import log_error, log_exception

TELEGRAM_API = "https://api.telegram.org"
MAX_IMAGE_BYTES = 10 * 1024 * 1024  # as the desk Scan Card


def get_telegram_image_data_url(file_id):
    """The Telegram photo as a base64 data URL, or None when it cannot be read.

    The photo is downloaded here so the bot token stays on this server. A
    https://api.telegram.org/file/bot<token>/... link given to the AI model would
    send the token to the model provider. Network errors are logged by type only,
    because their text contains the token-bearing URL.
    """
    telegram_setting = frappe.get_single("Telegram Setting")
    bot_token = (telegram_setting.get_password("telegram_bot_token", raise_exception=False) or "").strip()
    if not bot_token:
        return None

    try:
        file_info = requests.get(
            f"{TELEGRAM_API}/bot{bot_token}/getFile", params={"file_id": file_id}, timeout=15
        ).json()
        if not file_info.get("ok"):
            log_error("Get Telegram Image Error", "Telegram refused getFile", file_id=file_id)
            return None
        file_path = file_info["result"]["file_path"]
        if (file_info["result"].get("file_size") or 0) > MAX_IMAGE_BYTES:
            log_error("Get Telegram Image Error", "Photo is larger than 10 MB", file_id=file_id)
            return None
        response = requests.get(f"{TELEGRAM_API}/file/bot{bot_token}/{file_path}", timeout=30)
    except requests.exceptions.RequestException as error:
        log_error(
            "Get Telegram Image Error",
            f"{error.__class__.__name__} (could not reach Telegram)",
            file_id=file_id,
        )
        return None
    except (ValueError, KeyError, TypeError):
        log_error("Get Telegram Image Error", "Telegram sent an unexpected getFile reply", file_id=file_id)
        return None

    if response.status_code != 200 or len(response.content) > MAX_IMAGE_BYTES:
        log_error(
            "Get Telegram Image Error",
            "Photo download failed or the photo is larger than 10 MB",
            file_id=file_id,
            http_status=response.status_code,
        )
        return None
    # Telegram stores photos as JPEG; the path normally ends in .jpg
    mime = mimetypes.guess_type(file_path)[0] or "image/jpeg"
    if not mime.startswith("image/"):
        mime = "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(response.content).decode()}"


def send_telegram_message(chat_id, text):
    """Send message to Telegram chat"""
    try:
        telegram_setting = frappe.get_single("Telegram Setting")
        bot_token = telegram_setting.get_password("telegram_bot_token")
        
        if not bot_token:
            log_error(
                "Telegram Send Error",
                "Bot token not found in Telegram Setting",
                chat_id=chat_id,
            )
            return
        
        bot_token = bot_token.strip()
        url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
        
        response = requests.post(
            url,
            json={
                "chat_id": chat_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True
            },
            timeout=10
        )
        
        if response.status_code != 200:
            log_error(
                "Telegram Send Error",
                "Telegram API rejected sendMessage request",
                chat_id=chat_id,
                http_status=response.status_code,
                telegram_response=response.text,
            )
        
    except Exception:
        log_exception(
            "Telegram Send Error",
            chat_id=chat_id,
            has_message=bool(text),
        )


def get_webhook_info():
    """Get current webhook information"""
    try:
        telegram_setting = frappe.get_single("Telegram Setting")
        bot_token = telegram_setting.get_password("telegram_bot_token")
        
        if not bot_token:
            return {
                "success": False,
                "message": "Bot token not found"
            }
        
        info_response = requests.get(
            f"https://api.telegram.org/bot{bot_token}/getWebhookInfo",
            timeout=10
        )
        
        webhook_info = info_response.json()
        
        if webhook_info.get('ok'):
            result = webhook_info.get('result', {})
            return {
                "success": True,
                "webhook_url": result.get('url', 'Not set'),
                "pending_update_count": result.get('pending_update_count', 0),
                "last_error_date": result.get('last_error_date'),
                "last_error_message": result.get('last_error_message'),
                "max_connections": result.get('max_connections', 40)
            }
        else:
            return {
                "success": False,
                "message": webhook_info.get('description', 'Failed to get webhook info')
            }
            
    except Exception:
        log_exception("Get Webhook Info Error")
        return {
            "success": False,
            "message": "Unable to retrieve webhook information"
        }
