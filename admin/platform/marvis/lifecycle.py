def validate():
    from importlib import import_module
    check = getattr(import_module(__package__), "check_egress", None)
    if check is not None:
        check(strict=True)
