from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SUPPORTED_ATS = {"greenhouse", "lever", "ashby", "smartrecruiters", "workday", "bamboohr", "html"}
SUPPORTED_GITHUB = {"simplify_json", "markdown"}


class ConfigError(ValueError):
    pass


@dataclass
class AppConfig:
    filters: dict[str, Any]
    github_sources: list[dict[str, Any]]
    watchlist: list[dict[str, Any]]
    watchlist_defaults: dict[str, Any] = field(default_factory=dict)


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise ConfigError(f"Missing config file: {path}")
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path} must contain a YAML mapping at top level")
    return data


def _validate_company(c: dict[str, Any], idx: int) -> None:
    name = c.get("name") or f"#{idx}"
    ats = c.get("ats")
    if ats not in SUPPORTED_ATS:
        raise ConfigError(f"watchlist company {name}: unsupported ats {ats!r} (use one of {sorted(SUPPORTED_ATS)})")
    required = {
        "greenhouse": ["token"], "lever": ["token"], "ashby": ["token"], "smartrecruiters": ["token"],
        "bamboohr": ["token"],
        "workday": ["host", "tenant", "site"], "html": ["url"],
    }[ats]
    missing = [k for k in required if not c.get(k)]
    if missing:
        raise ConfigError(f"watchlist company {name}: missing {missing} for ats={ats}")
    if not c.get("name"):
        raise ConfigError(f"watchlist entry #{idx} needs a name")


def load_config(config_dir: str | Path = "config") -> AppConfig:
    d = Path(config_dir)
    filters = _load_yaml(d / "filters.yaml")
    sources = _load_yaml(d / "sources.yaml")
    watch = _load_yaml(d / "watchlist.yaml")

    github = [s for s in sources.get("github", []) or [] if s.get("enabled", True)]
    for s in github:
        if s.get("type") not in SUPPORTED_GITHUB:
            raise ConfigError(f"github source {s.get('key')}: unsupported type {s.get('type')!r}")
        if not s.get("key") or not s.get("url"):
            raise ConfigError(f"github source needs key and url: {s}")

    defaults = watch.get("defaults", {}) or {}
    companies = []
    for i, c in enumerate(watch.get("companies", []) or []):
        merged = {**defaults, **c}
        if not merged.get("enabled", True):
            continue
        _validate_company(merged, i)
        companies.append(merged)
    keys = [c["name"].lower() for c in companies]
    dupes = {k for k in keys if keys.count(k) > 1}
    if dupes:
        raise ConfigError(f"duplicate watchlist names: {sorted(dupes)}")
    return AppConfig(filters=filters, github_sources=github, watchlist=companies, watchlist_defaults=defaults)
