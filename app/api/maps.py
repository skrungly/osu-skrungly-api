import functools

from flask import abort, request
from flask_restx import Resource

from app import db, models
from app.api import api
from app.rates import generate_osz_with_rates

namespace = api.namespace(
    name="maps",
    description="retrieve basic map info",
)

beatmap_schema = models.BeatmapSchema()
rate_download_schema = models.BeatmapRateDownloadSchema()
map_options_schema = models.BeatmapsOptionsSchema()


def resolve_map_data(api_method):
    @functools.wraps(api_method)
    def _check_map_id(api, map_id):
        db.ping()
        with db.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM maps WHERE id = %s",
                (map_id,)
            )

            beatmap = cursor.fetchone()

        if beatmap is not None:
            return api_method(api, beatmap)

        return {"message": "map does not exist in the database"}, 404

    return _check_map_id


@namespace.route("/<int:map_id>")
class BeatmapAPI(Resource):
    @resolve_map_data
    def get(self, map_data):
        return beatmap_schema.dump(map_data)


@namespace.route("/<int:map_id>/download")
class BeatmapDownloadAPI(Resource):
    @resolve_map_data
    def get(self, map_data):
        rate_args = request.args.getlist("rate")

        issues = rate_download_schema.validate({"rate": rate_args})
        if issues:
            return issues, 422

        # rate args can be multipliers ("1.1x") or a tempo ("250bpm")
        rates = []
        for arg in rate_args:
            if arg.endswith("x"):
                rates.append(float(arg[:-1]))

            elif arg.endswith("bpm"):
                rates.append(float(arg[:-3]) / map_data["bpm"])

        task = generate_osz_with_rates.delay(map_data, rates)
        return {"task": task.id}, 202


@namespace.route("")
class BeatmapQueryAPI(Resource):
    def get(self):
        args = map_options_schema.load(request.args)

        # handle filtering options before sorting options because
        # we need these first (i.e. if sorting by popularity)
        filter_fields = []
        filter_values = []

        for filter_by in ("frozen", "mode", "set_id"):
            if filter_by in args:
                filter_fields.append(f"m.{filter_by} = %s")
                filter_values.append(args[filter_by])

        status = args.get("status", "all")
        status_values = map_options_schema._STATUS_ALIASES[status]
        filter_fields.append(
            "(" + " OR ".join(f"m.status = {s}" for s in status_values) + ")"
        )

        filter_query = ""
        if filter_fields:
            filter_query = "WHERE " + " AND ".join(filter_fields)

        # now figure out sorting options, including special cases
        sort_field = map_options_schema._SORT_OPTIONS[args["sort"]]

        if sort_field is not None:  # just basic sorting by key
            select_query = f"""
                SELECT m.* FROM maps m
                {filter_query}
                ORDER BY {sort_field} DESC
                LIMIT %s OFFSET %s
                """

        elif args["sort"] == "popular":  # requires special handling!
            # we want to count how many different players are on the
            # leaderboard, which requires joining by best scores.
            if not filter_query:
                filter_query = "WHERE s.status = 2"
            else:
                filter_query += " AND s.status = 2"

            select_query = f"""
                SELECT m.*, count(s.map_md5) AS popularity FROM maps m
                LEFT JOIN scores s ON m.md5 = s.map_md5
                {filter_query} AND s.mode = m.mode
                GROUP BY m.md5
                ORDER BY popularity DESC, m.diff DESC
                LIMIT %s OFFSET %s
                """
        else:
            abort(500)  # this should not be reachable!

        db.ping()
        with db.cursor() as cursor:
            offset = args["limit"] * args["page"]

            cursor.execute(
                select_query,
                (*filter_values, args["limit"], offset)
            )

            fetched_data = cursor.fetchall()

        return models.BeatmapSchema().dump(fetched_data, many=True)
