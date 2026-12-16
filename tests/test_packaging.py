import json
import os
import re
from pathlib import Path

from apex.models import Label

ROOT = Path(__file__).parent.parent


def test_label_schema_file_is_current():
    on_disk = json.loads((ROOT / "data/labels.schema.json").read_text())
    assert on_disk == Label.model_json_schema()


def test_env_example_lists_every_variable_the_code_reads():
    documented = set(re.findall(r"^([A-Z_]+)=", (ROOT / ".env.example").read_text(), re.M))
    used = set()
    for file in (ROOT / "src").rglob("*.py"):
        used |= set(re.findall(r"[\"']((?:APEX|LANGFUSE)_[A-Z_]+)[\"']", file.read_text()))
    used |= {"APEX_IMAP_HOST", "ANTHROPIC_API_KEY"}
    assert used - documented - {"APEX_ACTOR"} == set()


def test_no_secrets_or_model_names_in_code():
    for file in (ROOT / "src").rglob("*.py"):
        text = file.read_text()
        assert not re.search(r"sk-ant-|claude-(opus|sonnet|haiku|fable)", text), file


def test_dotenv_does_not_override_the_environment(tmp_path, monkeypatch):
    from apex.config import load_dotenv

    (tmp_path / ".env").write_text('# c\nAPEX_T_A="from file"\nAPEX_T_B=file\n')
    monkeypatch.setenv("APEX_T_B", "real")
    load_dotenv(tmp_path / ".env")
    assert (os.environ.pop("APEX_T_A"), os.environ["APEX_T_B"]) == ("from file", "real")
