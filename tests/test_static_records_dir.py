"""Tests for static records directory loading."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from chasquidns.config import SidecarConfig, StaticRecord
from chasquidns.sidecar.runner import SidecarRunner


def _make_sidecar_config(**overrides) -> SidecarConfig:
    base = {
        "mode": "sidecar",
        "log_level": "debug",
        "host_id": "test.hosts.lan.example",
        "docker": {"socket": "unix:///var/run/docker.sock", "label_prefix": "dns-sync."},
        "servers": [{"url": "https://server.hosts.lan.example:8080", "api_key": "test-key"}],
        "heartbeat_interval": 30,
    }
    base.update(overrides)
    return SidecarConfig(**base)


class TestStaticRecordsDir:
    def test_single_record_object(self, tmp_path: Path) -> None:
        """A YAML file with a single record object."""
        (tmp_path / "web.yml").write_text(yaml.dump({
            "domain": "web.corp.example",
            "record_type": "A",
            "target": "10.0.50.5",
            "description": "web server",
        }))
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 1
        assert runner._static_records[0].domain == "web.corp.example"
        assert runner._static_records[0].target == "10.0.50.5"

    def test_list_of_records(self, tmp_path: Path) -> None:
        """A YAML file with a list of records."""
        records = [
            {"domain": "a.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "host a"},
            {"domain": "b.corp.example", "record_type": "A", "target": "10.0.0.2", "description": "host b"},
        ]
        (tmp_path / "hosts.yaml").write_text(yaml.dump(records))
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 2
        domains = {r.domain for r in runner._static_records}
        assert domains == {"a.corp.example", "b.corp.example"}

    def test_multiple_files(self, tmp_path: Path) -> None:
        """Records from multiple files are combined."""
        (tmp_path / "01-web.yml").write_text(yaml.dump({
            "domain": "web.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "web",
        }))
        (tmp_path / "02-api.yml").write_text(yaml.dump({
            "domain": "api.corp.example", "record_type": "A", "target": "10.0.0.2", "description": "api",
        }))
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 2

    def test_combined_with_inline(self, tmp_path: Path) -> None:
        """Directory records combine with inline static_records."""
        (tmp_path / "extra.yml").write_text(yaml.dump({
            "domain": "extra.corp.example", "record_type": "A", "target": "10.0.0.3", "description": "extra",
        }))
        config = _make_sidecar_config(
            static_records=[{"domain": "inline.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "inline"}],
            static_records_dir=str(tmp_path),
        )
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 2
        domains = {r.domain for r in runner._static_records}
        assert domains == {"inline.corp.example", "extra.corp.example"}

    def test_invalid_entry_skipped(self, tmp_path: Path) -> None:
        """Invalid entries are skipped, valid ones still loaded."""
        records = [
            {"domain": "good.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "good"},
            {"domain": "bad.corp.example"},  # missing required fields
        ]
        (tmp_path / "mixed.yml").write_text(yaml.dump(records))
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 1
        assert runner._static_records[0].domain == "good.corp.example"

    def test_malformed_yaml_skipped(self, tmp_path: Path) -> None:
        """Malformed YAML files are skipped."""
        (tmp_path / "good.yml").write_text(yaml.dump({
            "domain": "good.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "good",
        }))
        (tmp_path / "bad.yml").write_text("{{invalid yaml::")
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 1

    def test_empty_file_skipped(self, tmp_path: Path) -> None:
        """Empty YAML files are harmless."""
        (tmp_path / "empty.yml").write_text("")
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 0

    def test_nonexistent_dir_logs_error(self, tmp_path: Path) -> None:
        """Non-existent directory doesn't crash, just logs error."""
        config = _make_sidecar_config(static_records_dir=str(tmp_path / "nope"))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 0

    def test_no_dir_configured(self) -> None:
        """No static_records_dir means no directory loading."""
        config = _make_sidecar_config()
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 0

    def test_non_yaml_files_ignored(self, tmp_path: Path) -> None:
        """Only .yml and .yaml files are loaded."""
        (tmp_path / "record.yml").write_text(yaml.dump({
            "domain": "a.corp.example", "record_type": "A", "target": "10.0.0.1", "description": "yes",
        }))
        (tmp_path / "notes.txt").write_text("this is not yaml config")
        (tmp_path / "data.json").write_text('{"domain": "no.corp.example"}')
        config = _make_sidecar_config(static_records_dir=str(tmp_path))
        runner = SidecarRunner(config)
        assert len(runner._static_records) == 1
