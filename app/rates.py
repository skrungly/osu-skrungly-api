import hashlib
import os
import shutil
import subprocess
import tempfile
import time
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

from akatsuki_pp_py import Beatmap as AkatBeatmap, Calculator as AkatCalculator

from app import app, celery, db
from app.utils import get_beatmap_osz, require_lock

MIN_RATE_ID = 1 << 30

COSU_TRAINER_TIMEOUT = int(os.environ.get("COSU_TRAINER_TIMEOUT", 120))
COSU_TRAINER_BIN = os.environ.get(
    "COSU_TRAINER_BIN", shutil.which("cosu-trainer")
)


def _submit_rate_to_server(rate_diff_path, rate_bpm, base_map):
    # submitting a rate involves saving the new files to a dedicated
    # location for downloading, and then adding it to the `maps` table

    # cosu_trainer adds a 7-letter prefix shared by new files
    rate_file_prefix = rate_diff_path.name.split("_", 1)[0]

    if len(rate_file_prefix) != 7 or not rate_file_prefix.isalpha():
        raise ValueError("rate file name does not have expected prefix")

    save_path = app.rates_dir / rate_file_prefix
    save_path.mkdir()

    beatmap_path = None
    for new_file in rate_diff_path.parent.glob(f"{rate_file_prefix}_*"):
        shutil.copy(new_file, save_path)

        if new_file.suffix == ".osu":
            beatmap_path = new_file

    if not beatmap_path:
        raise ValueError("couldn't find .osu file in cosu_trainer output")

    beatmap = AkatBeatmap(path=str(beatmap_path))
    perf_calc = AkatCalculator()
    performance = perf_calc.performance(beatmap)

    # now proceed to get the necessary info for saving to db
    with open(rate_diff_path, "rb") as rate_file:
        rate_md5 = hashlib.file_digest(rate_file, hashlib.md5).hexdigest()

    diff_name = None

    # have to open again to seach for the rate's diff name
    with open(rate_diff_path) as rate_file:
        for line in rate_file:
            if not line.startswith("Version"):
                continue

            diff_name = line.split(":", 1)[1].strip()

    if diff_name is None:
        raise ValueError("unable to find rate diff name")

    new_length = int(base_map["total_length"] * base_map["bpm"] / rate_bpm)

    rate_map = {
        **base_map,
        "id": None,
        "server": "rate",
        "status": 5,
        "md5": rate_md5,
        "version": diff_name,
        "filename": rate_diff_path.name,
        "total_length": new_length,
        "frozen": True,
        "plays": 0,
        "passes": 0,
        "bpm": rate_bpm,
        "diff": performance.difficulty.stars,
    }

    db.ping()
    with db.cursor() as cursor:
        # gotta manually auto-increment id for 'rate' group
        cursor.execute("SELECT MAX(id) FROM maps WHERE server = 'rate'")
        rate_map["id"] = (cursor.fetchone().get("MAX(id)") or MIN_RATE_ID) + 1

        cursor.execute(
            """
            INSERT INTO maps (
                server, id, set_id, status, md5, artist, title, version,
                creator, filename, last_update, total_length, max_combo,
                frozen, plays, passes, mode, bpm, cs, ar, od, hp, diff,
                pattern_md5
            ) values (
                %(server)s, %(id)s, %(set_id)s, %(status)s, %(md5)s,
                %(artist)s, %(title)s, %(version)s, %(creator)s, %(filename)s,
                %(last_update)s, %(total_length)s, %(max_combo)s, %(frozen)s,
                %(plays)s, %(passes)s, %(mode)s, %(bpm)s, %(cs)s, %(ar)s,
                %(od)s, %(hp)s, %(diff)s, %(pattern_md5)s
            )""", rate_map
        )

    shutil.copy(beatmap_path, app.osu_dir / f"{rate_map['id']}.osu")

    return rate_map


def _run_cosu_trainer(task, diff_path, rates, base_map):
    new_rate_maps = []

    parent_dir = Path(diff_path).parent

    log_dir = app.logs_dir / "rates"
    log_dir.mkdir(exist_ok=True)
    log_path = log_dir / f"{task.request.id}.log"

    with open(log_path, "wb") as log_file:
        for i, rate in enumerate(rates):
            original_files = set(parent_dir.glob("*"))
            current_rate = f"{rate:.2f}x"

            proc_args = [
                COSU_TRAINER_BIN,
                diff_path,
                current_rate,
                "af",
                "of",
            ]

            log_file.write(f"==> {proc_args}\n\n".encode())

            started_at = time.time()
            proc = subprocess.Popen(
                proc_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            prev_line = None
            next_line = bytearray()

            task.update_state(
                state="PROGRESS",
                meta={
                    "current": i / len(rates),
                    "total": 1.0,
                    "status": f"generating {current_rate}"
                }
            )

            while proc.poll() is None:
                if time.time() - started_at > COSU_TRAINER_TIMEOUT:
                    proc.kill()
                    raise RuntimeError("cosu-trainer took too long!")

                # read one character per poll to keep it predictable
                char = proc.stdout.read(1)

                if char == b"%" and next_line.isdigit():
                    progress = int(next_line) / 100
                    task.update_state(
                        state="PROGRESS",
                        meta={
                            "current": (i + progress) / len(rates),
                            "total": 1.0,
                            "status": f"generating {current_rate}"
                        }
                    )

                elif char == b"\r":
                    char = b"\n"

                next_line += char

                if char == b"\n":
                    # only log lines that differ from the last, because
                    # cosu-trainer repeats a *lot* of progress updates
                    if next_line != prev_line:
                        log_file.write(next_line)
                        prev_line = next_line.copy()

                    next_line.clear()

            log_file.write(b"\n")

            if proc.poll():
                raise RuntimeError(f"cosu-trainer failed [{proc.returncode}]")

            current_files = set(parent_dir.glob("*"))

            rate_diff_path = None
            for new_file in current_files - original_files:
                if new_file.suffix == ".osu":
                    rate_diff_path = new_file
                    break
            else:
                raise FileNotFoundError("no new .osu file created")

            rate_map = _submit_rate_to_server(
                rate_diff_path=rate_diff_path,
                rate_bpm=base_map["bpm"] * rate,
                base_map=base_map,
            )

            task.update_state(
                state="PROGRESS",
                meta={
                    "current": (1 + i) / len(rates),
                    "total": 1.0,
                    "status": f"generated {current_rate}"
                }
            )

            new_rate_maps.append(rate_map)

    return new_rate_maps


def _find_diff_file(mapset_path, map_id):
    for diff_path in mapset_path.glob("*.osu"):
        with open(diff_path) as diff_file:
            for line in diff_file:
                if not line.startswith("BeatmapID"):
                    continue

                if line.strip().endswith(map_id):
                    return diff_path

                break


@celery.task(bind=True)
@require_lock(key="rates", timeout=60 * 5)
def generate_osz_with_rates(self, base_map, rates=None):
    if rates and not COSU_TRAINER_BIN:
        raise FileNotFoundError("unable to locate cosu-trainer")

    self.update_state(
        state="PROGRESS",
        meta={
            "current": None,
            "total": 1.0,
            "status": "fetching .osz file"
        }
    )

    osz_path = get_beatmap_osz(base_map)
    if osz_path is None:
        raise RuntimeError("unable to locate beatmap archive")

    if not rates:
        return {
            "current": 1.0,
            "total": 1.0,
            "status": "saved .osz file",
            "result": str(Path("/") / osz_path.relative_to(app._data_dir)),
        }

    # if user wants rates, indicate that we're not done yet.
    self.update_state(
        state="PROGRESS",
        meta={
            "current": 0.0,
            "total": 1.0,
            "status": "retrieved .osz file"
        }
    )

    # start by finding any existing rates that we can reuse. compare
    # as rounded strings to avoid floating point errors
    rounded_rates = [f"{rate:.2f}" for rate in rates]

    db.ping()
    with db.cursor() as cursor:
        # TODO: use pattern_md5 to check for other kinds of rates too
        cursor.execute("""
            SELECT * FROM maps
            WHERE set_id = %s AND server = 'rate' AND version LIKE %s
        """, (base_map["set_id"], f"{base_map["version"]}%"))

        reused_rates = []
        reused_rate_maps = []
        for diff in cursor.fetchall():
            rate = f"{diff["bpm"] / base_map["bpm"]:.2f}"

            if rate in rounded_rates:
                reused_rates.append(rate)
                reused_rate_maps.append(diff)

    new_rates = [
        float(rate) for rate in rounded_rates if rate not in reused_rates
    ]

    # cosu-trainer is an external program, so provide a temp work dir
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        with open(osz_path, "rb") as osz_file, ZipFile(osz_file) as osz_zip:
            osz_zip.extractall(temp_path)

        diff_path = _find_diff_file(temp_path, str(base_map['id']))
        if diff_path is None:
            raise FileNotFoundError("unable to find .osu file for map?")

        _run_cosu_trainer(
            task=self,
            diff_path=str(diff_path),
            rates=new_rates,
            base_map=base_map,
        )

        for diff in reused_rate_maps:
            rate_file_prefix = diff["filename"].split("_", 1)[0]

            for rate_file in (app.rates_dir / rate_file_prefix).glob("*"):
                shutil.copy(rate_file, temp_path)

        task_dir = app.osz_dir / self.request.id
        task_dir.mkdir()

        custom_osz_buffer = BytesIO()
        with ZipFile(custom_osz_buffer, "w") as custom_osz:
            for root, dirs, files in os.walk(temp_dir):
                for file in files:
                    custom_osz.write(Path(root) / file, file)

        custom_osz_path = task_dir / osz_path.name
        with open(custom_osz_path, "wb") as osz_file:
            osz_file.write(custom_osz_buffer.getbuffer())

    return {
        "current": 1.0,
        "total": 1.0,
        "status": "generated modified .osz file",
        "result": str(Path("/") / custom_osz_path.relative_to(app._data_dir))
    }
