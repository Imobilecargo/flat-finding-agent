"""Configuration loading: config.yaml + profile.md + .env from the flatfind home dir.

The home dir is $FLATFIND_HOME if set, else ~/.flatfind. `flatfind init` scaffolds it.
Secrets live in .env (or real environment variables); everything else in config.yaml.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from dotenv import load_dotenv


class ConfigError(Exception):
    pass


def home_dir() -> Path:
    return Path(os.environ.get("FLATFIND_HOME", Path.home() / ".flatfind"))


@dataclass
class Search:
    url: str
    label: str = ""


@dataclass
class Filters:
    max_price_pcm: int | None = None
    min_price_pcm: int | None = None
    min_beds: int | None = None
    max_beds: int | None = None
    furnished: str = "any"  # furnished | unfurnished | any
    available_within_days: int | None = None
    exclude_keywords: list[str] = field(default_factory=list)


@dataclass
class CommuteDestination:
    name: str
    max_minutes: int
    mode: str = "public_transport"
    address: str | None = None
    lat: float | None = None
    lng: float | None = None


@dataclass
class Commute:
    destinations: list[CommuteDestination] = field(default_factory=list)
    tfl_precision: bool = False


@dataclass
class LLM:
    filter_model: str = "claude-haiku-4-5"
    draft_model: str = "claude-sonnet-5"
    notify_min_score: int = 6
    draft_min_score: int = 8


@dataclass
class Outreach:
    enabled: bool = False
    your_name: str = ""
    about_you: str = ""


@dataclass
class Noise:
    """Main-road proximity via OSM — free noise proxy, on by default."""

    enabled: bool = True
    hard_cutoff_m: int | None = None  # e.g. 30: reject listings <30m from an A-road


@dataclass
class Schedule:
    poll_minutes: int = 10


@dataclass
class Secrets:
    anthropic_api_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None
    alerts_imap_host: str | None = None
    alerts_imap_user: str | None = None
    alerts_imap_password: str | None = None
    smtp_host: str | None = None
    smtp_port: int = 465
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    traveltime_app_id: str | None = None
    traveltime_api_key: str | None = None
    tfl_app_key: str | None = None
    firecrawl_api_key: str | None = None
    serpapi_api_key: str | None = None
    notion_api_key: str | None = None
    notion_database_id: str | None = None


@dataclass
class Config:
    home: Path
    searches: list[Search]
    filters: Filters
    commute: Commute
    llm: LLM
    outreach: Outreach
    schedule: Schedule
    secrets: Secrets
    profile_md: str = ""
    noise: Noise = field(default_factory=Noise)

    @property
    def db_path(self) -> Path:
        return self.home / "flatfind.db"

    @property
    def cache_dir(self) -> Path:
        return self.home / "cache"

    @property
    def artifacts_dir(self) -> Path:
        return self.home / "artifacts"


def _build(cls, data: dict, path: str):
    known = set(cls.__dataclass_fields__)
    unknown = set(data) - known
    if unknown:
        raise ConfigError(f"Unknown key(s) in {path}: {', '.join(sorted(unknown))}")
    return cls(**data)


def load_config(home: Path | None = None) -> Config:
    home = home or home_dir()
    cfg_path = home / "config.yaml"
    if not cfg_path.exists():
        raise ConfigError(
            f"No config found at {cfg_path}. Run `flatfind init` first."
        )
    # utf-8-sig: tolerate the BOM that Notepad and friends prepend on Windows.
    load_dotenv(home / ".env", encoding="utf-8-sig")

    try:
        with open(cfg_path, encoding="utf-8-sig") as f:
            raw = yaml.safe_load(f) or {}
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        raise ConfigError(f"Could not parse {cfg_path}: {e}")

    searches = [
        _build(Search, s, "searches") for s in raw.get("searches", [])
    ]
    if not searches:
        raise ConfigError("config.yaml must define at least one entry under `searches:`.")

    commute_raw = dict(raw.get("commute") or {})
    destinations = [
        _build(CommuteDestination, d, "commute.destinations")
        for d in commute_raw.pop("destinations", [])
    ]
    commute = _build(Commute, commute_raw, "commute")
    commute.destinations = destinations

    filters = _build(Filters, raw.get("filters") or {}, "filters")
    if filters.furnished not in ("furnished", "unfurnished", "any"):
        raise ConfigError("filters.furnished must be furnished | unfurnished | any")

    profile_path = home / "profile.md"
    profile_md = (
        profile_path.read_text(encoding="utf-8-sig", errors="replace")
        if profile_path.exists()
        else ""
    )

    def env(name: str) -> str | None:
        v = os.environ.get(name)
        return v.strip() if v and v.strip() else None

    secrets = Secrets(
        anthropic_api_key=env("ANTHROPIC_API_KEY"),
        telegram_bot_token=env("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=env("TELEGRAM_CHAT_ID"),
        alerts_imap_host=env("ALERTS_IMAP_HOST"),
        alerts_imap_user=env("ALERTS_IMAP_USER"),
        alerts_imap_password=env("ALERTS_IMAP_PASSWORD"),
        smtp_host=env("SMTP_HOST"),
        smtp_port=int(env("SMTP_PORT") or 465),
        smtp_user=env("SMTP_USER"),
        smtp_password=env("SMTP_PASSWORD"),
        smtp_from=env("SMTP_FROM") or env("SMTP_USER"),
        traveltime_app_id=env("TRAVELTIME_APP_ID"),
        traveltime_api_key=env("TRAVELTIME_API_KEY"),
        tfl_app_key=env("TFL_APP_KEY"),
        firecrawl_api_key=env("FIRECRAWL_API_KEY"),
        serpapi_api_key=env("SERPAPI_API_KEY"),
        notion_api_key=env("NOTION_API_KEY"),
        notion_database_id=env("NOTION_DATABASE_ID"),
    )

    cfg = Config(
        home=home,
        searches=searches,
        filters=filters,
        commute=commute,
        llm=_build(LLM, raw.get("llm") or {}, "llm"),
        outreach=_build(Outreach, raw.get("outreach") or {}, "outreach"),
        schedule=_build(Schedule, raw.get("schedule") or {}, "schedule"),
        noise=_build(Noise, raw.get("noise") or {}, "noise"),
        secrets=secrets,
        profile_md=profile_md,
    )
    cfg.cache_dir.mkdir(parents=True, exist_ok=True)
    cfg.artifacts_dir.mkdir(parents=True, exist_ok=True)
    return cfg
