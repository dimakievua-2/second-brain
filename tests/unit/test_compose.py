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


def _binds(svc):
    return [v for v in svc.get("volumes", []) if isinstance(v, dict) and v.get("type") == "bind"]


def _sources(svc):
    return [v["source"].replace("${DATA_ROOT:-/srv/secondbrain}", "") for v in _binds(svc)]


def test_every_data_bind_refuses_to_create_the_host_path():
    doc = yaml.safe_load(COMPOSE.read_text())
    for name, svc in doc["services"].items():
        for v in _binds(svc):
            if "${DATA_ROOT" in v["source"]:
                assert v["bind"]["create_host_path"] is False, (name, v["source"])


def test_inbox_is_shared_by_backend_and_simplex_only_with_group():
    doc = yaml.safe_load(COMPOSE.read_text())
    for name, svc in doc["services"].items():
        has_inbox = "/inbox" in _sources(svc)
        assert has_inbox == (name in ("backend", "simplex")), name
        assert (svc.get("group_add") == ["10010"]) == (name in ("backend", "simplex")), name


def test_files_and_backend_secrets_only_on_backend_secrets_read_only():
    doc = yaml.safe_load(COMPOSE.read_text())
    for name, svc in doc["services"].items():
        sources = _sources(svc)
        assert ("/files" in sources) == (name == "backend"), name
        # the one-off Google sign-in also sees the folder (it writes the token file)
        assert ("/secrets/backend" in sources) == (name in ("backend", "google-auth")), name
        for source in sources:  # the bot never sees secrets or files, wholesale mounts included
            assert name != "simplex" or source in ("/simplex", "/inbox")
    backend = doc["services"]["backend"]
    secrets = next(v for v in _binds(backend) if v["source"].endswith("/secrets/backend"))
    assert secrets["read_only"] is True and secrets["target"] == "/run/sb-secrets"
    targets = {v["target"] for v in _binds(backend)}
    assert {"/data/files", "/data/inbox", "/run/sb-secrets"} <= targets


def test_google_auth_is_a_one_off_tool_with_a_writable_secrets_mount_and_no_port():
    doc = yaml.safe_load(COMPOSE.read_text())
    svc = doc["services"]["google-auth"]
    assert svc["profiles"] == ["tools"]
    assert svc["restart"] == "no"
    assert "ports" not in svc and "expose" not in svc and "env_file" not in svc
    assert "depends_on" not in svc
    assert "networks" not in svc  # default bridge: internet only, no postgres/ollama
    (mount,) = _binds(svc)
    assert mount["target"] == "/run/sb-secrets"
    assert not mount.get("read_only")
    assert mount["bind"]["create_host_path"] is False
    assert svc["command"][-1] == "google-auth"


def test_backend_tmpfs_are_private_and_sized():
    doc = yaml.safe_load(COMPOSE.read_text())
    assert doc["services"]["backend"]["tmpfs"] == [
        "/run/sb-gnupg:uid=10001,gid=10001,mode=0700,size=16m",
        "/run/sb-work:uid=10001,gid=10001,mode=0700,size=512m",
    ]
    for name, svc in doc["services"].items():
        assert ("tmpfs" in svc) == (name == "backend"), name


def test_work_dir_default_matches_the_tmpfs_target():
    from secondbrain.config import Settings

    doc = yaml.safe_load(COMPOSE.read_text())
    targets = [t.split(":", 1)[0] for t in doc["services"]["backend"]["tmpfs"]]
    assert Settings.model_fields["work_dir"].default in targets


def test_dockerfile_installs_the_ocr_tools():
    text = (DEPLOY.parent / "Dockerfile").read_text()
    for package in (
        "poppler-utils",
        "tesseract-ocr",
        "tesseract-ocr-deu",
        "tesseract-ocr-ukr",
        "tesseract-ocr-eng",
        "tesseract-ocr-osd",
    ):
        assert re.search(rf"\b{package}\b", text), package


def test_db_tests_run_without_the_job_runner():
    doc = yaml.safe_load(COMPOSE.read_text())
    assert doc["services"]["backend-test"]["environment"]["JOBS_ENABLED"] == "false"


def test_postgres_image_is_pinned_by_digest():
    doc = yaml.safe_load(COMPOSE.read_text())
    assert DIGEST.search(doc["services"]["postgres"]["image"])


def test_backend_dockerfile_pins_base_by_digest_and_installs_gnupg():
    text = (DEPLOY.parent / "Dockerfile").read_text()
    for image in re.findall(r"^FROM\s+(\S+)", text, flags=re.M):
        if image != "base":
            assert DIGEST.search(image), image
    assert re.search(r"apt-get install -y --no-install-recommends gnupg", text)


def test_simplex_entrypoint_writes_group_readable_files_to_the_inbox():
    text = (DEPLOY / "simplex" / "entrypoint.sh").read_text()
    assert re.search(r"^umask 0007$", text, flags=re.M)
    assert "--files-folder /inbox" in text
    assert "--create-bot-allow-files" in text


def test_simplex_entrypoint_uses_a_private_temp_folder_inside_the_inbox():
    text = (DEPLOY / "simplex" / "entrypoint.sh").read_text()
    temps = re.findall(r"--temp-folder\s+(\S+)", text)
    assert temps == ["/inbox/.tmp"]
    mkdir = text.index("mkdir -p /inbox/.tmp")
    chmod = text.index("chmod 0700 /inbox/.tmp")
    exec_at = text.index("exec simplex-chat")
    assert mkdir < chmod < exec_at
    assert exec_at < text.index("--files-folder /inbox") < text.index("--temp-folder")


def test_simplex_files_dir_default_matches_compose_mount_and_entrypoint():
    from secondbrain.config import Settings

    default = Settings.model_fields["simplex_files_dir"].default
    doc = yaml.safe_load(COMPOSE.read_text())
    targets = [
        v["target"]
        for v in _binds(doc["services"]["simplex"])
        if v["source"].replace("${DATA_ROOT:-/srv/secondbrain}", "") == "/inbox"
    ]
    assert targets == [default]
    text = (DEPLOY / "simplex" / "entrypoint.sh").read_text()
    folders = re.findall(r"--files-folder\s+(\S+)", text)
    assert folders == [default]
    assert re.findall(r"--temp-folder\s+(\S+)", text) == [default + "/.tmp"]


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
