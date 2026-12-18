from datetime import date

import pytest

from data.generate_data import generate


@pytest.fixture(scope="session")
def dataset_dir(tmp_path_factory):
    # Fixed end date + fixed seed = identical data on every machine and every day.
    out = tmp_path_factory.mktemp("data")
    generate(out, end_date=date(2026, 1, 31))
    return out


@pytest.fixture(autouse=True)
def isolated_env(dataset_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(dataset_dir))
    monkeypatch.setenv("LOGS_DIR", str(tmp_path / "logs"))
    # Tests must never call a real LLM, even if the developer has a key exported.
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
