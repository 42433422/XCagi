from app.mod_sdk.super_employee import register


def register_fastapi_routes(app, mod_id):
    register(app, mod_id, "xcagi-super-cursor")


def mod_init():
    pass
