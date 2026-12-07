from pathlib import Path

import yaml

COMPOSE = Path(__file__).resolve().parents[2] / "deploy" / "compose.yml"


def check_compose(doc: dict) -> list[str]:
    problems = []
    services = doc.get("services", {})
    if "ports" in services.get("postgres", {}):
        problems.append("postgres has ports")
    for name, svc in services.items():
        if name != "postgres":
            for p in svc.get("ports", []):
                if not str(p).startswith("127.0.0.1:"):
                    problems.append(f"{name}: non-loopback port {p}")
        image = svc.get("image")
        if image is not None:
            tag = image.rsplit("/", 1)[-1].partition(":")[2]
            if not tag or tag == "latest":
                problems.append(f"{name}: unpinned image {image}")
    for name, svc in services.items():
        if name == "backend-test" and "test" not in svc.get("profiles", []):
            problems.append("backend-test not under profile test")
    return problems


def test_compose_is_clean():
    doc = yaml.safe_load(COMPOSE.read_text())
    assert check_compose(doc) == []
    assert doc["services"]["backend-test"]["profiles"] == ["test"]
    assert doc["services"]["backend"]["ports"] == ["127.0.0.1:8000:8000"]


def test_checker_detects_bad_sample():
    bad = yaml.safe_load(
        """
services:
  postgres:
    image: pgvector/pgvector
    ports: ["127.0.0.1:5432:5432"]
  other:
    image: foo/bar:latest
    ports: ["8000:8000"]
  backend-test:
    image: foo/bar:1
"""
    )
    problems = check_compose(bad)
    assert len(problems) == 5
