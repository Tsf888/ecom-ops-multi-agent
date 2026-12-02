import pytest
from fastapi.testclient import TestClient

from ecom_ops.api import create_app
from ecom_ops.database import seed_database


@pytest.fixture(scope="session")
def fact_db(tmp_path_factory):
    path = tmp_path_factory.mktemp("seed") / "facts.sqlite3"
    seed_database(path)
    return path


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path)) as http:
        yield http
