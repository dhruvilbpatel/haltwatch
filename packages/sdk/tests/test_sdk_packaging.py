from importlib.resources import files


def test_the_package_ships_py_typed() -> None:
    # The "Typing :: Typed" classifier promises inline types; type checkers only use them when
    # the package has a py.typed marker (PEP 561).
    assert files("haltwatch").joinpath("py.typed").is_file()
