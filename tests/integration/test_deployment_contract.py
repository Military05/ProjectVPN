from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]


def test_prometheus_is_local_and_scrapes_api_inside_compose() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert services["prometheus"]["ports"] == ["127.0.0.1:9090:9090"]
    config = yaml.safe_load((ROOT / "docker/prometheus.yml").read_text())
    target, = (job for job in config["scrape_configs"] if job["job_name"] == "shopbot-api")
    assert target.get("metrics_path", "/metrics") == "/metrics"
    assert any("api:8080" in group["targets"] for group in target["static_configs"])


def test_compose_orders_migrations_and_worker_before_startup() -> None:
    services = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]
    assert services["migrate"]["command"] == ["alembic", "upgrade", "head"]
    for service in ("api", "worker"):
        dependencies = services[service]["depends_on"]
        assert dependencies["migrate"]["condition"] == "service_completed_successfully"
        assert dependencies["postgres"]["condition"] == "service_healthy"
        assert dependencies["redis"]["condition"] == "service_healthy"
    assert "api" not in services["worker"]["depends_on"]
    assert services["bot"]["depends_on"]["api"]["condition"] == "service_healthy"
