"""Credentials carried in URLs are masked in log output."""
import logging
import sys

from api_service.config.logger_manager import LoggerManager


def test_log_output_masks_credentials_in_urls_and_tracebacks(tmp_path):
    logger = LoggerManager.get_logger("test.masking", log_file=str(tmp_path / "app.log"))
    try:
        raise RuntimeError("url='http://x/3?api_key=abc123&page=1'")
    except RuntimeError:
        record = logger.makeRecord(logger.name, logging.ERROR, __file__, 1,
                                   "failed %s", ("http://x/?apikey=def456&X-Plex-Token=ghi789",), sys.exc_info())
    for handler in logger.handlers:
        text = handler.format(record)
        assert not any(secret in text for secret in ("abc123", "def456", "ghi789"))
        assert "page=1" in text
