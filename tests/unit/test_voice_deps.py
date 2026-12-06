from importlib.metadata import version


def test_davey_works_with_pycord_voice():
    # with davey 0.2 py-cord 2.8.1 sends silent audio (Pycord-Development/pycord#3442)
    assert version("davey").startswith("0.1.")
