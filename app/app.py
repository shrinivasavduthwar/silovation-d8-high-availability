"""Small Flask API used to demonstrate high availability.

The app keeps no state in its own memory. The visit counter lives in Redis,
so any instance can answer any request.
"""

import os
from pathlib import Path

import redis
from flask import Flask, jsonify
from redis.backoff import NoBackoff
from redis.retry import Retry


def connect_redis():
    """Create the Redis client. It connects on first use, not here."""
    return redis.Redis(
        host=os.getenv("REDIS_HOST", "redis"),
        port=int(os.getenv("REDIS_PORT", "6379")),
        password=os.getenv("REDIS_PASSWORD") or None,
        socket_connect_timeout=1,
        socket_timeout=1,
        # Fail fast, and never repeat an INCR that may already have been counted.
        retry=Retry(NoBackoff(), 0),
    )


def create_app(redis_client=None):
    app = Flask(__name__)
    db = redis_client or connect_redis()
    instance = os.getenv("INSTANCE_ID", "unknown")
    version = os.getenv("APP_VERSION", "dev")
    # If this file exists, /health fails while the app itself keeps running.
    unhealthy_file = Path(os.getenv("UNHEALTHY_FILE", "/tmp/unhealthy"))

    @app.get("/")
    def index():
        return jsonify(message="Hello from the HA demo", instance=instance)

    @app.get("/health")
    def health():
        # Redis is left out on purpose: it is shared, so checking it here would
        # make HAProxy remove every instance at once when Redis is down.
        if unhealthy_file.exists():
            return jsonify(status="unhealthy", instance=instance), 503
        return jsonify(status="healthy", instance=instance)

    @app.get("/version")
    def show_version():
        return jsonify(version=version, instance=instance)

    @app.get("/visits")
    def read_visits():
        return jsonify(visits=int(db.get("visits") or 0), instance=instance)

    @app.post("/visits")
    def add_visit():
        return jsonify(visits=db.incr("visits"), instance=instance)

    @app.errorhandler(redis.RedisError)
    def redis_down(error):
        app.logger.error("Redis error: %s", error)
        return jsonify(error="counter storage unavailable", instance=instance), 503

    return app
