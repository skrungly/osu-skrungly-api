from __future__ import annotations

import functools
import os
import re
from enum import IntEnum

import requests

from app import app, redis

DOMAIN = os.environ.get("DOMAIN")

DEFAULT_SKIN_URL = os.environ.get("DEFAULT_SKIN_URL")
DEFAULT_SKIN_ID = "default"
MAX_SKIN_SIZE = int(os.environ.get("SKIN_MAX_SIZE") or 256 * 1024 * 1024)

BEATMAP_BG_MIRRORS = os.environ["BEATMAP_BG_MIRRORS"].split(",")
BEATMAP_OSZ_MIRRORS = os.environ["BEATMAP_OSZ_MIRRORS"].split(",")
MAX_OSZ_SIZE = int(os.environ.get("OSZ_MAX_SIZE") or 64 * 1024 * 1024)

FONT_URL = os.environ.get("FONT_URL")

USERNAME_REGEX = re.compile(r"^[\w \[\]-]+$")


def fetch_online_player_ids():
    # we want to parse player ids from this response format:
    #
    # users:
    # ( 3): kingsley
    # (22): 1x200merchant
    # bots:
    # ( 1): chatot
    player_id_regex = re.compile(r"\(\s*(\d+)\): .+")

    response = requests.get(f"https://c.{DOMAIN}/online")
    if response.status_code != 200:
        return []  # assume server is offline

    content = response.content.decode()
    return [int(p_id) for p_id in player_id_regex.findall(content)]


def _fetch_beatmap_osz(mapset_dir, map_info):
    osz_name = "{set_id} {artist} - {title}.osz".format(**map_info)
    osz_path = mapset_dir / osz_name
    for api_url in BEATMAP_OSZ_MIRRORS:
        osz_url = api_url.format(set_id=map_info["set_id"])

        response = requests.get(osz_url, stream=True)
        if response.status_code != 200:
            continue

        content_length = int(response.headers.get("Content-Length", 0))
        if content_length and content_length > MAX_OSZ_SIZE:
            raise RuntimeError("beatmap download exceeds maximum size")

        size = 0
        osz_data = b""
        for chunk in response.iter_content(1024 * 1024):
            size += len(chunk)

            if size > MAX_OSZ_SIZE:
                raise RuntimeError("beatmap download exceeds maximum size")

            osz_data += chunk

        with open(osz_path, "wb") as osz_file:
            osz_file.write(osz_data)

        return osz_path

    raise RuntimeError("unable to fetch map from any mirrors")


def get_beatmap_osz(map_info):
    mapset_dir = app.osz_dir / str(map_info["set_id"])
    mapset_dir.mkdir(exist_ok=True)

    # attempt to find an existing .osz path
    for osz_file in mapset_dir.glob("*.osz"):
        return osz_file

    print(f"fetching new .osz [{map_info["set_id"]}]...")
    return _fetch_beatmap_osz(mapset_dir, map_info)


class Mode(IntEnum):
    OSU = 0
    TAIKO = 1
    CATCH = 2
    MANIA = 3

    OSU_RX = 4
    TAIKO_RX = 5
    CATCH_RX = 6
    # MANIA_RX = 7  # not used

    OSU_AP = 8
    # TAIKO_AP = 9  # not used
    # CATCH_AP = 10  # not used
    # MANIA_AP = 11  # not used

    @classmethod
    def from_name_or_id(cls, name_or_id: str) -> Mode:
        if name_or_id.isdigit():
            return Mode(int(name_or_id))

        return Mode[name_or_id.upper().replace("!", "_")]


def require_lock(key, timeout=None):

    def _decorator(func):

        @functools.wraps(func)
        def _wrapper(*args, **kwargs):
            result = None
            lock_acquired = False

            lock = redis.lock(key, timeout=timeout)

            try:
                lock_acquired = lock.acquire(blocking=True)
                if lock_acquired:
                    result = func(*args, **kwargs)
            finally:
                if lock_acquired:
                    lock.release()

            return result

        return _wrapper

    return _decorator
