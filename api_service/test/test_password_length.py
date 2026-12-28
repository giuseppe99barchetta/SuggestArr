"""bcrypt refuses passwords over 72 bytes: people must get a clear 400, not a server error."""
import pytest

from api_service.auth.auth_service import AuthService


@pytest.mark.parametrize('password, ok', [
    ('short', False), ('longenough', True), ('x' * 72, True), ('x' * 73, False), ('è' * 37, False),
])
def test_password_error(password, ok):
    error = AuthService.password_error(password)
    assert (error is None) is ok
    if ok:
        AuthService.hash_password(password)
