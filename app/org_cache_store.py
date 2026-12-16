"""Organization profile cache on the shared State owner."""

import json
import sqlite3

from pydantic import BaseModel, Field

from app.state_definitions import state_projection
from app.state_storage import state_json_field, upsert_state


class OrgUserProfile(BaseModel):
    user_id: str
    name: str = ""
    title: str = ""
    open_dingtalk_id: str | None = None
    manager_user_id: str | None = None
    manager_name: str = ""
    department_ids: set[str] = set()
    department_names: set[str] = set()
    org_labels: list[str] = Field(default_factory=list)
    has_subordinate: bool | None = None


class OrgCacheStoreMixin:
    """Persist and query the organization directory and account metadata."""

    def upsert_org_user_profile(
        self,
        user_id: str,
        name: str,
        open_dingtalk_id: str | None,
        manager_user_id: str | None,
        department_ids: set[str],
        title: str = "",
        manager_name: str = "",
        department_names: set[str] | None = None,
        org_labels: list[str] | None = None,
        has_subordinate: bool | None = None,
    ) -> None:
        department_names = department_names or set()
        org_labels = org_labels or []
        values = {
            "user_id": user_id, "name": name, "title": title,
            "open_dingtalk_id": open_dingtalk_id,
            "manager_user_id": manager_user_id, "manager_name": manager_name,
            "department_ids_json": json.dumps(sorted(department_ids), ensure_ascii=False),
            "department_names_json": json.dumps(sorted(department_names), ensure_ascii=False),
            "org_labels_json": json.dumps(org_labels, ensure_ascii=False),
            "has_subordinate": None if has_subordinate is None else int(has_subordinate),
        }
        with self._connect() as db:
            db.execute("begin")
            upsert_state(
                db, "org_user_profiles", values,
                {field: state_json_field(field) for field in values if field != "user_id"}
                | {"fetched_at": "json_quote(current_timestamp)"},
            )

    def get_org_user_profile(self, user_id: str) -> OrgUserProfile | None:
        projection = "(" + state_projection("org_user_profiles") + ")"
        with self._connect() as db:
            row = db.execute(
                f"select * from {projection} where user_id=?",
                (user_id,),
            ).fetchone()
            return self._org_user_profile_from_row(row)

    def find_org_user_by_open_dingtalk_id(
        self, open_dingtalk_id: str
    ) -> OrgUserProfile | None:
        projection = "(" + state_projection("org_user_profiles") + ")"
        with self._connect() as db:
            row = db.execute(
                f"""
                select * from {projection}
                where open_dingtalk_id=?
                """,
                (open_dingtalk_id,),
            ).fetchone()
            return self._org_user_profile_from_row(row)

    def find_org_users_by_name(self, name: str) -> list[OrgUserProfile]:
        projection = "(" + state_projection("org_user_profiles") + ")"
        with self._connect() as db:
            rows = db.execute(
                f"select * from {projection} where name=? order by user_id",
                (name,),
            ).fetchall()
            return [
                profile
                for row in rows
                if (profile := self._org_user_profile_from_row(row)) is not None
            ]

    def list_org_user_ids(self) -> list[str]:
        projection = "(" + state_projection("org_user_profiles") + ")"
        with self._connect() as db:
            rows = db.execute(
                f"select user_id from {projection} order by user_id"
            ).fetchall()
            return [row["user_id"] for row in rows]

    def set_current_user_id(self, user_id: str) -> None:
        self._set_metadata("current_user_id", user_id)

    def get_current_user_id(self) -> str | None:
        return self._get_metadata("current_user_id")

    def set_hr_department_ids(self, department_ids: set[str]) -> None:
        self._set_metadata("hr_department_ids", sorted(department_ids))

    def get_hr_department_ids(self) -> set[str]:
        value = self._get_metadata("hr_department_ids")
        if not isinstance(value, list):
            return set()
        return {str(item) for item in value if item}

    def _set_metadata(self, key: str, value) -> None:
        with self._connect() as db:
            db.execute("begin")
            upsert_state(
                db, "org_cache_metadata",
                {"key": key, "value_json": json.dumps(value, ensure_ascii=False)},
                {"value_json": state_json_field("value_json"),
                 "updated_at": "json_quote(current_timestamp)"},
            )

    def _get_metadata(self, key: str):
        projection = "(" + state_projection("org_cache_metadata") + ")"
        with self._connect() as db:
            row = db.execute(
                f"select value_json from {projection} where key=?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            return json.loads(row["value_json"])

    @staticmethod
    def _org_user_profile_from_row(row: sqlite3.Row | None) -> OrgUserProfile | None:
        if row is None:
            return None
        return OrgUserProfile(
            user_id=row["user_id"],
            name=row["name"],
            title=row["title"],
            open_dingtalk_id=row["open_dingtalk_id"],
            manager_user_id=row["manager_user_id"],
            manager_name=row["manager_name"],
            department_ids=set(json.loads(row["department_ids_json"])),
            department_names=set(json.loads(row["department_names_json"])),
            org_labels=list(json.loads(row["org_labels_json"])),
            has_subordinate=(
                None
                if row["has_subordinate"] is None
                else bool(row["has_subordinate"])
            ),
        )
