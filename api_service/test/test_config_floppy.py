"""FLOPPY_URL is normalised on save and rejected when it carries credentials."""
import pytest

from api_service.config.config import save_env_vars


def test_floppy_url_with_credentials_is_rejected():
    with pytest.raises(ValueError, match="Invalid HTTP URL"):
        save_env_vars({"FLOPPY_URL": "http://user:pw@floppy.lan"})
