"""Unit tests. They use a fake Redis, so Docker is not needed."""

import fakeredis
import pytest
import redis

from app import create_app


class BrokenRedis:
    """Behaves like a Redis client whose server is down."""

    def get(self, key):
        raise redis.ConnectionError("Redis is down")

    incr = get


@pytest.fixture
def make_client(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_VERSION", "9.9.9")
    monkeypatch.setenv("UNHEALTHY_FILE", str(tmp_path / "unhealthy"))

    def _make(instance="app1", db=None):
        monkeypatch.setenv("INSTANCE_ID", instance)
        return create_app(db or fakeredis.FakeRedis()).test_client()

    return _make


def test_index_shows_which_instance_answered(make_client):
    response = make_client("app2").get("/")
    assert response.status_code == 200
    assert response.json["instance"] == "app2"


def test_version_comes_from_shared_config(make_client):
    assert make_client().get("/version").json["version"] == "9.9.9"


def test_health_is_ok_normally(make_client):
    response = make_client().get("/health")
    assert response.status_code == 200
    assert response.json["status"] == "healthy"


def test_health_fails_but_app_still_answers(make_client, tmp_path):
    client = make_client()
    (tmp_path / "unhealthy").touch()
    assert client.get("/health").status_code == 503
    assert client.get("/").status_code == 200


def test_visits_start_at_zero_and_reading_does_not_count(make_client):
    client = make_client()
    assert client.get("/visits").json["visits"] == 0
    assert client.get("/visits").json["visits"] == 0


def test_two_instances_share_one_counter(make_client):
    db = fakeredis.FakeRedis()
    first, second = make_client("app1", db), make_client("app2", db)
    assert first.post("/visits").json["visits"] == 1
    assert second.post("/visits").json["visits"] == 2
    assert first.get("/visits").json["visits"] == 2


def test_redis_down_breaks_only_the_counter(make_client):
    client = make_client(db=BrokenRedis())
    assert client.get("/visits").status_code == 503
    assert client.post("/visits").status_code == 503
    assert client.get("/").status_code == 200
    assert client.get("/health").status_code == 200
