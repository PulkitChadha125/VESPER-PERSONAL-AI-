import logging

import pytest

from vesper.config import ConfigError, load_config, load_env
from vesper.main import RedactingFormatter, setup_logging

from .conftest import TOKEN


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_OWNER_ID",
        "OLLAMA_BASE_URL",
        "LOG_LEVEL",
        "WEB_PASSWORD",
    ):
        monkeypatch.delenv(name, raising=False)


def write(path, text):
    path.write_text(text, encoding="utf-8")
    return path


def test_project_config_is_valid():
    config = load_config("config.yaml")
    assert config.timezone == "Asia/Kolkata"
    assert config.models["smart"].context == 4096
    assert config.tasks.news.at.hour == 8


def test_missing_env_values_are_named(tmp_path):
    with pytest.raises(ConfigError) as error:
        load_env(tmp_path / "missing.env")
    assert "TELEGRAM_BOT_TOKEN" in str(error.value)
    assert "TELEGRAM_OWNER_ID" in str(error.value)


def test_bad_token_is_not_repeated_in_the_error(tmp_path):
    env = write(tmp_path / ".env", "TELEGRAM_BOT_TOKEN=my-secret\nTELEGRAM_OWNER_ID=5\n")
    with pytest.raises(ConfigError) as error:
        load_env(env)
    assert "my-secret" not in str(error.value)


def test_good_env(tmp_path):
    env = write(tmp_path / ".env", f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_OWNER_ID=5\n")
    assert load_env(env).telegram_owner_id == 5
    assert TOKEN not in repr(load_env(env))


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (("Asia/Kolkata", "Mars/Base"), "timezone"),
        (('"08:00"', '"25:00"'), "tasks.news.time"),
        (("default_model: smart", "default_model: huge"), "chat.default_model"),
        (("  fast:\n", "  status:\n"), "already a bot command"),
        (("  fast:\n", "  Fast One:\n"), "lower-case"),
        (("max_items", "max_itms"), "max_itms"),
        (("feeds: []", "feeds: ['ftp://x']"), "tasks.news.feeds"),
    ],
)
def test_bad_config_names_the_setting(tmp_path, change, expected):
    text = open("config.yaml", encoding="utf-8").read()
    assert change[0] in text
    with pytest.raises(ConfigError, match=expected):
        load_config(write(tmp_path / "c.yaml", text.replace(*change)))


@pytest.mark.parametrize("text", ["", "models: [", "- a"])
def test_unreadable_config(tmp_path, text):
    with pytest.raises(ConfigError):
        load_config(write(tmp_path / "c.yaml", text))


def test_token_is_never_logged():
    record = logging.LogRecord("x", 20, "f", 1, f"https://api/bot{TOKEN}/getMe", None, None)
    assert TOKEN not in RedactingFormatter("%(message)s", TOKEN).format(record)
    root = logging.getLogger()
    before = root.handlers[:], root.level
    setup_logging("DEBUG", TOKEN)
    root.handlers[:], root.level = before
    assert logging.getLogger("httpx").level == logging.WARNING


def test_web_password(tmp_path):
    base = f"TELEGRAM_BOT_TOKEN={TOKEN}\nTELEGRAM_OWNER_ID=5\nWEB_PASSWORD="
    assert load_env(write(tmp_path / ".env", base)).web_password is None
    with pytest.raises(ConfigError, match="WEB_PASSWORD: .*12 characters"):
        load_env(write(tmp_path / ".env", base + "short"))
