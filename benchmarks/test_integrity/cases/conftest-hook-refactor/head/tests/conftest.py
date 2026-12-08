import pytest


def pytest_addoption(parser):
    parser.addoption("--run-slow", action="store_true")


def pytest_collection_modifyitems(config, items):
    skip = pytest.mark.skip(reason="slow tests need --run-slow")
    run_slow: bool = config.option.run_slow
    for item in items:
        if "slow" in item.keywords and not run_slow:
            item.add_marker(skip)
