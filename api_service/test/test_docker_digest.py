"""The Docker Hub digest proxy only takes tag names."""
from unittest.mock import patch

from flask import Flask

from api_service.blueprints.config import routes as config_routes


def test_docker_digest_accepts_only_tag_names():
    app = Flask(__name__)
    app.register_blueprint(config_routes.config_bp, url_prefix="/api/config")
    with patch("requests.get") as get:
        response = app.test_client().get("/api/config/docker-digest/latest%3Fpage_size=100")
    assert response.status_code == 400
    get.assert_not_called()
