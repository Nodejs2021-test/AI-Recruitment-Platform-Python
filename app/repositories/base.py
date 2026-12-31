"""The one place where rows are read from and written to Supabase."""
from typing import Any, List, Optional, Union

from app.core.concurrency import run_query
from app.core.database import supabase_admin


class Repository:
    """Common queries for one table. Filters are given as column=value."""

    def __init__(self, table_name: str) -> None:
        self.table_name = table_name

    def table(self) -> Any:
        """Query builder for anything the methods below do not cover."""
        return supabase_admin.table(self.table_name)

    @staticmethod
    def _filtered(query: Any, filters: dict) -> Any:
        if not filters:
            raise ValueError("A filter is required")
        for column, value in filters.items():
            query = query.eq(column, value)
        return query

    async def find_one(self, columns: str = "*", **filters: Any) -> Optional[dict]:
        return (await run_query(self._filtered(self.table().select(columns), filters).maybe_single())).data

    async def insert(self, rows: Union[dict, List[dict]]) -> List[dict]:
        return (await run_query(self.table().insert(rows))).data or []

    async def update(self, values: dict, **filters: Any) -> List[dict]:
        """Returns the changed rows, so a caller can tell whether its condition still held."""
        return (await run_query(self._filtered(self.table().update(values), filters))).data or []

    async def delete(self, **filters: Any) -> List[dict]:
        return (await run_query(self._filtered(self.table().delete(), filters))).data or []
