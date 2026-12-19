"""Persistence layer: live CloudRepository (Firestore Native + GCS) and InMemoryRepository for unit tests."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Protocol

import google.auth
from google.auth.transport.requests import AuthorizedSession
from google.cloud import storage

try:
    from google.cloud import firestore  # type: ignore
    from google.cloud.firestore_v1.base_query import FieldFilter  # type: ignore

    _HAS_FIRESTORE_GRPC = True
except ImportError:
    firestore = None  # type: ignore[assignment]
    FieldFilter = None  # type: ignore[assignment]
    _HAS_FIRESTORE_GRPC = False

from app.config import get_settings
from app.services.security import redact_pii, redact_structure

IST = timezone(timedelta(hours=5, minutes=30))


class _FirestoreRestAdapter:
    """Pure-Python Firestore v1 REST client used when gRPC native DLLs (cygrpc) are blocked locally."""

    def __init__(self, project_id: str, database: str) -> None:
        self.project_id = project_id
        self.database = database
        self.base_url = (
            f"https://firestore.googleapis.com/v1/projects/{project_id}"
            f"/databases/{database}/documents"
        )
        creds, _ = google.auth.default(
            scopes=[
                "https://www.googleapis.com/auth/datastore",
                "https://www.googleapis.com/auth/cloud-platform",
            ]
        )
        self.session = AuthorizedSession(creds)
        self.headers = {"x-goog-user-project": project_id}

    @staticmethod
    def _encode_value(val: Any) -> dict[str, Any]:
        if val is None:
            return {"nullValue": None}
        if isinstance(val, bool):
            return {"booleanValue": val}
        if isinstance(val, int):
            return {"integerValue": str(val)}
        if isinstance(val, float):
            return {"doubleValue": val}
        if isinstance(val, Decimal):
            return {"stringValue": str(val)}
        if isinstance(val, str):
            return {"stringValue": val}
        if isinstance(val, list):
            return {"arrayValue": {"values": [_FirestoreRestAdapter._encode_value(x) for x in val]}}
        if isinstance(val, dict):
            return {
                "mapValue": {
                    "fields": {
                        str(k): _FirestoreRestAdapter._encode_value(v) for k, v in val.items()
                    }
                }
            }
        return {"stringValue": str(val)}

    @staticmethod
    def _decode_value(fv: dict[str, Any]) -> Any:
        if "nullValue" in fv:
            return None
        if "booleanValue" in fv:
            return bool(fv["booleanValue"])
        if "integerValue" in fv:
            return int(fv["integerValue"])
        if "doubleValue" in fv:
            return float(fv["doubleValue"])
        if "stringValue" in fv:
            return str(fv["stringValue"])
        if "timestampValue" in fv:
            return str(fv["timestampValue"])
        if "arrayValue" in fv:
            vals = fv["arrayValue"].get("values") or []
            return [_FirestoreRestAdapter._decode_value(x) for x in vals]
        if "mapValue" in fv:
            fields = fv["mapValue"].get("fields") or {}
            return {k: _FirestoreRestAdapter._decode_value(v) for k, v in fields.items()}
        return None

    @classmethod
    def _encode_doc(cls, data: dict[str, Any]) -> dict[str, Any]:
        return {"fields": {str(k): cls._encode_value(v) for k, v in data.items()}}

    @classmethod
    def _decode_doc(cls, doc_json: dict[str, Any]) -> dict[str, Any]:
        fields = doc_json.get("fields") or {}
        return {k: cls._decode_value(v) for k, v in fields.items()}

    def get_doc(self, doc_path: str) -> dict[str, Any] | None:
        resp = self.session.get(f"{self.base_url}/{doc_path.lstrip('/')}", headers=self.headers, timeout=20)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return self._decode_doc(resp.json())

    def set_doc(self, doc_path: str, data: dict[str, Any], merge: bool = False) -> None:
        url = f"{self.base_url}/{doc_path.lstrip('/')}"
        params: list[tuple[str, str]] = []
        if merge and data:
            for k in data.keys():
                params.append(("updateMask.fieldPaths", str(k)))
        resp = self.session.patch(
            url,
            params=params or None,
            json=self._encode_doc(data),
            headers=self.headers,
            timeout=20,
        )
        resp.raise_for_status()

    def delete_doc(self, doc_path: str) -> None:
        resp = self.session.delete(f"{self.base_url}/{doc_path.lstrip('/')}", headers=self.headers, timeout=20)
        if resp.status_code != 404:
            resp.raise_for_status()

    def list_collection(self, collection_path: str, page_size: int = 300) -> list[tuple[str, dict[str, Any]]]:
        url = f"{self.base_url}/{collection_path.lstrip('/')}"
        results: list[tuple[str, dict[str, Any]]] = []
        page_token: str | None = None
        while True:
            params: dict[str, Any] = {"pageSize": page_size}
            if page_token:
                params["pageToken"] = page_token
            resp = self.session.get(url, params=params, headers=self.headers, timeout=20)
            if resp.status_code == 404:
                break
            resp.raise_for_status()
            body = resp.json()
            for doc in body.get("documents") or []:
                doc_id = doc["name"].split("/")[-1]
                results.append((doc_id, self._decode_doc(doc)))
            page_token = body.get("nextPageToken")
            if not page_token:
                break
        return results


class RepositoryProtocol(Protocol):
    def health_check(self) -> dict[str, str]: ...
    def list_claims(self) -> list[dict[str, Any]]: ...
    def get_claim(self, claim_id: str) -> dict[str, Any] | None: ...
    def save_claim(self, claim_id: str, data: dict[str, Any]) -> None: ...
    def list_documents(self, claim_id: str) -> list[dict[str, Any]]: ...
    def save_document(self, claim_id: str, doc_id: str, data: dict[str, Any]) -> None: ...
    def clear_claim_subcollections(self, claim_id: str) -> None: ...
    def list_audit_runs(self, claim_id: str) -> list[dict[str, Any]]: ...
    def get_audit_run(self, claim_id: str, run_id: str) -> dict[str, Any] | None: ...
    def save_audit_run(self, claim_id: str, run_id: str, data: dict[str, Any]) -> None: ...
    def list_addenda(self, claim_id: str) -> list[dict[str, Any]]: ...
    def save_addendum(self, claim_id: str, addendum_id: str, data: dict[str, Any]) -> None: ...
    def append_audit_log(
        self,
        claim_id: str,
        event_type: str,
        actor_role: str,
        actor_id: str,
        summary: str,
        doc_sha256: str = "",
        security_alert: str = "",
    ) -> dict[str, Any]: ...
    def list_audit_logs(self, limit: int = 50, claim_id: str | None = None) -> list[dict[str, Any]]: ...
    def seed_reference_data(self, rulebooks: list[dict[str, Any]], ref_codes: dict[str, Any]) -> None: ...
    def get_payer_rulebooks(self) -> list[dict[str, Any]]: ...
    def get_telemetry_summary(self) -> dict[str, Any]: ...
    def record_telemetry(
        self,
        input_tokens: int,
        output_tokens: int,
        thinking_tokens: int,
        estimated_usd: Decimal,
        cached_replay: bool,
    ) -> dict[str, Any]: ...
    def get_app_flag(self, key: str, default: Any = None) -> Any: ...
    def set_app_flag(self, key: str, value: Any) -> None: ...
    def upload_bytes(self, object_path: str, data: bytes, content_type: str) -> str: ...
    def download_bytes(self, gcs_uri_or_path: str) -> bytes: ...


class CloudRepository:
    """Firestore Native (default) + Cloud Storage repository using ADC."""

    def __init__(self) -> None:
        settings = get_settings()
        self.project_id = settings.google_cloud_project
        self.bucket_name = settings.gcs_bucket
        if _HAS_FIRESTORE_GRPC and firestore is not None:
            self.db: Any = firestore.Client(
                project=settings.google_cloud_project,
                database=settings.firestore_database,
            )
            self.rest: _FirestoreRestAdapter | None = None
        else:
            self.db = None
            self.rest = _FirestoreRestAdapter(
                project_id=settings.google_cloud_project,
                database=settings.firestore_database,
            )
        self.gcs = storage.Client(project=settings.google_cloud_project)
        self.bucket = self.gcs.bucket(self.bucket_name)

    def health_check(self) -> dict[str, str]:
        if self.db is not None:
            _ = list(self.db.collection("payer_rulebooks").limit(1).stream())
            fs_status = "ok (grpc)"
        else:
            assert self.rest is not None
            _ = self.rest.list_collection("payer_rulebooks", page_size=1)
            fs_status = "ok (rest-fallback)"
        exists = self.bucket.exists()
        return {
            "firestore": fs_status,
            "gcs": "ok" if exists else "missing_bucket",
        }

    def list_claims(self) -> list[dict[str, Any]]:
        if self.db is not None:
            docs = self.db.collection("claims").stream()
            items = [d.to_dict() for d in docs if d.exists]
        else:
            assert self.rest is not None
            items = [doc for _, doc in self.rest.list_collection("claims")]
        items.sort(key=lambda x: x.get("updated_at", ""), reverse=True)
        return items

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        if self.db is not None:
            snap = self.db.collection("claims").document(claim_id).get()
            return snap.to_dict() if snap.exists else None
        assert self.rest is not None
        return self.rest.get_doc(f"claims/{claim_id}")

    def save_claim(self, claim_id: str, data: dict[str, Any]) -> None:
        if self.db is not None:
            self.db.collection("claims").document(claim_id).set(data)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"claims/{claim_id}", data)

    def list_documents(self, claim_id: str) -> list[dict[str, Any]]:
        if self.db is not None:
            docs = self.db.collection("claims").document(claim_id).collection("documents").stream()
            items = [d.to_dict() for d in docs if d.exists]
        else:
            assert self.rest is not None
            items = [doc for _, doc in self.rest.list_collection(f"claims/{claim_id}/documents")]
        items.sort(key=lambda x: x.get("uploaded_at", ""))
        return items

    def save_document(self, claim_id: str, doc_id: str, data: dict[str, Any]) -> None:
        if self.db is not None:
            self.db.collection("claims").document(claim_id).collection("documents").document(doc_id).set(data)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"claims/{claim_id}/documents/{doc_id}", data)

    def clear_claim_subcollections(self, claim_id: str) -> None:
        if self.db is not None:
            claim_ref = self.db.collection("claims").document(claim_id)
            for sub in ("documents", "audit_runs", "addenda"):
                for doc in claim_ref.collection(sub).stream():
                    doc.reference.delete()
        else:
            assert self.rest is not None
            for sub in ("documents", "audit_runs", "addenda"):
                for doc_id, _ in self.rest.list_collection(f"claims/{claim_id}/{sub}"):
                    self.rest.delete_doc(f"claims/{claim_id}/{sub}/{doc_id}")

    def list_audit_runs(self, claim_id: str) -> list[dict[str, Any]]:
        if self.db is not None:
            docs = self.db.collection("claims").document(claim_id).collection("audit_runs").stream()
            items = [d.to_dict() for d in docs if d.exists]
        else:
            assert self.rest is not None
            items = [doc for _, doc in self.rest.list_collection(f"claims/{claim_id}/audit_runs")]
        items.sort(key=lambda x: int(x.get("run_number", 0)))
        return items

    def get_audit_run(self, claim_id: str, run_id: str) -> dict[str, Any] | None:
        if self.db is not None:
            snap = self.db.collection("claims").document(claim_id).collection("audit_runs").document(run_id).get()
            return snap.to_dict() if snap.exists else None
        assert self.rest is not None
        return self.rest.get_doc(f"claims/{claim_id}/audit_runs/{run_id}")

    def save_audit_run(self, claim_id: str, run_id: str, data: dict[str, Any]) -> None:
        clean = redact_structure(data)
        if self.db is not None:
            self.db.collection("claims").document(claim_id).collection("audit_runs").document(run_id).set(clean)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"claims/{claim_id}/audit_runs/{run_id}", clean)

    def list_addenda(self, claim_id: str) -> list[dict[str, Any]]:
        if self.db is not None:
            docs = self.db.collection("claims").document(claim_id).collection("addenda").stream()
            items = [d.to_dict() for d in docs if d.exists]
        else:
            assert self.rest is not None
            items = [doc for _, doc in self.rest.list_collection(f"claims/{claim_id}/addenda")]
        items.sort(key=lambda x: x.get("signed_at", ""))
        return items

    def save_addendum(self, claim_id: str, addendum_id: str, data: dict[str, Any]) -> None:
        if self.db is not None:
            self.db.collection("claims").document(claim_id).collection("addenda").document(addendum_id).set(data)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"claims/{claim_id}/addenda/{addendum_id}", data)

    def append_audit_log(
        self,
        claim_id: str,
        event_type: str,
        actor_role: str,
        actor_id: str,
        summary: str,
        doc_sha256: str = "",
        security_alert: str = "",
    ) -> dict[str, Any]:
        log_id = f"log-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"
        entry = {
            "log_id": log_id,
            "claim_id": claim_id,
            "event_type": event_type,
            "actor_role": actor_role,
            "actor_id": actor_id,
            "doc_sha256": doc_sha256,
            "redacted_summary": redact_pii(summary),
            "security_alert": redact_pii(security_alert),
            "timestamp_ist": datetime.now(IST).isoformat(timespec="seconds"),
        }
        if self.db is not None:
            self.db.collection("audit_logs").document(log_id).set(entry)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"audit_logs/{log_id}", entry)
        return entry

    def list_audit_logs(self, limit: int = 50, claim_id: str | None = None) -> list[dict[str, Any]]:
        if self.db is not None:
            col = self.db.collection("audit_logs")
            if claim_id:
                docs = col.where(filter=FieldFilter("claim_id", "==", claim_id)).stream()
            else:
                docs = col.order_by("timestamp_ist", direction=firestore.Query.DESCENDING).limit(limit).stream()
            items = [d.to_dict() for d in docs if d.exists]
        else:
            assert self.rest is not None
            items = [doc for _, doc in self.rest.list_collection("audit_logs")]
            if claim_id:
                items = [d for d in items if d.get("claim_id") == claim_id]
        items.sort(key=lambda x: x.get("timestamp_ist", ""), reverse=True)
        return items[:limit]

    def seed_reference_data(self, rulebooks: list[dict[str, Any]], ref_codes: dict[str, Any]) -> None:
        if self.db is not None:
            for rb in rulebooks:
                self.db.collection("payer_rulebooks").document(rb["payer_id"]).set(rb)
            self.db.collection("reference_codes").document("nhcx_tables_v1").set(ref_codes)
        else:
            assert self.rest is not None
            for rb in rulebooks:
                self.rest.set_doc(f"payer_rulebooks/{rb['payer_id']}", rb)
            self.rest.set_doc("reference_codes/nhcx_tables_v1", ref_codes)

    def get_payer_rulebooks(self) -> list[dict[str, Any]]:
        if self.db is not None:
            docs = list(self.db.collection("payer_rulebooks").stream())
            return [d.to_dict() for d in docs if d.exists]
        assert self.rest is not None
        return [doc for _, doc in self.rest.list_collection("payer_rulebooks")]

    def get_telemetry_summary(self) -> dict[str, Any]:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        month_prefix = datetime.now(IST).strftime("%Y-%m")
        if self.db is not None:
            today_doc = self.db.collection("telemetry_daily").document(today).get()
            today_data = today_doc.to_dict() if today_doc.exists else {}
            month_rows = [(d.id, d.to_dict() or {}) for d in self.db.collection("telemetry_daily").stream()]
        else:
            assert self.rest is not None
            today_data = self.rest.get_doc(f"telemetry_daily/{today}") or {}
            month_rows = self.rest.list_collection("telemetry_daily")

        month_usd = Decimal("0.000000")
        month_audits = 0
        month_replays = 0
        for doc_id, val in month_rows:
            if doc_id.startswith(month_prefix):
                month_usd += Decimal(str(val.get("estimated_usd_total", "0.000000")))
                month_audits += int(val.get("live_llm_calls", 0))
                month_replays += int(val.get("cached_replays", 0))

        return {
            "today_key": today,
            "today_audits": int(today_data.get("audit_count", 0)),
            "today_usd": str(today_data.get("estimated_usd_total", "0.000000")),
            "month_usd": f"{month_usd:.6f}",
            "month_live_audits": month_audits,
            "month_cached_replays": month_replays,
            "cap_usd": str(get_settings().monthly_budget_cap_usd),
        }

    def record_telemetry(
        self,
        input_tokens: int,
        output_tokens: int,
        thinking_tokens: int,
        estimated_usd: Decimal,
        cached_replay: bool,
    ) -> dict[str, Any]:
        today = datetime.now(IST).strftime("%Y-%m-%d")
        if self.db is not None:
            doc_ref = self.db.collection("telemetry_daily").document(today)
            snap = doc_ref.get()
            cur = snap.to_dict() if snap.exists else {}
        else:
            assert self.rest is not None
            cur = self.rest.get_doc(f"telemetry_daily/{today}") or {}

        prev_usd = Decimal(str(cur.get("estimated_usd_total", "0.000000")))
        new_usd = prev_usd + estimated_usd
        payload = {
            "date": today,
            "audit_count": int(cur.get("audit_count", 0)) + 1,
            "live_llm_calls": int(cur.get("live_llm_calls", 0)) + (0 if cached_replay else 1),
            "cached_replays": int(cur.get("cached_replays", 0)) + (1 if cached_replay else 0),
            "input_tokens": int(cur.get("input_tokens", 0)) + input_tokens,
            "output_tokens": int(cur.get("output_tokens", 0)) + output_tokens,
            "thinking_tokens": int(cur.get("thinking_tokens", 0)) + thinking_tokens,
            "estimated_usd_total": f"{new_usd:.6f}",
            "updated_at": datetime.now(IST).isoformat(timespec="seconds"),
        }
        if self.db is not None:
            self.db.collection("telemetry_daily").document(today).set(payload)
        else:
            assert self.rest is not None
            self.rest.set_doc(f"telemetry_daily/{today}", payload)
        return self.get_telemetry_summary()

    def get_app_flag(self, key: str, default: Any = None) -> Any:
        if self.db is not None:
            snap = self.db.collection("app_config").document("runtime_flags").get()
            if not snap.exists:
                return default
            return (snap.to_dict() or {}).get(key, default)
        assert self.rest is not None
        doc = self.rest.get_doc("app_config/runtime_flags")
        if not doc:
            return default
        return doc.get(key, default)

    def set_app_flag(self, key: str, value: Any) -> None:
        if self.db is not None:
            self.db.collection("app_config").document("runtime_flags").set({key: value}, merge=True)
        else:
            assert self.rest is not None
            self.rest.set_doc("app_config/runtime_flags", {key: value}, merge=True)

    def upload_bytes(self, object_path: str, data: bytes, content_type: str) -> str:
        clean_path = object_path.lstrip("/")
        blob = self.bucket.blob(clean_path)
        blob.upload_from_string(data, content_type=content_type)
        return f"gs://{self.bucket_name}/{clean_path}"

    def download_bytes(self, gcs_uri_or_path: str) -> bytes:
        prefix = f"gs://{self.bucket_name}/"
        obj_path = (
            gcs_uri_or_path[len(prefix) :]
            if gcs_uri_or_path.startswith(prefix)
            else gcs_uri_or_path.lstrip("/")
        )
        return self.bucket.blob(obj_path).download_as_bytes()


class InMemoryRepository:
    """In-memory repository used strictly for isolated pytest unit tests."""

    def __init__(self) -> None:
        self.claims: dict[str, dict[str, Any]] = {}
        self.documents: dict[str, dict[str, dict[str, Any]]] = {}
        self.audit_runs: dict[str, dict[str, dict[str, Any]]] = {}
        self.addenda: dict[str, dict[str, dict[str, Any]]] = {}
        self.audit_logs: list[dict[str, Any]] = []
        self.blobs: dict[str, bytes] = {}
        self.rulebooks: list[dict[str, Any]] = []
        self.ref_codes: dict[str, Any] = {}
        self.flags: dict[str, Any] = {}
        self.telemetry: dict[str, Any] = {
            "today_key": datetime.now(IST).strftime("%Y-%m-%d"),
            "today_audits": 0,
            "today_usd": "0.000000",
            "month_usd": "0.000000",
            "month_live_audits": 0,
            "month_cached_replays": 0,
            "cap_usd": "5.00",
        }

    def health_check(self) -> dict[str, str]:
        return {"firestore": "ok (inmemory)", "gcs": "ok (inmemory)"}

    def list_claims(self) -> list[dict[str, Any]]:
        return sorted(self.claims.values(), key=lambda x: x.get("updated_at", ""), reverse=True)

    def get_claim(self, claim_id: str) -> dict[str, Any] | None:
        return self.claims.get(claim_id)

    def save_claim(self, claim_id: str, data: dict[str, Any]) -> None:
        self.claims[claim_id] = json.loads(json.dumps(data))

    def list_documents(self, claim_id: str) -> list[dict[str, Any]]:
        return list(self.documents.get(claim_id, {}).values())

    def save_document(self, claim_id: str, doc_id: str, data: dict[str, Any]) -> None:
        self.documents.setdefault(claim_id, {})[doc_id] = json.loads(json.dumps(data))

    def clear_claim_subcollections(self, claim_id: str) -> None:
        self.documents.pop(claim_id, None)
        self.audit_runs.pop(claim_id, None)
        self.addenda.pop(claim_id, None)

    def list_audit_runs(self, claim_id: str) -> list[dict[str, Any]]:
        runs = list(self.audit_runs.get(claim_id, {}).values())
        runs.sort(key=lambda x: int(x.get("run_number", 0)))
        return runs

    def get_audit_run(self, claim_id: str, run_id: str) -> dict[str, Any] | None:
        return self.audit_runs.get(claim_id, {}).get(run_id)

    def save_audit_run(self, claim_id: str, run_id: str, data: dict[str, Any]) -> None:
        self.audit_runs.setdefault(claim_id, {})[run_id] = redact_structure(json.loads(json.dumps(data)))

    def list_addenda(self, claim_id: str) -> list[dict[str, Any]]:
        return list(self.addenda.get(claim_id, {}).values())

    def save_addendum(self, claim_id: str, addendum_id: str, data: dict[str, Any]) -> None:
        self.addenda.setdefault(claim_id, {})[addendum_id] = json.loads(json.dumps(data))

    def append_audit_log(
        self,
        claim_id: str,
        event_type: str,
        actor_role: str,
        actor_id: str,
        summary: str,
        doc_sha256: str = "",
        security_alert: str = "",
    ) -> dict[str, Any]:
        entry = {
            "log_id": f"log-{uuid.uuid4().hex[:8]}",
            "claim_id": claim_id,
            "event_type": event_type,
            "actor_role": actor_role,
            "actor_id": actor_id,
            "doc_sha256": doc_sha256,
            "redacted_summary": redact_pii(summary),
            "security_alert": redact_pii(security_alert),
            "timestamp_ist": datetime.now(IST).isoformat(timespec="seconds"),
        }
        self.audit_logs.insert(0, entry)
        return entry

    def list_audit_logs(self, limit: int = 50, claim_id: str | None = None) -> list[dict[str, Any]]:
        rows = [x for x in self.audit_logs if not claim_id or x["claim_id"] == claim_id]
        return rows[:limit]

    def seed_reference_data(self, rulebooks: list[dict[str, Any]], ref_codes: dict[str, Any]) -> None:
        self.rulebooks = rulebooks
        self.ref_codes = ref_codes

    def get_payer_rulebooks(self) -> list[dict[str, Any]]:
        return self.rulebooks

    def get_telemetry_summary(self) -> dict[str, Any]:
        return dict(self.telemetry)

    def record_telemetry(
        self,
        input_tokens: int,
        output_tokens: int,
        thinking_tokens: int,
        estimated_usd: Decimal,
        cached_replay: bool,
    ) -> dict[str, Any]:
        self.telemetry["today_audits"] += 1
        if cached_replay:
            self.telemetry["month_cached_replays"] += 1
        else:
            self.telemetry["month_live_audits"] += 1
        cur = Decimal(self.telemetry["month_usd"]) + estimated_usd
        self.telemetry["month_usd"] = f"{cur:.6f}"
        self.telemetry["today_usd"] = f"{cur:.6f}"
        return dict(self.telemetry)

    def get_app_flag(self, key: str, default: Any = None) -> Any:
        return self.flags.get(key, default)

    def set_app_flag(self, key: str, value: Any) -> None:
        self.flags[key] = value

    def upload_bytes(self, object_path: str, data: bytes, content_type: str) -> str:
        clean = object_path.lstrip("/")
        self.blobs[clean] = data
        return f"gs://{get_settings().gcs_bucket}/{clean}"

    def download_bytes(self, gcs_uri_or_path: str) -> bytes:
        bucket = get_settings().gcs_bucket
        prefix = f"gs://{bucket}/"
        clean = gcs_uri_or_path[len(prefix) :] if gcs_uri_or_path.startswith(prefix) else gcs_uri_or_path.lstrip("/")
        return self.blobs[clean]


_repo_singleton: RepositoryProtocol | None = None


def get_repository() -> RepositoryProtocol:
    global _repo_singleton
    if _repo_singleton is None:
        if get_settings().use_inmemory_store:
            _repo_singleton = InMemoryRepository()
        else:
            _repo_singleton = CloudRepository()
    return _repo_singleton
