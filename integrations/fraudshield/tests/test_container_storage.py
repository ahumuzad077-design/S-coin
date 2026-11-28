from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_container_image_uses_a_writable_declared_data_volume():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")

    assert "FRAUDSTOP_DB=/data/fraudstop.db" in dockerfile
    assert 'VOLUME ["/data"]' in dockerfile
    assert "mkdir -p /data" in dockerfile
    assert "chown -R appuser:appuser /app /data" in dockerfile
    assert "EXPOSE 3000" in dockerfile


def test_compose_mounts_existing_database_file_and_targets_container_port():
    compose = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "FRAUDSTOP_DB: /data/fraudstop.db" in compose
    assert "- fraudstop-data:/data" in compose
    assert '- "8000:3000"' in compose
    assert "127.0.0.1:3000/api/health" in compose
