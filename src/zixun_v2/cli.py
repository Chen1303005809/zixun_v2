from __future__ import annotations

import argparse
import logging
from datetime import UTC, datetime

from alembic import command
from alembic.config import Config as AlembicConfig

from zixun_v2.adapters import AdapterRegistry
from zixun_v2.calibration import CalibrationError, load_calibration_config
from zixun_v2.config import ConfigurationError, load_config
from zixun_v2.config_sync import sync_config
from zixun_v2.db import get_session_factory
from zixun_v2.forecast import (
    ForecastJobConflictError,
    ForecastJobService,
    list_forecast_contracts,
)
from zixun_v2.jobs import JobConflictError, JobService, Worker
from zixun_v2.raw import RawStore
from zixun_v2.settings import REPOSITORY_ROOT, get_settings


def _db_upgrade() -> None:
    settings = get_settings()
    settings.ensure_directories()
    config = AlembicConfig(str(REPOSITORY_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPOSITORY_ROOT / "alembic"))
    config.set_main_option("sqlalchemy.url", settings.resolved_database_url())
    command.upgrade(config, "head")


def _sync() -> dict[str, int]:
    settings = get_settings()
    adapters = AdapterRegistry(settings)
    session = get_session_factory(settings.resolved_database_url())()
    try:
        bundle = load_config(settings, known_adapters=adapters.names)
        result = sync_config(session, bundle)
        session.commit()
        return result
    finally:
        session.close()
        adapters.close()


def command_config_validate(_args: argparse.Namespace) -> int:
    settings = get_settings()
    adapters = AdapterRegistry(settings)
    try:
        bundle = load_config(settings, known_adapters=adapters.names)
        load_calibration_config(settings)
    except (CalibrationError, ConfigurationError, ValueError) as exc:
        print(f"configuration invalid: {exc}")
        return 2
    finally:
        adapters.close()
    print(f"configuration valid: {len(bundle.sources)} sources, {len(bundle.commodities)} commodities")
    return 0


def command_db_upgrade(_args: argparse.Namespace) -> int:
    _db_upgrade()
    print("database upgraded")
    return 0


def command_init(_args: argparse.Namespace) -> int:
    _db_upgrade()
    result = _sync()
    print(f"database initialized; {result}")
    return 0


def command_crawl_enqueue(args: argparse.Namespace) -> int:
    _db_upgrade()
    _sync()
    session = get_session_factory(get_settings().resolved_database_url())()
    try:
        pages = args.pages if args.pages is not None else 5 if args.mode == "backfill" else 1
        job = JobService(session).enqueue(source_id=args.source, mode=args.mode, pages=pages, requested_by="cli")
        session.commit()
    except JobConflictError as exc:
        print(f"job conflict: {exc.existing_job_id}")
        return 3
    finally:
        session.close()
    print(job.id)
    return 0


def command_forecast_contracts(_args: argparse.Namespace) -> int:
    _db_upgrade()
    _sync()
    settings = get_settings()
    session = get_session_factory(settings.resolved_database_url())()
    try:
        contracts = list_forecast_contracts(session, settings)
    finally:
        session.close()
    if not contracts:
        print(f"no valid K-line payloads under {settings.resolved_kline_dir()}")
        return 1
    for contract in contracts:
        label = contract.commodity_name or "unknown"
        print(f"{contract.contract}\t{label}\t{contract.bars}")
    return 0


def command_forecast_enqueue(args: argparse.Namespace) -> int:
    _db_upgrade()
    _sync()
    settings = get_settings()
    session = get_session_factory(settings.resolved_database_url())()
    try:
        options = {
            "lookback_days": args.lookback_days,
            "max_articles": args.max_articles,
            "model": args.model,
            "temperature": args.temperature,
        }
        job = ForecastJobService(session, settings).enqueue(
            contract=args.contract,
            calibrate=not args.without_calibration,
            requested_by="cli",
            calibration_options={key: value for key, value in options.items() if value is not None},
        )
        session.commit()
    except ForecastJobConflictError as exc:
        print(f"forecast conflict: {exc.existing_job_id}")
        return 3
    except KeyError:
        print(f"unknown forecast contract: {args.contract}")
        return 2
    finally:
        session.close()
    print(job.id)
    return 0


def command_worker(args: argparse.Namespace) -> int:
    worker = Worker()
    if args.once:
        return 0 if worker.run_once() else 1
    worker.run_forever()
    return 0


def command_raw_prune(args: argparse.Namespace) -> int:
    try:
        before = datetime.fromisoformat(args.before.replace("Z", "+00:00"))
    except ValueError:
        print("--before must be ISO-8601, for example 2026-01-01T00:00:00+00:00")
        return 2
    if before.tzinfo is None:
        before = before.replace(tzinfo=UTC)
    session = get_session_factory(get_settings().resolved_database_url())()
    try:
        removed = RawStore().prune(session, before.astimezone(UTC))
        session.commit()
    finally:
        session.close()
    print(f"removed {removed} raw snapshot(s)")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="zixun-v2")
    parser.add_argument("-v", "--verbose", action="store_true")
    commands = parser.add_subparsers(dest="command", required=True)

    config = commands.add_parser("config", help="configuration commands")
    config_subcommands = config.add_subparsers(dest="config_command", required=True)
    validate = config_subcommands.add_parser("validate", help="validate YAML configuration")
    validate.set_defaults(func=command_config_validate)

    db = commands.add_parser("db", help="database commands")
    db_subcommands = db.add_subparsers(dest="db_command", required=True)
    upgrade = db_subcommands.add_parser("upgrade", help="apply Alembic migrations")
    upgrade.set_defaults(func=command_db_upgrade)

    init = commands.add_parser("init", help="migrate database and synchronise configuration")
    init.set_defaults(func=command_init)

    crawl = commands.add_parser("crawl", help="crawl job commands")
    crawl_subcommands = crawl.add_subparsers(dest="crawl_command", required=True)
    enqueue = crawl_subcommands.add_parser("enqueue", help="enqueue a crawl")
    enqueue.add_argument("--source", help="source id; omit for all enabled sources")
    enqueue.add_argument("--mode", choices=("latest", "backfill"), default="latest")
    enqueue.add_argument("--pages", type=int, choices=range(1, 21))
    enqueue.set_defaults(func=command_crawl_enqueue)

    forecast = commands.add_parser("forecast", help="Kronos forecast and v2 news calibration commands")
    forecast_subcommands = forecast.add_subparsers(dest="forecast_command", required=True)
    contracts = forecast_subcommands.add_parser("contracts", help="list usable local K-line contracts")
    contracts.set_defaults(func=command_forecast_contracts)
    forecast_enqueue = forecast_subcommands.add_parser("enqueue", help="enqueue a three-day forecast")
    forecast_enqueue.add_argument("--contract", required=True)
    forecast_enqueue.add_argument("--without-calibration", action="store_true")
    forecast_enqueue.add_argument("--lookback-days", type=int, choices=range(1, 31))
    forecast_enqueue.add_argument("--max-articles", type=int, choices=range(1, 51))
    forecast_enqueue.add_argument("--model")
    forecast_enqueue.add_argument("--temperature", type=float)
    forecast_enqueue.set_defaults(func=command_forecast_enqueue)

    worker = commands.add_parser("worker", help="run the single-concurrency worker")
    worker.add_argument("--once", action="store_true", help="process at most one queued job")
    worker.set_defaults(func=command_worker)

    raw = commands.add_parser("raw", help="raw snapshot commands")
    raw_subcommands = raw.add_subparsers(dest="raw_command", required=True)
    prune = raw_subcommands.add_parser("prune", help="delete raw snapshots before a timestamp")
    prune.add_argument("--before", required=True)
    prune.set_defaults(func=command_raw_prune)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
