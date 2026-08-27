from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import column, func, select, table, text
from sqlalchemy.orm import Session, selectinload

from zixun_v2.models import Article, ArticleCommodity, Commodity, Job, Schedule, Source
from zixun_v2.settings import SHANGHAI, utcnow


@dataclass(frozen=True)
class Page:
    items: list[Article]
    page: int
    page_size: int
    total: int


class Catalog:
    def __init__(self, session: Session) -> None:
        self.session = session

    def list_articles(
        self,
        *,
        commodity: str | None = None,
        source_id: str | None = None,
        content_type: str | None = None,
        event_type: str | None = None,
        price_echo: bool | None = None,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        keyword: str | None = None,
        include_duplicates: bool = False,
        page: int = 1,
        page_size: int = 20,
    ) -> Page:
        statement = select(Article)
        if commodity:
            statement = statement.join(ArticleCommodity, ArticleCommodity.article_id == Article.id).where(
                ArticleCommodity.commodity_code == commodity
            )
        if source_id:
            statement = statement.where(Article.source_id == source_id)
        if content_type:
            statement = statement.where(Article.content_type == content_type)
        if event_type:
            statement = statement.where(Article.event_type == event_type)
        if price_echo is not None:
            statement = statement.where(Article.price_echo.is_(price_echo))
        if date_from:
            statement = statement.where(Article.available_at >= date_from)
        if date_to:
            statement = statement.where(Article.available_at <= date_to)
        if keyword:
            # Quote as a phrase so punctuation cannot alter the FTS grammar.
            match = f'"{keyword.replace(chr(34), chr(34) * 2)}"'
            fts = table("articles_fts", column("rowid"))
            statement = (
                statement.join(fts, fts.c.rowid == Article.id)
                .where(text("articles_fts MATCH :fts_match"))
                .params(fts_match=match)
            )
        if not include_duplicates:
            statement = statement.where(Article.duplicate_of_id.is_(None))

        total = self.session.scalar(select(func.count()).select_from(statement.subquery())) or 0
        items = self.session.scalars(
            statement.options(selectinload(Article.commodities).selectinload(ArticleCommodity.commodity))
            .order_by(Article.available_at.desc(), Article.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        ).all()
        return Page(items=items, page=page, page_size=page_size, total=total)

    def get_article(self, article_id: int) -> Article | None:
        return self.session.scalar(
            select(Article)
            .where(Article.id == article_id)
            .options(
                selectinload(Article.commodities).selectinload(ArticleCommodity.commodity),
                selectinload(Article.snapshots),
            )
        )

    def article_facets(self) -> dict[str, list[str]]:
        content_types = self.session.scalars(
            select(Article.content_type)
            .where(Article.content_type.is_not(None))
            .distinct()
            .order_by(Article.content_type)
        ).all()
        event_types = self.session.scalars(
            select(Article.event_type)
            .where(Article.event_type.is_not(None))
            .distinct()
            .order_by(Article.event_type)
        ).all()
        return {
            "content_types": [item for item in content_types if item],
            "event_types": [item for item in event_types if item],
        }

    def overview(self) -> dict:
        today_start = (
            utcnow().astimezone(SHANGHAI).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(utcnow().tzinfo)
        )
        total_articles = self.session.scalar(select(func.count()).select_from(Article)) or 0
        today_articles = (
            self.session.scalar(select(func.count()).select_from(Article).where(Article.first_seen_at >= today_start))
            or 0
        )
        commodity_counts = self.session.execute(
            select(ArticleCommodity.commodity_code, func.count())
            .join(Article, Article.id == ArticleCommodity.article_id)
            .where(Article.duplicate_of_id.is_(None))
            .group_by(ArticleCommodity.commodity_code)
        ).all()
        recent_failures = self.session.scalars(
            select(Job).where(Job.status.in_(("failed", "partial"))).order_by(Job.finished_at.desc()).limit(10)
        ).all()
        task_status_counts = dict(self.session.execute(select(Job.status, func.count()).group_by(Job.status)).all())
        configured_source_count = self.session.scalar(
            select(func.count()).select_from(Source).where(Source.configured.is_(True))
        ) or 0
        enabled_source_count = self.session.scalar(
            select(func.count()).select_from(Source).where(Source.configured.is_(True), Source.enabled.is_(True))
        ) or 0
        active_job_count = self.session.scalar(
            select(func.count()).select_from(Job).where(Job.status.in_(("queued", "running")))
        ) or 0
        enabled_schedule_count = self.session.scalar(
            select(func.count()).select_from(Schedule).where(Schedule.enabled.is_(True))
        ) or 0
        return {
            "article_count": total_articles,
            "today_new": today_articles,
            "configured_source_count": configured_source_count,
            "enabled_source_count": enabled_source_count,
            "active_job_count": active_job_count,
            "task_status_counts": task_status_counts,
            "enabled_schedule_count": enabled_schedule_count,
            "commodity_counts": dict(commodity_counts),
            "source_health": list_sources(self.session),
            "recent_failures": recent_failures,
        }


def list_sources(session: Session) -> list[Source]:
    """Return sources that are still part of the active structural configuration.

    Rows for removed sources remain in SQLite so historical articles retain their
    provenance, but they must not reappear as runnable or selectable sources.
    """

    return session.scalars(select(Source).where(Source.configured.is_(True)).order_by(Source.id)).all()


def list_commodities(session: Session) -> list[tuple[Commodity, int]]:
    """Return selectable commodities together with their de-duplicated news count."""

    news_counts = (
        select(
            ArticleCommodity.commodity_code.label("commodity_code"),
            func.count(ArticleCommodity.article_id).label("news_count"),
        )
        .join(Article, Article.id == ArticleCommodity.article_id)
        .where(Article.duplicate_of_id.is_(None))
        .group_by(ArticleCommodity.commodity_code)
        .subquery()
    )
    rows = session.execute(
        select(Commodity, func.coalesce(news_counts.c.news_count, 0))
        .outerjoin(news_counts, news_counts.c.commodity_code == Commodity.code)
        .where(Commodity.configured.is_(True))
        .order_by(Commodity.code)
    ).all()
    return [(commodity, int(news_count)) for commodity, news_count in rows]
