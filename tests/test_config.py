"""Unit tests for YAML + environment/.env configuration loading."""

from __future__ import annotations

from pathlib import Path

import pytest

from app.config import load_config


def test_load_config_reads_yaml_and_env_secrets(tmp_path: Path) -> None:
    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        """
backend: mock
work_dir: ./work_data
printers:
  "1": "Canon Office 1"
default_printer: "1"
print_defaults:
  paper: "A4"
  copies: 1
  duplex: false
  auto_rotate: true
  fit: true
limits:
  max_file_size_mb: 50
  allowed_extensions: [".pdf", ".jpg", ".png"]
security:
  allowed_staff_ids: ["yaml_user"]
""",
        encoding="utf-8",
    )

    cfg = load_config(
        config_path=cfg_file,
        env={
            "DINGTALK_CLIENT_ID": "env_cid",
            "DINGTALK_CLIENT_SECRET": "env_secret",
            "DINGTALK_ROBOT_CODE": "env_robot",
            "ALLOWED_STAFF_IDS": "env_owner_1, env_owner_2",
        },
    )
    assert cfg.backend == "mock"
    assert cfg.work_dir == (tmp_path / "work_data").resolve()
    assert cfg.get_printer("1").system_name == "Canon Office 1"
    assert cfg.credentials.is_complete() is True
    assert cfg.credentials.client_secret == "env_secret"
    # Env ALLOWED_STAFF_IDS overrides YAML security list
    assert cfg.allowed_staff_ids == frozenset({"env_owner_1", "env_owner_2"})


def test_load_config_rejects_invalid_backend(tmp_path: Path) -> None:
    cfg_file = tmp_path / "bad.yaml"
    cfg_file.write_text(
        """
backend: invalid_backend
printers:
  "1": "P1"
default_printer: "1"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="不支持的打印后端"):
        load_config(config_path=cfg_file, env={})
