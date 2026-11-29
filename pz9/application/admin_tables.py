"""Read-only database inspection within the owning service's database."""

import json
from math import ceil

from fastapi import APIRouter, HTTPException, Query
from fastapi.encoders import jsonable_encoder
from sqlalchemy import JSON, MetaData, Table, Text, cast, func, inspect, or_, select

from application.tables import BASES


TABLE_LABELS = {
    "employees": "Сотрудники",
    "contacts": "Контакты",
    "sessions": "Сеансы входа",
    "admin_alerts": "Уведомления руководителю",
    "schedules": "Графики дежурств",
    "duty_shifts": "Смены",
    "default_duty": "Дежурный по умолчанию",
    "incidents": "Инциденты",
    "incident_history": "История обработки",
    "incident_events": "События инцидентов",
    "outbox": "Доставка оповещений",
    "escalation_policies": "Правила эскалации",
    "escalation_steps": "Ступени правил",
    "notification_jobs": "Задачи обзвона",
    "escalation_logs": "Журнал эскалации",
    "call_logs": "Журнал звонков",
    "calls": "Журнал звонков",
    "migration_state": "Состояние миграции",
}


def sensitive(name):
    return any(part in name.lower() for part in ("password", "token", "secret"))


def redact(value):
    if isinstance(value, dict):
        return {
            key: "[скрыто]" if sensitive(key) else redact(item)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def public_value(column, value):
    if sensitive(column.name) and value is not None:
        return "[скрыто]"
    if column.name == "payload" and isinstance(value, str):
        # The legacy telephone store keeps JSON in a TEXT column.
        try:
            value = json.loads(value)
        except ValueError:
            pass
    return redact(value)


class TableBrowser:
    def __init__(self, engine, kind, table_names=None):
        self.engine = engine
        self.kind = kind
        # The allowlist excludes other contexts and database system tables.
        self.tables = (
            {name: None for name in table_names}
            if table_names is not None
            else dict(BASES[kind].metadata.tables)
        )

    def available_tables(self):
        names = set(inspect(self.engine).get_table_names())
        return sorted((set(self.tables) | {"migration_state"}) & names)

    def table(self, name):
        if name not in self.available_tables():
            raise HTTPException(404, "Таблица не найдена в выбранной базе")
        table = self.tables.get(name)
        if table is None:
            table = Table(name, MetaData(), autoload_with=self.engine)
        return table

    def catalog(self):
        tables = []
        with self.engine.connect() as db:
            for name in self.available_tables():
                table = self.table(name)
                tables.append(
                    {
                        "name": name,
                        "label": TABLE_LABELS.get(name, name),
                        "count": db.scalar(select(func.count()).select_from(table)),
                    }
                )
        return {
            "service": self.kind,
            "database": self.engine.url.database or ":memory:",
            "tables": tables,
        }

    def records(self, name, page=1, page_size=25, q="", sort=None, direction="asc"):
        table = self.table(name)
        primary = list(table.primary_key.columns)
        default_order = [column for column in primary if not sensitive(column.name)] or [
            column for column in table.c if not sensitive(column.name)
        ]
        order = table.c.get(sort) if sort else default_order[0]
        if order is None or (sort and sensitive(sort)):
            raise HTTPException(422, "Недопустимый столбец сортировки")
        query = select(table)
        q = q.strip()
        if q:
            searchable = [
                cast(column, Text).icontains(q, autoescape=True)
                for column in table.c
                if not sensitive(column.name)
                and column.name != "payload"
                and not isinstance(column.type, JSON)
            ]
            query = query.where(or_(*searchable))
        count = select(func.count()).select_from(query.subquery())
        with self.engine.connect() as db:
            total = db.scalar(count)
            pages = max(1, ceil(total / page_size))
            page = min(page, pages)
            order_expression = cast(order, Text) if isinstance(order.type, JSON) else order
            query = query.order_by(
                order_expression.desc() if direction == "desc" else order_expression.asc(),
                *(column.asc() for column in primary if column.name != order.name),
            )
            rows = [
                {
                    column.name: public_value(column, row[column.name])
                    for column in table.c
                }
                for row in db.execute(
                    query.offset((page - 1) * page_size).limit(page_size)
                ).mappings()
            ]
        return jsonable_encoder(
            {
                "service": self.kind,
                "database": self.engine.url.database or ":memory:",
                "name": name,
                "label": TABLE_LABELS.get(name, name),
                "columns": [
                    {
                        "name": column.name,
                        "type": str(column.type.compile(dialect=self.engine.dialect)),
                        "nullable": column.nullable,
                        "primary_key": column.primary_key,
                        "foreign_keys": sorted(
                            key.target_fullname for key in column.foreign_keys
                        ),
                        "hidden": sensitive(column.name),
                    }
                    for column in table.c
                ],
                "rows": rows,
                "total": total,
                "page": page,
                "page_size": page_size,
                "pages": pages,
                "q": q,
                "sort": order.name,
                "direction": direction,
            }
        )


def mount_admin_tables(app, browser, dependencies=None):
    router = APIRouter(prefix="/admin", dependencies=dependencies or [])

    @router.get("/tables")
    def tables():
        return browser.catalog()

    @router.get("/tables/{table_name}")
    def records(
        table_name: str,
        page: int = Query(default=1, ge=1, le=1_000_000),
        page_size: int = Query(default=25, ge=1, le=100),
        q: str = Query(default="", max_length=200),
        sort: str | None = Query(default=None, max_length=100),
        direction: str = Query(default="asc", pattern="^(asc|desc)$"),
    ):
        return browser.records(table_name, page, page_size, q, sort, direction)

    app.include_router(router)
