import functools
from io import BytesIO

from flask import abort, request, send_file
from flask_jwt_extended import get_jwt_identity, jwt_required
from flask_restx import Resource

from app import db, models, replay, skins
from app.api import api
from app.utils import fetch_online_player_ids

namespace = api.namespace(
    name="scores",
    description="directly retrieve score-related info",
)

beatmap_schema = models.BeatmapSchema()
player_schema = models.PlayerSchema()
score_schema = models.ScoreSchema()
score_options_schema = models.ScoresOptionsSchema()
score_edit_schema = models.ScoreEditOptionsSchema()


def resolve_score_data(api_method):
    @functools.wraps(api_method)
    def _get_score_data(api, score_id):
        db.ping()
        with db.cursor() as cursor:
            cursor.execute("SELECT * FROM scores WHERE id = %s", (score_id,))
            score_data = cursor.fetchone()

            if not score_data:
                return {"message": "score not found"}, 404

            cursor.execute(
                "SELECT * FROM maps WHERE md5 = %s", (score_data["map_md5"])
            )
            map_data = cursor.fetchone()

            cursor.execute(
                "SELECT * FROM users WHERE id = %s", (score_data["userid"])
            )
            player_data = cursor.fetchone()

        return api_method(api, score_data, map_data, player_data)

    return _get_score_data


@namespace.route("/<int:score_id>")
class ScoresAPI(Resource):
    @resolve_score_data
    def get(self, score_data, map_data, player_data):
        online_ids = fetch_online_player_ids()

        score_data["beatmap"] = map_data
        score_data["player"] = player_data
        score_data["player"]["online"] = player_data["id"] in online_ids

        return score_schema.dump(score_data)

    @jwt_required()
    @resolve_score_data
    def patch(self, score_data, map_data, player_data):
        if str(player_data["id"]) != get_jwt_identity():
            abort(403)

        args = score_edit_schema.load(request.get_json())

        if "pinned" not in args:
            return "", 204

        new_pos = args["pinned"]

        db.ping()
        with db.cursor() as cursor:
            # the `pinned` field is a number for custom sorting
            cursor.execute(
                "SELECT pinned FROM scores WHERE id = %s",
                (score_data["id"],),
            )

            old_pos = cursor.fetchone().get("pinned")

            if not (new_pos or old_pos) or new_pos == old_pos:
                return "", 204

            # if inserting a new pin, shift subsequent pins forward
            if new_pos and not old_pos:
                cursor.execute("""
                    UPDATE scores
                    SET pinned = pinned + 1
                    WHERE pinned >= %s && userid = %s
                """, (new_pos, player_data["id"]))

            # if unpinning, shift subsequent pins back to fill gaps
            elif old_pos and not new_pos:
                cursor.execute("""
                    UPDATE scores
                    SET pinned = pinned - 1
                    WHERE pinned > %s && userid = %s
                """, (old_pos, player_data["id"]))

            # if reordering, make a gap and shift other pins
            elif new_pos < old_pos:
                cursor.execute("""
                    UPDATE scores
                    SET pinned = pinned + 1
                    WHERE pinned < %s && pinned >= %s && userid = %s
                """, (old_pos, new_pos, player_data["id"]))

            elif new_pos > old_pos:
                cursor.execute("""
                    UPDATE scores
                    SET pinned = pinned - 1
                    WHERE pinned > %s && pinned <= %s && userid = %s
                """, (old_pos, new_pos, player_data["id"]))

            cursor.execute(
                "UPDATE scores SET pinned = %s WHERE id = %s",
                (new_pos, score_data["id"]),
            )

        return "", 204


@namespace.route("/<int:score_id>/screen")
class ScoresScreenAPI(Resource):
    @resolve_score_data
    def get(self, score_data, map_data, player_data):
        font_exists = replay.get_font_path(download=True)
        default_skin_exists = skins.check_for_default_skin(download=True)

        if not (font_exists and default_skin_exists):
            return {"message": "score screen service is unavailable"}, 503

        if score_data["status"] == 0:
            return {"message": "score was not completed"}, 404

        if map_data is None:
            return {"message": "map not found for that score"}, 404

        img = replay.get_replay_screen(
            score_data, map_data, player_data["name"], str(player_data["id"])
        ).convert("RGB")

        img_buffer = BytesIO()
        img.save(
            img_buffer,
            "JPEG",
            quality=95,
            optimize=True,
            progressive=True
        )

        img_buffer.seek(0)
        return send_file(img_buffer, mimetype="image/jpeg")


@namespace.route("")
class ScoresQueryAPI(Resource):
    def _fetch_for_query(self, args):
        sort_field = score_options_schema._SORT_OPTIONS[args["sort"]]
        order_by_query = f"ORDER BY s.{sort_field} DESC"

        # begin with the simpler filter options
        filter_fields = []
        filter_values = []

        for filter_by in ("mods", "grade", "mode"):
            if filter_by in args:
                filter_fields.append(f"s.{filter_by} = %s")
                filter_values.append(args[filter_by])

        if "pinned" in args:
            filter_fields.append(
                "s.pinned > 0" if args["pinned"] else "s.pinned = 0"
            )

        # now onto the slightly more involved filters
        if "beatmap" in args:
            if args["beatmap"].isdigit():
                filter_fields.append("m.id = %s")
            else:
                filter_fields.append("s.map_md5 = %s")

            filter_values.append(args["beatmap"])

        if "player" in args:
            if args["player"].isdigit():
                filter_fields.append("s.userid = %s")
            else:
                filter_fields.append("u.name = %s")

            filter_values.append(args["player"])

        # status is "passed" by default
        status = score_options_schema._STATUS_ALIASES[args["status"]]
        filter_fields.append(
            "(" + " OR ".join(f"s.status = {s}" for s in status) + ")"
        )

        # one more filter: if we're sorting by pp, we should only
        # return scores on pp-awarding maps (ranked or approved).
        if sort_field == "pp":
            filter_fields.append("(m.status = 2 OR m.status = 3)")

        filter_query = ""
        if filter_fields:
            filter_query = "WHERE " + " AND ".join(filter_fields)

        db.ping()
        with db.cursor() as cursor:
            offset = args["limit"] * args["page"]
            cursor.execute(f"""
                SELECT * FROM scores s
                INNER JOIN maps m ON s.map_md5 = m.md5
                INNER JOIN users u ON s.userid = u.id
                {filter_query}
                {order_by_query}
                LIMIT %s OFFSET %s
                """, (*filter_values, args["limit"], offset)
            )

            return cursor.fetchall()

    def _fetch_for_frontpage(self, args):
        db.ping()
        with db.cursor() as cursor:
            cursor.execute("""
                SELECT s.*, m.*, u.* FROM scores s
                INNER JOIN (
                    SELECT t.userid, MAX(t.id) as max_id FROM scores t
                    WHERE t.status = 2
                    GROUP BY t.userid
                ) r ON s.userid = r.userid AND s.id = r.max_id
                INNER JOIN maps m ON s.map_md5 = m.md5
                INNER JOIN users u ON u.id = s.userid
                ORDER BY s.id DESC
                LIMIT %s
                """, args["limit"]
            )

            return cursor.fetchall()

    def get(self):
        args = score_options_schema.load(request.args)
        online_ids = fetch_online_player_ids()

        # we have to handle `sort=frontpage` separately because it is
        # a special case that doesn't work with the other options
        if args["sort"] == "frontpage":
            fetched_data = self._fetch_for_frontpage(args)
        else:
            fetched_data = self._fetch_for_query(args)

        # the data is a mix of map, score, and player properties,
        # which need to be separated to fit the score model
        scores = []
        for score_data in fetched_data:
            score = {}
            beatmap = {}
            player = {}
            for key, value in score_data.items():
                # if the key name matches a column in either model,
                # add it provisionally if it's not already there.
                if key in score_schema.fields and key not in score:
                    score[key] = value

                if key in beatmap_schema.fields and key not in beatmap:
                    beatmap[key] = value

                if key in player_schema.fields and key not in player:
                    player[key] = value

                # in the case of ambiguous keys, there will be a
                # prefix ("s." or "m.") which should take priority
                if key.startswith("s."):
                    score[key[2:]] = value

                elif key.startswith("m."):
                    beatmap[key[2:]] = value

                elif key.startswith("u."):
                    player[key[2:]] = value

            score["beatmap"] = beatmap
            score["player"] = player
            score["player"]["online"] = player["id"] in online_ids
            scores.append(score)

        return models.ScoreSchema().dump(scores, many=True)
