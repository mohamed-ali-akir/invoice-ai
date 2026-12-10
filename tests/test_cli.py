import io
from pathlib import Path

import pytest

from invoice_ai.cli import main
from invoice_ai.storage.db import Store


def run(monkeypatch: pytest.MonkeyPatch, args: list[str], stdin: str = "") -> int:
    monkeypatch.setattr("sys.stdin", io.StringIO(stdin))
    return main(args)


def test_account_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    data = ["--data", str(tmp_path)]
    pw = "mot-de-passe-assez-long\n"
    assert run(monkeypatch, ["user", "add", "ana", "--password-stdin", *data], pw) == 0
    assert run(monkeypatch, ["user", "add", "ana", "--password-stdin", *data], pw) == 1
    assert run(monkeypatch, ["user", "add", "bo", "--password-stdin", *data], "court\n") == 1
    assert run(monkeypatch, ["user", "role", "ana", "--role", "approver", *data]) == 0
    assert run(monkeypatch, ["user", "disable", "ana", *data]) == 0
    store = Store(tmp_path / "invoice-ai.sqlite3")
    user = store.user("ana")
    assert user is not None and user.role == "approver" and not user.active
    assert run(monkeypatch, ["user", "disable", "inconnu", *data]) == 1


def test_backup_copies_database_and_files_but_not_the_session_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = Store(tmp_path / "data" / "invoice-ai.sqlite3")
    source = tmp_path / "f.pdf"
    source.write_bytes(b"%PDF-1")
    store.add_document(source, tmp_path / "data" / "files")
    (tmp_path / "data" / "session.key").write_text("ab" * 32, encoding="ascii")
    out = tmp_path / "saves"
    assert run(monkeypatch, ["backup", "--data", str(tmp_path / "data"), "--out", str(out)]) == 0
    (save,) = out.iterdir()
    assert len(Store(save / "invoice-ai.sqlite3").documents()) == 1
    assert len(list((save / "files").iterdir())) == 1
    assert not (save / "session.key").exists()
