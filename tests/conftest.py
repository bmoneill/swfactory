import os
import pytest

os.environ["FACTORY_ALLOW_UNSAFE"] = "1"


@pytest.fixture
def store(tmp_path):
    from factory.issues.store import IssueStore
    return IssueStore(tmp_path / "issues", None, "project")
