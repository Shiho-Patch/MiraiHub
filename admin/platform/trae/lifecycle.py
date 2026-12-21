def mount(app):
    from admin.platform.trae.routers.accounts import device_callback as trae_device_callback
    app.add_api_route("/authorize", trae_device_callback, methods=["GET"],
                      include_in_schema=False)
