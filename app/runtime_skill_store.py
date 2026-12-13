"""Runtime Skill configurations and proof of what was exported or loaded."""

import json
import sqlite3
from collections.abc import Mapping, Sequence

from app.action_skill_config_storage import (
    export_receipt_projection,
    insert_skill_receipt,
    latest_managed_skill_export_receipt as latest_skill_export_receipt,
    latest_skill_load_receipt_for_pid,
    list_skill_load_receipts,
    load_receipt_projection,
)
from app.configs_definitions import config_projection
from app.configs_storage import insert_config, update_config
from app.managed_skills import (
    ManagedSkillExportReceipt,
    RuntimeSkillBinding,
    RuntimeSkillConfig,
    RuntimeSkillLoadReceipt,
)


class RuntimeSkillStoreMixin:
    """Use the Store transaction API for configuration versions and receipts."""

    @staticmethod
    def _managed_skill_export_receipt_from_row(
        row: sqlite3.Row,
    ) -> ManagedSkillExportReceipt:
        return ManagedSkillExportReceipt(
            id=int(row["id"]), revision_id=int(row["revision_id"]),
            sha256=str(row["sha256"]), path=str(row["path"]),
            created_at=str(row["created_at"]),
        )

    def record_managed_skill_export(
        self, revision_id: int, *, sha256: str, path: str
    ) -> ManagedSkillExportReceipt:
        if type(revision_id) is not int or revision_id <= 0:
            raise ValueError("managed Skill export revision is invalid")
        if not isinstance(sha256, str) or not isinstance(path, str) or not path:
            raise ValueError("managed Skill export receipt is malformed")
        with self._immediate_write_transaction() as db:
            revision = db.execute(
                f"select sha256 from ({config_projection('managed_skill_revisions')}) where id=?", (revision_id,)
            ).fetchone()
            if revision is None:
                raise ValueError("managed Skill revision does not exist")
            if str(revision["sha256"]) != sha256:
                raise ValueError("managed Skill export receipt SHA does not match revision")
            receipt_id = insert_skill_receipt(db, "managed_skill_export_receipts", {
                "revision_id": revision_id, "sha256": sha256, "path": path,
            })
            receipt = export_receipt_projection(db, db.execute(
                "select id from actions where record_type='managed_skill_export_receipts' and legacy_key=?",
                (str(receipt_id),),
            ).fetchone()[0])
            return ManagedSkillExportReceipt(**vars(receipt))

    def latest_managed_skill_export_receipt(
        self, revision_id: int
    ) -> ManagedSkillExportReceipt | None:
        with self.read_snapshot():
            with self._connect() as db:
                receipt = latest_skill_export_receipt(db, revision_id)
        return ManagedSkillExportReceipt(**vars(receipt)) if receipt else None

    @staticmethod
    def _runtime_skill_config_from_row(row: sqlite3.Row) -> RuntimeSkillConfig:
        parent_id = row["parent_id"]
        return RuntimeSkillConfig(
            id=int(row["id"]),
            parent_id=int(parent_id) if parent_id is not None else None,
            status=str(row["status"]),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _runtime_skill_binding_from_row(row: sqlite3.Row) -> RuntimeSkillBinding:
        return RuntimeSkillBinding(
            config_id=int(row["config_id"]), skill_id=int(row["skill_id"]),
            revision_id=int(row["revision_id"]), enabled=bool(row["enabled"]),
            load_order=int(row["load_order"]), purpose=str(row["purpose"]),
        )

    @staticmethod
    def _runtime_skill_load_receipt_from_row(
        row: sqlite3.Row,
    ) -> RuntimeSkillLoadReceipt:
        return RuntimeSkillLoadReceipt(
            id=int(row["id"]), config_id=int(row["config_id"]),
            pid=int(row["pid"]), loaded_json=str(row["loaded_json"]),
            error=str(row["error"]), created_at=str(row["created_at"]),
        )

    @staticmethod
    def _normalize_runtime_skill_bindings(
        bindings: Mapping[object, object] | Sequence[object],
    ) -> tuple[tuple[int, int, bool, int, str], ...]:
        raw_items: Sequence[object]
        if isinstance(bindings, Mapping):
            raw_items = tuple(
                {"skill_id": skill_id, "revision_id": revision_id,
                 "enabled": True, "load_order": index, "purpose": ""}
                for index, (skill_id, revision_id) in enumerate(bindings.items())
            )
        elif isinstance(bindings, Sequence) and not isinstance(bindings, (str, bytes)):
            raw_items = bindings
        else:
            raise ValueError("runtime Skill bindings must be a map or list")
        normalized: list[tuple[int, int, bool, int, str]] = []
        for index, item in enumerate(raw_items):
            if not isinstance(item, Mapping):
                raise ValueError("runtime Skill binding must be an object")
            skill_id = item.get("skill_id")
            revision_id = item.get("revision_id")
            enabled = item.get("enabled", True)
            load_order = item.get("load_order", index)
            purpose = item.get("purpose", "")
            if (type(skill_id) is not int or skill_id <= 0 or
                    type(revision_id) is not int or revision_id <= 0 or
                    type(enabled) is not bool or type(load_order) is not int or
                    load_order < 0 or not isinstance(purpose, str)):
                raise ValueError("runtime Skill binding is malformed")
            normalized.append((skill_id, revision_id, enabled, load_order, purpose))
        if len({item[0] for item in normalized}) != len(normalized):
            raise ValueError("runtime Skill binding duplicates a managed Skill")
        if len({item[3] for item in normalized}) != len(normalized):
            raise ValueError("runtime Skill binding duplicates load order")
        return tuple(sorted(normalized, key=lambda item: item[3]))

    def create_runtime_skill_config(
        self,
        bindings: Mapping[object, object] | Sequence[object],
        *,
        expected_parent_id: int | None,
        feedback_iteration_enabled: bool | None = None,
    ) -> RuntimeSkillConfig:
        normalized = self._normalize_runtime_skill_bindings(bindings)
        if feedback_iteration_enabled is not None and type(feedback_iteration_enabled) is not bool:
            raise ValueError("feedback iteration capability must be a boolean")
        with self._immediate_write_transaction() as db:
            latest = db.execute(
                f"select id from ({config_projection('runtime_skill_configs')}) order by id desc limit 1"
            ).fetchone()
            current_parent_id = int(latest["id"]) if latest is not None else None
            if current_parent_id != expected_parent_id:
                raise ValueError("runtime Skill configuration parent conflict")
            for skill_id, revision_id, _enabled, _order, _purpose in normalized:
                revision = db.execute(
                    f"select skill_id from ({config_projection('managed_skill_revisions')}) where id=?",
                    (revision_id,),
                ).fetchone()
                if revision is None or int(revision["skill_id"]) != skill_id:
                    raise ValueError("runtime Skill binding references invalid managed Skill revision")
            config_id = int(insert_config(db, "runtime_skill_configs", {
                "parent_id": expected_parent_id, "status": "pending_restart",
            }).lastrowid)
            if feedback_iteration_enabled is None:
                inherited = db.execute(
                    f"select enabled from ({config_projection('runtime_feedback_iteration_capabilities')}) where config_id=?",
                    (expected_parent_id,),
                ).fetchone()
                feedback_iteration_enabled = bool(inherited["enabled"]) if inherited else True
            insert_config(db, "runtime_feedback_iteration_capabilities", {
                "config_id": config_id, "enabled": int(feedback_iteration_enabled),
            })
            for skill_id, revision_id, enabled, load_order, purpose in normalized:
                insert_config(db, "runtime_skill_bindings", {
                    "config_id": config_id, "skill_id": skill_id,
                    "revision_id": revision_id, "enabled": int(enabled),
                    "load_order": load_order, "purpose": purpose,
                })
            row = db.execute(
                f"select * from ({config_projection('runtime_skill_configs')}) where id=?",
                (config_id,),
            ).fetchone()
            assert row is not None
            return self._runtime_skill_config_from_row(row)

    def get_runtime_skill_config(self, config_id: int) -> RuntimeSkillConfig | None:
        with self._connect() as db:
            row = db.execute(
                f"select * from ({config_projection('runtime_skill_configs')}) where id=?",
                (config_id,),
            ).fetchone()
        return self._runtime_skill_config_from_row(row) if row is not None else None

    def create_runtime_skill_rollback_config(
        self, source_config_id: int, *, expected_parent_id: int | None
    ) -> RuntimeSkillConfig:
        """Create, rather than mutate, a pending configuration from history."""
        bindings = self.list_runtime_skill_bindings(source_config_id)
        if self.get_runtime_skill_config(source_config_id) is None:
            raise ValueError("runtime Skill rollback source does not exist")
        return self.create_runtime_skill_config(
            [
                {
                    "skill_id": binding.skill_id,
                    "revision_id": binding.revision_id,
                    "enabled": binding.enabled,
                    "load_order": binding.load_order,
                    "purpose": binding.purpose,
                }
                for binding in bindings
            ],
            expected_parent_id=expected_parent_id,
            feedback_iteration_enabled=self.feedback_iteration_enabled(source_config_id),
        )

    def feedback_iteration_enabled(self, config_id: int | None = None) -> bool:
        if config_id is None:
            selected = self.get_pending_or_active_runtime_skill_config()
            if selected is None:
                return True
            config_id = selected.id
        with self._connect() as db:
            row = db.execute(
                f"select enabled from ({config_projection('runtime_feedback_iteration_capabilities')}) where config_id=?",
                (config_id,),
            ).fetchone()
        return True if row is None else bool(row["enabled"])

    def set_feedback_iteration_enabled(self, enabled: bool) -> RuntimeSkillConfig:
        """Create a next-start configuration with the requested system capability state."""
        if type(enabled) is not bool:
            raise ValueError("feedback iteration capability must be a boolean")
        selected = self.get_pending_or_active_runtime_skill_config()
        if selected is None:
            return self.create_runtime_skill_config(
                [], expected_parent_id=None, feedback_iteration_enabled=enabled
            )
        return self.create_runtime_skill_config(
            [
                {
                    "skill_id": binding.skill_id,
                    "revision_id": binding.revision_id,
                    "enabled": binding.enabled,
                    "load_order": binding.load_order,
                    "purpose": binding.purpose,
                }
                for binding in self.list_runtime_skill_bindings(selected.id)
            ],
            expected_parent_id=selected.id,
            feedback_iteration_enabled=enabled,
        )

    def get_active_runtime_skill_config(self) -> RuntimeSkillConfig | None:
        with self._connect() as db:
            row = db.execute(
                f"select * from ({config_projection('runtime_skill_configs')}) "
                "where status='active' order by id desc limit 1"
            ).fetchone()
        return self._runtime_skill_config_from_row(row) if row is not None else None

    def get_latest_runtime_skill_config(self) -> RuntimeSkillConfig | None:
        """Return the exact latest version for installation's existing-parent CAS."""
        with self._connect() as db:
            row = db.execute(f"select * from ({config_projection('runtime_skill_configs')}) order by id desc limit 1").fetchone()
        return self._runtime_skill_config_from_row(row) if row is not None else None

    def get_pending_or_active_runtime_skill_config(self) -> RuntimeSkillConfig | None:
        with self._connect() as db:
            row = db.execute(
                f"select * from ({config_projection('runtime_skill_configs')}) "
                "order by id desc limit 1"
            ).fetchone()
            if row is not None and str(row["status"]) == "load_failed":
                row = db.execute(
                    f"select * from ({config_projection('runtime_skill_configs')}) "
                    "where status='active' order by id desc limit 1"
                ).fetchone()
        return self._runtime_skill_config_from_row(row) if row is not None else None

    def list_runtime_skill_bindings(
        self, config_id: int
    ) -> tuple[RuntimeSkillBinding, ...]:
        with self._connect() as db:
            rows = db.execute(
                f"select * from ({config_projection('runtime_skill_bindings')}) "
                "where config_id=? order by load_order",
                (config_id,),
            ).fetchall()
        return tuple(self._runtime_skill_binding_from_row(row) for row in rows)

    def record_runtime_skill_load(
        self, config_id: int, *, pid: int, loaded: Mapping[object, object]
    ) -> RuntimeSkillLoadReceipt:
        if type(pid) is not int or pid <= 0:
            raise ValueError("runtime Skill load receipt pid must be positive")
        if not isinstance(loaded, Mapping):
            raise ValueError("runtime Skill load receipt must contain a map")
        normalized_loaded: dict[int, str] = {}
        for skill_id, digest in loaded.items():
            if type(skill_id) is not int or skill_id <= 0 or not isinstance(digest, str):
                raise ValueError("runtime Skill load receipt is malformed")
            normalized_loaded[skill_id] = digest
        with self._immediate_write_transaction() as db:
            config = db.execute(
                f"select status from ({config_projection('runtime_skill_configs')}) where id=?", (config_id,)
            ).fetchone()
            if config is None or str(config["status"]) not in {
                "pending_restart", "active"
            }:
                raise ValueError("runtime Skill configuration is not loadable")
            expected = {
                int(row["skill_id"]): str(row["sha256"])
                for row in db.execute(
                    f"select binding.skill_id, revision.sha256 "
                    f"from ({config_projection('runtime_skill_bindings')}) binding "
                    f"join ({config_projection('managed_skill_revisions')}) revision "
                    "on revision.id=binding.revision_id "
                    "where binding.config_id=? and binding.enabled=1", (config_id,)
                )
            }
            if normalized_loaded != expected:
                raise ValueError("runtime Skill load receipt does not match bindings")
            receipt_id = insert_skill_receipt(db, "runtime_skill_load_receipts", {
                "config_id": config_id, "pid": pid,
                "loaded_json": json.dumps(normalized_loaded, sort_keys=True),
                "error": "",
            })
            if str(config["status"]) == "pending_restart":
                update_config(db, "runtime_skill_configs", config_id, {"status": "active"})
            action_id = db.execute(
                "select id from actions where record_type='runtime_skill_load_receipts' and legacy_key=?",
                (str(receipt_id),),
            ).fetchone()[0]
            return RuntimeSkillLoadReceipt(**vars(load_receipt_projection(db, action_id)))

    def record_runtime_skill_load_failure(
        self, config_id: int, *, pid: int, error: str
    ) -> RuntimeSkillLoadReceipt:
        if type(pid) is not int or pid <= 0 or not isinstance(error, str) or not error:
            raise ValueError("runtime Skill load failure is malformed")
        with self._immediate_write_transaction() as db:
            config = db.execute(
                f"select status from ({config_projection('runtime_skill_configs')}) where id=?", (config_id,)
            ).fetchone()
            if config is None or str(config["status"]) != "pending_restart":
                raise ValueError("runtime Skill configuration is not pending restart")
            receipt_id = insert_skill_receipt(db, "runtime_skill_load_receipts", {
                "config_id": config_id, "pid": pid,
                "loaded_json": "{}", "error": error,
            })
            update_config(db, "runtime_skill_configs", config_id, {"status": "load_failed"})
            action_id = db.execute(
                "select id from actions where record_type='runtime_skill_load_receipts' and legacy_key=?",
                (str(receipt_id),),
            ).fetchone()[0]
            return RuntimeSkillLoadReceipt(**vars(load_receipt_projection(db, action_id)))

    def list_runtime_skill_load_receipts(
        self, config_id: int
    ) -> tuple[RuntimeSkillLoadReceipt, ...]:
        with self.read_snapshot():
            with self._connect() as db:
                receipts = list_skill_load_receipts(db, config_id)
        return tuple(RuntimeSkillLoadReceipt(**vars(receipt)) for receipt in receipts)

    def latest_runtime_skill_load_receipt_for_pid(
        self,
        pid: int,
    ) -> RuntimeSkillLoadReceipt | None:
        if type(pid) is not int or pid <= 0:
            raise ValueError("runtime Skill load receipt pid must be positive")
        with self.read_snapshot():
            with self._connect() as db:
                receipt = latest_skill_load_receipt_for_pid(db, pid)
        return (
            RuntimeSkillLoadReceipt(**vars(receipt))
            if receipt is not None
            else None
        )
