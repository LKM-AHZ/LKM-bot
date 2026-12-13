import pytest
from click.testing import CliRunner

from bot.cli.commands import cmd_init


def test_init_yes_skips_install_confirmation(monkeypatch, tmp_path):
    def fail_confirm(*_args, **_kwargs):
        pytest.fail("-y should skip the installation confirmation")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cmd_init.click, "confirm", fail_confirm)

    result = CliRunner().invoke(cmd_init.init, ["-y"])

    assert result.exit_code == 0, result.output
    assert (tmp_path / ".bot").exists()
    assert (tmp_path / "data" / "config").is_dir()
    assert (tmp_path / "data" / "plugins").is_dir()
    assert (tmp_path / "data" / "temp").is_dir()
    assert not (tmp_path / "data" / "cmd_config.json").exists()
