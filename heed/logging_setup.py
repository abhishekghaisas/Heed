"""Logging hygiene. httpx logs every request URL at INFO. For Ring that includes PRE-SIGNED MEDIA URLS (they grant access to a customer's
image until they expire) and device ids, which must never reach logs. Keep these loggers at WARNING or above."""
import logging

NOISY_URL_LOGGERS = ("httpx", "httpcore")


def quiet_url_loggers() -> None:
    for name in NOISY_URL_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)