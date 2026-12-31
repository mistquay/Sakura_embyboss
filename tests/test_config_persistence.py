"""隔离的最小配置替身，验证保存时不截断先前的配置文件。"""
import json
from types import SimpleNamespace as NS

import pytest

from bot.schemas.schemas import Config


@pytest.mark.parametrize("invalid", [TypeError, "invalid-utf8"])
def test_failed_serialization_keeps_the_previous_config(tmp_path, monkeypatch, invalid):
    monkeypatch.chdir(tmp_path)
    previous = b'{"schedall": {"check_ex": true}}'
    path = tmp_path / "config.json"
    path.write_bytes(previous)

    def dump(**kwargs):
        if invalid is TypeError:
            raise TypeError
        return {"name": "\ud800"}

    with pytest.raises((TypeError, UnicodeError)):
        Config.save_config(NS(model_dump=dump))
    assert path.read_bytes() == previous


def test_save_preserves_bind_mounted_inode_and_truncates_old_tail(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.json"
    path.write_text('{"previous": "longer than the new content"}', encoding="utf-8")
    old_inode = path.stat().st_ino
    Config.save_config(NS(model_dump=lambda **kw: {"name": "用户"}))
    assert path.stat().st_ino == old_inode
    assert json.loads(path.read_text(encoding="utf-8")) == {"name": "用户"}


def test_interrupted_write_attempts_to_restore_previous_config(tmp_path, monkeypatch):
    from bot.schemas import schemas
    monkeypatch.chdir(tmp_path)
    path = tmp_path / "config.json"
    previous = b'{"version": 1}'
    path.write_bytes(previous)

    def interrupt(*args, **kwargs):
        f = open(*args, **kwargs)
        original_write = f.write

        def write(data):
            original_write(data[:3])
            f.flush()
            f.write = original_write
            raise OSError("write interrupted")

        f.write = write
        return f

    monkeypatch.setattr(schemas, "open", interrupt, raising=False)
    with pytest.raises(OSError):
        Config.save_config(NS(model_dump=lambda **kw: {"version": 2}))
    assert path.read_bytes() == previous
