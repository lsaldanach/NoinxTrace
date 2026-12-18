from importlib import import_module
from importlib.metadata import requires
from importlib.util import find_spec


def test_server_package_is_independent():
    assert import_module("app").__package__ == "app"
    assert find_spec("noinxtrace") is None
    assert not requires("noinxtrace-server")
