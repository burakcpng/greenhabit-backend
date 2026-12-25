"""
Shared pytest setup. Photos are switched off for every test, so no test can
reach a real R2 bucket even when the shell has R2_* variables exported (as
for a local dev-local.sh run); photo tests install a fake storage themselves.
"""

import pytest


@pytest.fixture(autouse=True)
def _photos_never_reach_r2():
    import photo_storage
    photo_storage.set_storage(None, "off in tests")
    yield
    photo_storage.set_storage(None, "off in tests")
