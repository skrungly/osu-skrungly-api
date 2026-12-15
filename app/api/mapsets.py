import functools

from flask_restx import Resource

from app import db, models
from app.api import api
from app.rates import generate_osz_with_rates

namespace = api.namespace(
    name="mapsets",
    description="retrieve basic mapset info",
)


def resolve_mapset_data(api_method):
    @functools.wraps(api_method)
    def _check_mapset_id(api, set_id):
        db.ping()
        with db.cursor() as cursor:
            cursor.execute(
                "SELECT * FROM maps WHERE set_id = %s",
                (set_id,)
            )

            mapset = cursor.fetchall()

        if mapset:
            return api_method(api, mapset)

        return {"message": "mapset does not exist in the database"}, 404

    return _check_mapset_id


@namespace.route("/<int:set_id>")
class BeatmapSetAPI(Resource):
    @resolve_mapset_data
    def get(self, mapset_data):
        return models.BeatmapSchema().dump(mapset_data, many=True)


@namespace.route("/<int:set_id>/download")
class BeatmapSetDownloadAPI(Resource):
    @resolve_mapset_data
    def get(self, mapset_data):
        # since this endpoint doesn't deal with rates, we can just
        # pass any difficulty to get the full unmodified .osz
        task = generate_osz_with_rates.delay(mapset_data[0])
        return {"task": task.id}, 202
