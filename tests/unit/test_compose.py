import re
from pathlib import Path

import yaml

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
COMPOSE = DEPLOY / "compose.yml"
SIMPLEX_DOCKERFILE = DEPLOY / "simplex" / "Dockerfile"

DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


def image_is_pinned(image: str) -> bool:
    """A digest pin, or an explicit tag that is not latest."""
    if DIGEST.search(image):
        return not image.split("@", 1)[0].endswith(":latest")
    if "@" in image:  # malformed digest
        return False
    tag = image.rsplit("/", 1)[-1].partition(":")[2]
    return bool(tag) and tag != "latest"


def check_dockerfile(text: str) -> list[str]:
    problems = []
    froms = re.findall(r"^FROM\s+(\S+)", text, flags=re.M)
    if not froms:
        problems.append("no FROM")
    for image in froms:
        if not DIGEST.search(image):
            problems.append(f"FROM not pinned by digest: {image}")
        if not image_is_pinned(image):
            problems.append(f"FROM untagged or latest: {image}")
    if "sha256sum -c" not in text:
        problems.append("no sha256sum -c")
    if not re.search(r"^ARG SIMPLEX_SHA256=[0-9a-f]{64}$", text, flags=re.M):
        problems.append("SIMPLEX_SHA256 default missing")
    if not re.search(r"^USER 10002(:10002)?$", text, flags=re.M):
        problems.append("not running as 10002")
    return problems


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
            if not image_is_pinned(image):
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


def test_simplex_is_private_and_isolated():
    doc = yaml.safe_load(COMPOSE.read_text())
    simplex = doc["services"]["simplex"]
    assert "ports" not in simplex and "expose" not in simplex
    assert simplex["networks"] == ["chat"]
    assert "chat" in doc["services"]["backend"]["networks"]
    for name, svc in doc["services"].items():
        if name not in ("backend", "simplex"):
            assert "chat" not in svc.get("networks", []), name
    assert "simplex" not in doc["services"]["backend"].get("depends_on", {})
    mount = simplex["volumes"][0]
    assert mount["bind"]["create_host_path"] is False
    assert mount["source"].endswith("/simplex")
    assert simplex["restart"] == "unless-stopped"


def test_simplex_dockerfile_is_pinned():
    assert check_dockerfile(SIMPLEX_DOCKERFILE.read_text()) == []


def test_digest_pin_accepted_latest_and_untagged_rejected():
    good = "debian:trixie-slim@sha256:" + "a" * 64
    assert image_is_pinned(good)
    assert image_is_pinned("ollama/ollama:0.40.13")
    assert not image_is_pinned("debian:latest")
    assert not image_is_pinned("debian")
    assert not image_is_pinned("debian:latest@sha256:" + "a" * 64)
    assert not image_is_pinned("debian@sha256:abc")


def test_dockerfile_checker_detects_bad_sample():
    bad = "FROM debian:latest\nRUN true\n"
    assert len(check_dockerfile(bad)) >= 4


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
