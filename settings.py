"""This library's own settings: settings.json beside these scripts (not in git), or the file named
by ORGANISER_SETTINGS. Every setting has a default; an environment variable of the same name in
capitals (TABLET, LM_URL, LM_MODEL...) wins over the file."""
import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
PATH = os.environ.get("ORGANISER_SETTINGS", os.path.join(HERE, "settings.json"))


def _load():
    try:
        with open(PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


SETTINGS = _load()


def get(key, default=None):
    """A setting: from the environment (KEY), else settings.json, else the default"""
    return os.environ.get(key.upper()) or SETTINGS.get(key, default)


TABLET = get("tablet", "root@10.11.99.1")           # over USB; set your Wi-Fi address in settings.json
LM_URL = get("lm_url", "http://localhost:1234/v1/chat/completions")   # LM Studio (or any OpenAI-style server)
LM_MODEL = get("lm_model", "google/gemma-3-12b")    # a vision model, for handwriting and scanned pages
BACKUPS = os.path.expanduser(get("backups", "~/Backups/reMarkable"))
