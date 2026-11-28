from pathlib import Path

import pytest

import svitlo.__main__ as main_module
from svitlo.__main__ import main
from svitlo.config import Settings


def test_main_exits_with_readable_error_without_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)  # no .env here
    monkeypatch.delenv("BOT_TOKEN", raising=False)

    with pytest.raises(SystemExit) as exc:
        main()

    assert exc.value.code not in (0, None)
    assert "BOT_TOKEN" in capsys.readouterr().err


def test_main_runs_the_app_with_the_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "123:abc")
    started: list[Settings] = []

    async def fake_run(settings: Settings) -> None:
        started.append(settings)

    monkeypatch.setattr(main_module, "run", fake_run)

    main()

    (settings,) = started
    assert settings.BOT_TOKEN.get_secret_value() == "123:abc"


def test_ctrl_c_during_startup_exits_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "123:abc")

    async def interrupted(settings: Settings) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(main_module, "run", interrupted)

    main()  # no traceback, no exception
