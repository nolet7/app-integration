"""SQLite-backed record store and field validation for Forcefield CRM."""
from __future__ import annotations

import json
import re
import secrets
import sqlite3
import string
import threading
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .schema import DUPLICATE_RULES, OBJECTS, PREFIX_TO_OBJECT, STAGE_PROBABILITY, SYSTEM_FIELDS, VALIDATION_RULES

DEFAULT_USER_ID = "005000000000001AAA"  # the integration / admin user
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ID_ALPHABET = string.ascii_letters + string.digits


def sf_now(clock: Callable[[], datetime] | None = None) -> str:
    """Salesforce datetime format, second resolution: 2026-12-17T19:39:00.000+0000."""
    now = (clock or (lambda: datetime.now(timezone.utc)))()
    return now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000+0000")


def parse_sf_datetime(value: str) -> datetime:
    v = value.strip()
    if v.endswith("Z"):
        v = v[:-1] + "+00:00"
    v = re.sub(r"([+-]\d{2})(\d{2})$", r"\1:\2", v)
    if "T" not in v:
        v += "T00:00:00+00:00"
    dt = datetime.fromisoformat(v)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class ApiError(Exception):
    """An error rendered in the Salesforce REST error shape."""

    def __init__(self, status: int, error_code: str, message: str, fields: list[str] | None = None):
        super().__init__(message)
        self.status = status
        self.error_code = error_code
        self.message = message
        self.fields = fields or []

    extra: dict | None = None

    def body(self) -> list[dict]:
        item: dict[str, Any] = {"message": self.message, "errorCode": self.error_code}
        if self.fields:
            item["fields"] = self.fields
        if self.extra:
            item.update(self.extra)
        return [item]


def new_id(obj: str) -> str:
    prefix = OBJECTS[obj]["prefix"]
    return prefix + "".join(secrets.choice(ID_ALPHABET) for _ in range(12)) + "AAA"


def object_for_id(record_id: str) -> str | None:
    return PREFIX_TO_OBJECT.get(record_id[:3])


class Store:
    def __init__(self, path: str | Path, clock: Callable[[], datetime] | None = None, org_rules: bool = True):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self.clock = clock
        self.org_rules = org_rules  # validation and duplicate rules, as in a real org
        # In-memory cache and indexes, so the clone stays fast at load-test volumes. SQLite remains the
        # source of truth; every write goes to both.
        self._recs: dict[str, dict[str, tuple[dict, bool]]] = {}
        self._ext: dict[str, dict[str, str]] = {}         # obj -> External_Id__c -> Id (live records)
        self._email: dict[str, dict[str, set]] = {}       # obj -> lower(email) -> {Id} (live records)
        self._init()

    # ------------------------------------------------------------------ schema
    def _init(self) -> None:
        with self.lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS records (
                    id TEXT PRIMARY KEY,
                    object TEXT NOT NULL,
                    data TEXT NOT NULL,
                    modstamp TEXT NOT NULL,
                    is_deleted INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS ix_records_object ON records(object, modstamp);
                CREATE TABLE IF NOT EXISTS idempotency (
                    key TEXT PRIMARY KEY,
                    status INTEGER NOT NULL,
                    body TEXT NOT NULL,
                    created TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS api_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    status INTEGER NOT NULL,
                    correlation_id TEXT,
                    fault TEXT
                );
                """
            )
            self.conn.commit()

    def reset(self) -> None:
        with self.lock:
            self._recs.clear()
            self._ext.clear()
            self._email.clear()
            self.conn.executescript("DELETE FROM records; DELETE FROM idempotency; DELETE FROM api_log;")
            self.conn.commit()

    def now(self) -> str:
        return sf_now(self.clock)

    # ------------------------------------------------------------- validation
    def validate(self, obj: str, payload: dict, *, creating: bool, allow_readonly: bool = False) -> dict:
        meta = OBJECTS[obj]["fields"]
        clean: dict[str, Any] = {}
        for name, value in payload.items():
            if name == "attributes":
                continue
            if name in SYSTEM_FIELDS:
                raise ApiError(400, "INVALID_FIELD_FOR_INSERT_UPDATE",
                               f"Unable to create/update fields: {name}. Please check the security "
                               f"settings of this field and verify that it is read/write for your "
                               f"profile or permission set.", [name])
            f = meta.get(name)
            if f is None:
                raise ApiError(400, "INVALID_FIELD",
                               f"No such column '{name}' on sobject of type {obj}", [name])
            if f.get("readonly") and not allow_readonly:
                raise ApiError(400, "INVALID_FIELD_FOR_INSERT_UPDATE",
                               f"Unable to create/update fields: {name}.", [name])
            clean[name] = self._coerce(obj, name, f, value)

        if creating:
            for name, f in meta.items():
                if name not in clean and "default" in f:
                    clean[name] = f["default"]
            missing = [n for n, f in meta.items() if f.get("required") and clean.get(n) in (None, "")]
            if missing:
                raise ApiError(400, "REQUIRED_FIELD_MISSING",
                               f"Required fields are missing: [{', '.join(missing)}]", missing)
        else:
            blanked = [n for n in clean if meta[n].get("required") and clean[n] in (None, "")]
            if blanked:
                raise ApiError(400, "REQUIRED_FIELD_MISSING",
                               f"Required fields are missing: [{', '.join(blanked)}]", blanked)
        return clean

    def _coerce(self, obj: str, name: str, f: dict, value: Any) -> Any:
        if value is None or value == "":
            return None
        t = f["type"]
        try:
            if t in ("string", "textarea", "phone", "url", "email"):
                value = str(value).strip()
                if len(value) > f.get("length", 10**6):
                    raise ApiError(400, "STRING_TOO_LONG",
                                   f"{f.get('label', name)}: data value too large: {value[:40]}... "
                                   f"(max length={f['length']})", [name])
                if t == "email" and not EMAIL_RE.match(value):
                    raise ApiError(400, "INVALID_EMAIL_ADDRESS",
                                   f"{f.get('label', name)}: invalid email address: {value}", [name])
                return value
            if t == "picklist":
                value = str(value)
                if value not in f["values"]:
                    raise ApiError(400, "INVALID_OR_NULL_FOR_RESTRICTED_PICKLIST",
                                   f"{f.get('label', name)}: bad value for restricted picklist field: {value}",
                                   [name])
                return value
            if t in ("currency", "percent"):
                return float(value)
            if t == "int":
                return int(float(value))
            if t == "boolean":
                if isinstance(value, str):
                    return value.lower() in ("true", "1", "yes", "on")
                return bool(value)
            if t == "date":
                return date.fromisoformat(str(value)[:10]).isoformat()
            if t == "reference":
                value = str(value)
                target = f["reference_to"]
                if object_for_id(value) != target or self.get(target, value) is None:
                    raise ApiError(400, "INVALID_CROSS_REFERENCE_KEY",
                                   f"{f.get('label', name)}: id value of incorrect type: {value}", [name])
                return value
        except ApiError:
            raise
        except (TypeError, ValueError):
            raise ApiError(400, "JSON_PARSER_ERROR",
                           f"Cannot deserialize instance of {t} from value {value!r} for field {name}",
                           [name])
        return value

    # ------------------------------------------------------------------- CRUD
    def _row_to_record(self, row: sqlite3.Row) -> dict:
        return json.loads(row["data"])

    def _load(self, obj: str) -> dict[str, tuple[dict, bool]]:
        if obj not in self._recs:
            with self.lock:
                rows = self.conn.execute("SELECT * FROM records WHERE object = ?", (obj,)).fetchall()
            self._recs[obj], self._ext[obj], self._email[obj] = {}, {}, {}
            for r in rows:
                self._index(obj, self._row_to_record(r), bool(r["is_deleted"]))
        return self._recs[obj]

    def _index(self, obj: str, rec: dict, deleted: bool) -> None:
        recs = self._recs.setdefault(obj, {})
        old = recs.get(rec["Id"])
        if old:
            o = old[0]
            if o.get("External_Id__c") and self._ext[obj].get(o["External_Id__c"]) == rec["Id"]:
                del self._ext[obj][o["External_Id__c"]]
            if o.get("Email"):
                self._email[obj].get(o["Email"].lower(), set()).discard(rec["Id"])
        recs[rec["Id"]] = (dict(rec), deleted)
        if not deleted:
            if rec.get("External_Id__c"):
                self._ext.setdefault(obj, {})[rec["External_Id__c"]] = rec["Id"]
            if rec.get("Email"):
                self._email.setdefault(obj, {}).setdefault(rec["Email"].lower(), set()).add(rec["Id"])

    def get(self, obj: str, record_id: str, include_deleted: bool = False) -> dict | None:
        hit = self._load(obj).get(record_id)
        if hit is None or (hit[1] and not include_deleted):
            return None
        return dict(hit[0])

    def find_by(self, obj: str, field: str, value: Any) -> dict | None:
        self._load(obj)
        if field == "External_Id__c":
            rid = self._ext[obj].get(value)
            return self.get(obj, rid) if rid else None
        for rec in self.all(obj):
            if rec.get(field) == value:
                return rec
        return None

    def ids_with_email(self, obj: str, email: str) -> set[str]:
        self._load(obj)
        return set(self._email[obj].get(email.lower(), set()))

    def all(self, obj: str, include_deleted: bool = False) -> list[dict]:
        recs = [dict(r) for r, deleted in self._load(obj).values() if include_deleted or not deleted]
        recs.sort(key=lambda r: (r["SystemModstamp"], r["Id"]))
        return recs

    def _check_unique(self, obj: str, clean: dict, exclude_id: str | None = None) -> None:
        for name, f in OBJECTS[obj]["fields"].items():
            if f.get("unique") and clean.get(name):
                existing = self.find_by(obj, name, clean[name])
                if existing and existing["Id"] != exclude_id:
                    raise ApiError(400, "DUPLICATE_VALUE",
                                   f"duplicate value found: {name} duplicates value on record with id: "
                                   f"{existing['Id']}", [name])

    def _check_rules(self, obj: str, rec: dict, *, inserting: bool, allow_duplicates: bool,
                     exclude_id: str | None = None) -> None:
        if not self.org_rules:
            return
        for name, invalid, message, fields in VALIDATION_RULES.get(obj, []):
            if invalid(rec):
                raise ApiError(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", message, fields)
        field = DUPLICATE_RULES.get(obj)
        if inserting and field and rec.get(field) and not allow_duplicates:
            dupes = sorted(i for i in self.ids_with_email(obj, str(rec[field])) if i != exclude_id)
            if dupes:
                err = ApiError(400, "DUPLICATES_DETECTED", "Use one of these records?", [field])
                err.extra = {"duplicateResult": {"duplicateRule": f"Standard_{obj}_Duplicate_Rule",
                                                 "matchResults": [{"entityType": obj, "matchRecords": [
                                                     {"record": {"Id": i}} for i in dupes]}]}}
                raise err

    def _apply_derived(self, obj: str, rec: dict, changed: dict) -> None:
        if obj == "Opportunity" and "StageName" in changed and "Probability" not in changed:
            rec["Probability"] = float(STAGE_PROBABILITY.get(rec["StageName"], 0))

    def insert(self, obj: str, payload: dict, *, allow_readonly: bool = False,
               allow_duplicates: bool = False) -> dict:
        with self.lock:
            clean = self.validate(obj, payload, creating=True, allow_readonly=allow_readonly)
            self._check_unique(obj, clean)
            self._check_rules(obj, clean, inserting=True, allow_duplicates=allow_duplicates)
            now = self.now()
            rec: dict[str, Any] = {name: None for name in OBJECTS[obj]["fields"]}
            rec.update(clean)
            rec.update({
                "Id": new_id(obj), "IsDeleted": False, "OwnerId": DEFAULT_USER_ID,
                "CreatedDate": now, "CreatedById": DEFAULT_USER_ID,
                "LastModifiedDate": now, "LastModifiedById": DEFAULT_USER_ID,
                "SystemModstamp": now,
            })
            self._apply_derived(obj, rec, clean)
            self.conn.execute(
                "INSERT INTO records (id, object, data, modstamp, is_deleted) VALUES (?, ?, ?, ?, 0)",
                (rec["Id"], obj, json.dumps(rec), now),
            )
            self.conn.commit()
            self._load(obj)
            self._index(obj, rec, False)
            return rec

    def update(self, obj: str, record_id: str, payload: dict, *, allow_readonly: bool = False) -> dict:
        with self.lock:
            rec = self.get(obj, record_id)
            if rec is None:
                raise ApiError(404, "NOT_FOUND", "The requested resource does not exist")
            clean = self.validate(obj, payload, creating=False, allow_readonly=allow_readonly)
            self._check_unique(obj, clean, exclude_id=record_id)
            if all(rec.get(k) == v for k, v in clean.items()):
                return rec  # no-op update does not bump SystemModstamp
            self._check_rules(obj, {**rec, **clean}, inserting=False, allow_duplicates=True)
            rec.update(clean)
            self._apply_derived(obj, rec, clean)
            now = self.now()
            rec["LastModifiedDate"] = now
            rec["SystemModstamp"] = now
            self.conn.execute(
                "UPDATE records SET data = ?, modstamp = ? WHERE id = ?",
                (json.dumps(rec), now, record_id),
            )
            self.conn.commit()
            self._index(obj, rec, False)
            return rec

    def delete(self, obj: str, record_id: str) -> None:
        with self.lock:
            rec = self.get(obj, record_id)
            if rec is None:
                raise ApiError(404, "ENTITY_IS_DELETED", "entity is deleted")
            now = self.now()
            rec.update({"IsDeleted": True, "SystemModstamp": now, "LastModifiedDate": now})
            self.conn.execute(
                "UPDATE records SET data = ?, modstamp = ?, is_deleted = 1 WHERE id = ?",
                (json.dumps(rec), now, record_id),
            )
            self.conn.commit()
            self._index(obj, rec, True)

    def merge(self, obj: str, master_id: str, loser_id: str) -> dict:
        """Salesforce-style merge: the loser is deleted and points at the master via MasterRecordId."""
        with self.lock:
            master, loser = self.get(obj, master_id), self.get(obj, loser_id)
            if master is None or loser is None or master_id == loser_id:
                raise ApiError(400, "INVALID_ID_FIELD", "merge needs two different live records")
            fill = {k: v for k, v in loser.items() if k in OBJECTS[obj]["fields"] and not master.get(k) and v
                    and not OBJECTS[obj]["fields"][k].get("readonly") and not OBJECTS[obj]["fields"][k].get("unique")}
            if fill:
                self.update(obj, master_id, fill)
            now = self.now()
            loser.update({"IsDeleted": True, "MasterRecordId": master_id, "SystemModstamp": now,
                          "LastModifiedDate": now})
            self.conn.execute("UPDATE records SET data = ?, modstamp = ?, is_deleted = 1 WHERE id = ?",
                              (json.dumps(loser), now, loser_id))
            self.conn.commit()
            self._index(obj, loser, True)
            return self.get(obj, master_id)

    def counts(self) -> dict[str, int]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT object, COUNT(*) AS n FROM records WHERE is_deleted = 0 GROUP BY object"
            ).fetchall()
        return {r["object"]: r["n"] for r in rows}

    # ------------------------------------------------------------ idempotency
    def idem_get(self, key: str) -> tuple[int, Any] | None:
        with self.lock:
            row = self.conn.execute("SELECT status, body FROM idempotency WHERE key = ?", (key,)).fetchone()
        return (row["status"], json.loads(row["body"])) if row else None

    def idem_put(self, key: str, status: int, body: Any) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT OR REPLACE INTO idempotency (key, status, body, created) VALUES (?, ?, ?, ?)",
                (key, status, json.dumps(body), self.now()),
            )
            self.conn.commit()

    # ---------------------------------------------------------------- api log
    def log_request(self, method: str, path: str, status: int, correlation_id: str | None,
                    fault: str | None) -> None:
        with self.lock:
            self.conn.execute(
                "INSERT INTO api_log (ts, method, path, status, correlation_id, fault) VALUES (?, ?, ?, ?, ?, ?)",
                (self.now(), method, path, status, correlation_id, fault),
            )
            self.conn.execute("DELETE FROM api_log WHERE seq <= (SELECT MAX(seq) - 500 FROM api_log)")
            self.conn.commit()

    def recent_requests(self, limit: int = 50) -> list[dict]:
        with self.lock:
            rows = self.conn.execute(
                "SELECT * FROM api_log ORDER BY seq DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

    def api_usage(self) -> int:
        with self.lock:
            return self.conn.execute("SELECT COUNT(*) FROM api_log").fetchone()[0]
