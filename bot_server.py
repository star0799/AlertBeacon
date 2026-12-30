from flask import Flask, request, abort
from linebot import LineBotApi, WebhookHandler
from linebot.exceptions import InvalidSignatureError, LineBotApiError
from linebot.models import (
    BubbleContainer,
    FlexSendMessage,
    MessageEvent,
    PostbackEvent,
    TextMessage,
    TextSendMessage,
)
from flask import Flask, request, jsonify
import base64
import hashlib
import html
import re
import os
import sys
import json
import re
import time
import requests
import secrets
import threading
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from dotenv import load_dotenv
from filelock import FileLock
from urllib.parse import parse_qs, urlencode

load_dotenv()
PUBLIC_BASE_URL = (os.getenv("PUBLIC_BASE_URL") or "").strip()

app = Flask(__name__)
app.json.ensure_ascii = False

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SDC_TOKEN_SYNC_SCRIPT_FILE = os.path.join(BASE_DIR, "scripts", "sdc_token_sync.user.js")
SDC_TOKEN_SYNC_LOADER_FILE = os.path.join(BASE_DIR, "scripts", "sdc_token_sync_loader.user.js")

PAYMENT_FOR_PORT_CHARGE = "Port Charge"
PAYMENT_METHOD_RWCC = "RWCC Points"
PAYMENT_FOR_NON_MEMBER_SURCHARGE = "Non Member Surcharge"
PAYMENT_FOR_GRATUITY_CHARGE = "Gratuity Charge"
PAYMENT_FOR_AMENDMENT_CHARGE = "Amendment Charge"
PAYMENT_FOR_VALUES = {
    PAYMENT_FOR_PORT_CHARGE,
    PAYMENT_FOR_NON_MEMBER_SURCHARGE,
    PAYMENT_FOR_GRATUITY_CHARGE,
}
PAYMENT_FOR_BACKEND_VALUES = {
    PAYMENT_FOR_PORT_CHARGE,
    PAYMENT_FOR_NON_MEMBER_SURCHARGE,
    PAYMENT_FOR_AMENDMENT_CHARGE,
}
PAYMENT_FOR_ALIASES = {
    "port_charge": PAYMENT_FOR_PORT_CHARGE,
    "port": PAYMENT_FOR_PORT_CHARGE,
    "non_member_surcharge": PAYMENT_FOR_NON_MEMBER_SURCHARGE,
    "surcharge": PAYMENT_FOR_NON_MEMBER_SURCHARGE,
    "amendment_charge": PAYMENT_FOR_AMENDMENT_CHARGE,
    "amendment": PAYMENT_FOR_AMENDMENT_CHARGE,
    "gratuity_charge": PAYMENT_FOR_GRATUITY_CHARGE,
    "gratuity": PAYMENT_FOR_GRATUITY_CHARGE,
    "service_fee": PAYMENT_FOR_GRATUITY_CHARGE,
    "service_charge": PAYMENT_FOR_GRATUITY_CHARGE,
}


@app.get("/health")
def health():
    # Lightweight liveness probe for local watchdog.
    return jsonify({"ok": True, "service": "bot_server", "ts": time.time(), "pid": os.getpid()})


def _serve_local_userscript(path: str):
    if request.remote_addr not in {"127.0.0.1", "::1"}:
        abort(403)
    try:
        with open(path, "r", encoding="utf-8") as f:
            script = f.read()
    except OSError as exc:
        print(f"[{ts()}] [SDC] userscript read failed path={path!r} error={exc!r}", flush=True)
        abort(404)

    response = app.response_class(script, mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/cruise/sdc-token-sync.js")
def sdc_token_sync_script():
    return _serve_local_userscript(SDC_TOKEN_SYNC_SCRIPT_FILE)


@app.get("/cruise/sdc-token-sync-loader.user.js")
def sdc_token_sync_loader():
    return _serve_local_userscript(SDC_TOKEN_SYNC_LOADER_FILE)


@app.get("/_routes")
def list_routes():
    return jsonify(sorted([str(r) for r in app.url_map.iter_rules()]))

def ts() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")

print(f"[{ts()}] [BOOT] bot_server file={__file__}", flush=True)
COSTCO_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_COSTCO_CHANNEL_ACCESS_TOKEN")
COSTCO_CHANNEL_SECRET = os.getenv("LINE_COSTCO_CHANNEL_SECRET")
LINE_API_TIMEOUT_SECONDS = 10


def _bind_line_api_default_timeout(api: LineBotApi, timeout_sec: int = LINE_API_TIMEOUT_SECONDS) -> LineBotApi:
    push_method = api.push_message
    reply_method = api.reply_message

    def _push_with_timeout(*args, **kwargs):
        kwargs.setdefault("timeout", timeout_sec)
        return push_method(*args, **kwargs)

    def _reply_with_timeout(*args, **kwargs):
        kwargs.setdefault("timeout", timeout_sec)
        return reply_method(*args, **kwargs)

    api.push_message = _push_with_timeout
    api.reply_message = _reply_with_timeout
    return api


costco_line_bot_api = _bind_line_api_default_timeout(LineBotApi(COSTCO_CHANNEL_ACCESS_TOKEN))
costco_handler = WebhookHandler(COSTCO_CHANNEL_SECRET)

# Cruise
CRUISE_TOKEN = os.getenv("LINE_CRUISE_CHANNEL_ACCESS_TOKEN")
CRUISE_SECRET = os.getenv("LINE_CRUISE_CHANNEL_SECRET")
CRUISE_LOG_TOKEN = os.getenv("LINE_CRUISE_CHANNEL_LOG_ACCESS_TOKEN")
CRUISE_LOG_SECRET = os.getenv("LINE_CRUISE_CHANNEL_LOG_SECRET")
CRUISE_ADMIN_KEY = os.getenv("CRUISE_ADMIN_KEY")

cruise_line_bot_api = _bind_line_api_default_timeout(LineBotApi(CRUISE_TOKEN))
cruise_handler = WebhookHandler(CRUISE_SECRET)
cruise_log_line_bot_api = _bind_line_api_default_timeout(LineBotApi(CRUISE_LOG_TOKEN)) if CRUISE_LOG_TOKEN else None
cruise_log_handler = WebhookHandler(CRUISE_LOG_SECRET) if CRUISE_LOG_SECRET else None

USERS_FILE = "users.json"
USERS_CRUISE_FILE = "users_cruise.json"
USERS_CRUISE_LOG_FILE = "users_cruise_log.json"
MONITORS_FILE = "monitors.json"
TOKENS_CACHE_FILE = "latest_tokens.json"
FEATURES_FILE = "features.json"
CRUISE_MONITORS_FILE = "monitors_cruise.json"
STATE_DIR = "state"
os.makedirs(STATE_DIR, exist_ok=True)
TOKEN_EVENTS_FILE = os.path.join(STATE_DIR, "token_events.jsonl")
PAY_LINKS_FILE = os.path.join(STATE_DIR, "pay_links.json")
PAY_LINKS_LOCK = os.path.join(STATE_DIR, "pay_links.json.lock")
PENDING_RWCC_CONFIRM_FILE = os.path.join(STATE_DIR, "pending_rwcc_confirm.json")
PENDING_RWCC_CONFIRM_LOCK = os.path.join(STATE_DIR, "pending_rwcc_confirm.json.lock")
PENDING_RWCC_CONFIRM_TTL_SECONDS = 300
CRUISE_ADMINS_FILE = os.path.join(STATE_DIR, "cruise_admins.json")
PRIVATE_PEOPLE_FILE = os.path.join(STATE_DIR, "private_people.json")
CRUISE_BACKEND_BASE = "https://backend-prd.b2m.stardreamcruises.com"
ALL_CRUISE_SAILINGS_CACHE_TTL_SECONDS = 600

_latest_recaptcha = {"token": None, "at": None, "action": None}
_latest_tokens = {
    "accessToken": None,
    "refreshToken": None,
    "user": None,
    "customer_id": None,
    "user_mmid": None,
    "at": None,
}
CRUISE_RELOGIN_NEEDED = False
LAST_RELOGIN_ALERT_AT = 0.0
LAST_RECOVER_ALERT_AT = 0.0
_all_cruise_sailings_cache = {"at": 0.0, "items": []}
_all_cruise_sailings_cache_lock = threading.Lock()
CRUISE_AVAILABILITY_NOTIFY_TYPES = {
    "CRUISE_CABIN_AVAILABLE",
    "CRUISE_TIER_AVAILABLE",
    "CRUISE_STANDBY_AVAILABLE",
}


def _decode_jwt_claims(token: str | None) -> dict:
    if not isinstance(token, str) or token.count(".") != 2:
        return {}
    try:
        encoded = token.split(".")[1]
        encoded += "=" * ((4 - len(encoded) % 4) % 4)
        claims = json.loads(base64.urlsafe_b64decode(encoded.encode("ascii")))
        return claims if isinstance(claims, dict) else {}
    except Exception:
        return {}


def _token_metadata(token: str | None) -> dict:
    if not isinstance(token, str) or not token:
        return {"present": False}
    claims = _decode_jwt_claims(token)
    now = int(time.time())
    iat = claims.get("iat")
    exp = claims.get("exp")
    metadata = {
        "present": True,
        "fingerprint": hashlib.sha256(token.encode("utf-8")).hexdigest()[:12],
        "iat": iat if isinstance(iat, (int, float)) else None,
        "exp": exp if isinstance(exp, (int, float)) else None,
        "sub": str(claims.get("sub")) if claims.get("sub") is not None else None,
        "session": str(claims.get("session")) if claims.get("session") is not None else None,
        "dpiHiFai": str(claims.get("dpiHiFai")) if claims.get("dpiHiFai") is not None else None,
    }
    if isinstance(iat, (int, float)) and isinstance(exp, (int, float)):
        metadata["ttl_seconds"] = int(exp - iat)
    if isinstance(exp, (int, float)):
        metadata["expired"] = exp <= now
        metadata["seconds_until_expiry"] = int(exp - now)
    return metadata


def _token_transition_metadata(previous_access: dict, previous_refresh: dict, received_access: dict, received_refresh: dict) -> dict:
    previous_session = previous_access.get("session") or previous_refresh.get("session")
    received_session = received_access.get("session") or received_refresh.get("session")
    previous_sub = previous_access.get("sub") or previous_refresh.get("sub")
    received_sub = received_access.get("sub") or received_refresh.get("sub")
    return {
        "previous_sub": previous_sub,
        "received_sub": received_sub,
        "same_sub": previous_sub == received_sub if previous_sub and received_sub else None,
        "previous_session": previous_session,
        "received_session": received_session,
        "same_session": previous_session == received_session if previous_session and received_session else None,
        "access_fingerprint_changed": previous_access.get("fingerprint") != received_access.get("fingerprint")
        if previous_access.get("present") and received_access.get("present")
        else None,
        "refresh_fingerprint_changed": previous_refresh.get("fingerprint") != received_refresh.get("fingerprint")
        if previous_refresh.get("present") and received_refresh.get("present")
        else None,
    }


def _redact_token_event_value(value):
    if isinstance(value, str):
        return re.sub(
            r"eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+",
            "[REDACTED_JWT]",
            value,
        )
    if isinstance(value, dict):
        return {key: _redact_token_event_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_token_event_value(item) for item in value]
    return value


def _append_token_event(event: str, **fields) -> None:
    payload = {
        "ts": time.time(),
        "ts_str": ts(),
        "process": "bot_server",
        "event": event,
    }
    payload.update(fields)
    payload = _redact_token_event_value(payload)
    try:
        lock = FileLock(TOKEN_EVENTS_FILE + ".lock")
        with lock:
            with open(TOKEN_EVENTS_FILE, "a", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False) + "\n")
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] token event write failed: {type(ex).__name__}: {ex}", flush=True)


def _token_pair_rejection_reason(access_token: str, refresh_token: str) -> str | None:
    now = int(time.time())
    received_access = _token_metadata(access_token)
    received_refresh = _token_metadata(refresh_token)
    for label, metadata in (("access", received_access), ("refresh", received_refresh)):
        exp = metadata.get("exp")
        if isinstance(exp, (int, float)) and exp <= now:
            return f"received_{label}_token_expired"

    current_iats = [
        value
        for value in (
            _token_metadata(_latest_tokens.get("accessToken")).get("iat"),
            _token_metadata(_latest_tokens.get("refreshToken")).get("iat"),
        )
        if isinstance(value, (int, float))
    ]
    received_iats = [
        value
        for value in (received_access.get("iat"), received_refresh.get("iat"))
        if isinstance(value, (int, float))
    ]
    if current_iats and received_iats and max(received_iats) < max(current_iats):
        return "received_token_older_than_current"
    return None


def _resolve_cruise_notify_target(event_type: str) -> tuple[LineBotApi | None, str, str]:
    if event_type in CRUISE_AVAILABILITY_NOTIFY_TYPES:
        return cruise_line_bot_api, USERS_CRUISE_FILE, "cruise"
    if cruise_log_line_bot_api:
        return cruise_log_line_bot_api, USERS_CRUISE_LOG_FILE, "cruise_log"
    return None, USERS_CRUISE_LOG_FILE, "cruise_log_only"

@app.post("/cruise/tokens")
def cruise_tokens():
    data = request.get_json(force=True, silent=True) or {}
    access_token = data.get("accessToken")
    refresh_token = data.get("refreshToken")
    source = str(data.get("source") or "external_token_sync")[:80]
    source_detail = {
        "at": data.get("at"),
        "page_url": str(data.get("page_url") or "")[:200] or None,
        "visibility": str(data.get("visibility") or "")[:40] or None,
        "script_version": str(data.get("script_version") or "")[:40] or None,
        "remote_addr": request.remote_addr,
        "user_agent": str(request.headers.get("User-Agent") or "")[:200] or None,
    }
    if not access_token or not refresh_token:
        _append_token_event(
            "token_update_rejected",
            source=source,
            reason="missing_tokens",
            source_detail=source_detail,
        )
        return jsonify({"ok": False, "error": "missing tokens"}), 400

    received_access_meta = _token_metadata(access_token)
    received_refresh_meta = _token_metadata(refresh_token)
    current_access_meta = _token_metadata(_latest_tokens.get("accessToken"))
    current_refresh_meta = _token_metadata(_latest_tokens.get("refreshToken"))
    rejection_reason = _token_pair_rejection_reason(access_token, refresh_token)
    if rejection_reason:
        _append_token_event(
            "token_update_rejected",
            source=source,
            reason=rejection_reason,
            source_detail=source_detail,
            transition=_token_transition_metadata(
                current_access_meta,
                current_refresh_meta,
                received_access_meta,
                received_refresh_meta,
            ),
            received_access=received_access_meta,
            received_refresh=received_refresh_meta,
            current_access=current_access_meta,
            current_refresh=current_refresh_meta,
        )
        print(f"[{ts()}] [CRUISE] token update rejected source={source} reason={rejection_reason}", flush=True)
        return jsonify({"ok": False, "error": rejection_reason}), 409

    global CRUISE_RELOGIN_NEEDED, LAST_RECOVER_ALERT_AT
    was_missing = not (_latest_tokens.get("accessToken") and _latest_tokens.get("refreshToken"))
    prev_access = _latest_tokens.get("accessToken")
    previous_access_meta = current_access_meta
    previous_refresh_meta = current_refresh_meta
    user_val = data.get("user")
    customer_id = None
    if isinstance(user_val, dict):
        sub = user_val.get("sub")
        if isinstance(sub, (str, int)) and str(sub).strip().isdigit():
            customer_id = str(sub).strip()
    elif isinstance(user_val, str) and user_val.strip().isdigit():
        customer_id = user_val.strip()
    user_mmid = _latest_tokens.get("user_mmid")
    if prev_access != data.get("accessToken"):
        user_mmid = None
    _latest_tokens.update({
        "accessToken": access_token,
        "refreshToken": refresh_token,
        "user": user_val,
        "customer_id": customer_id,
        "user_mmid": user_mmid,
        "at": data.get("at"),
    })
    write_json_atomic(TOKENS_CACHE_FILE, _latest_tokens)
    _append_token_event(
        "token_update_accepted",
        source=source,
        source_detail=source_detail,
        transition=_token_transition_metadata(
            previous_access_meta,
            previous_refresh_meta,
            received_access_meta,
            received_refresh_meta,
        ),
        previous_access=previous_access_meta,
        previous_refresh=previous_refresh_meta,
        received_access=received_access_meta,
        received_refresh=received_refresh_meta,
    )
    print(f"[{ts()}] [CRUISE] tokens updated", _latest_tokens["at"])
    should_notify = CRUISE_RELOGIN_NEEDED or was_missing
    if should_notify:
        now = time.time()
        if now - LAST_RECOVER_ALERT_AT >= 60:
            line_api, users_file, channel_label = _resolve_cruise_notify_target("CRUISE_TOKEN_RECOVERED")
            users = read_json(users_file, [])
            if line_api and users:
                msg = TextSendMessage(text="✅ Cruise token 已更新，監控已恢復")
                for uid in users:
                    try:
                        line_api.push_message(uid, msg)
                    except Exception as e:
                        print(f"[{ts()}] [CRUISE] notify failed channel={channel_label}:", uid, repr(e), flush=True)
                LAST_RECOVER_ALERT_AT = now
            elif not line_api:
                print(f"[{ts()}] [CRUISE] notify skipped: no LINE api channel={channel_label}", flush=True)
        CRUISE_RELOGIN_NEEDED = False
    return jsonify({"ok": True})

@app.get("/cruise/tokens")
def cruise_tokens_get():
    return jsonify(_latest_tokens)


def _is_missing(v) -> bool:
    if v is None:
        return True
    if isinstance(v, str) and not v.strip():
        return True
    return False


def _get_nested_value(passenger: dict, aliases: list[str]):
    sources = [
        passenger,
        passenger.get("passport"),
        passenger.get("passportInfo"),
        passenger.get("passport_info"),
        passenger.get("personal_information"),
        passenger.get("personalInfo"),
        passenger.get("profile"),
        passenger.get("contact"),
        passenger.get("contactInfo"),
        passenger.get("details"),
    ]
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in aliases:
            if key in src:
                return src.get(key)
    return None


@app.get("/cruise/pay/<code>")
def cruise_pay(code: str):
    if not os.path.exists(PAY_LINKS_FILE):
        return jsonify({"ok": False, "error": f"pay_links not found: {PAY_LINKS_FILE}"}), 404

    now = int(time.time())
    lock = FileLock(PAY_LINKS_LOCK)
    with lock:
        links = read_json(PAY_LINKS_FILE, {})
        if not isinstance(links, dict) or code not in links:
            resp = jsonify({"ok": False, "error": "此付款連結不存在或已失效（可能已過期、已被清除或在不同環境產生），請重新下單"})
            resp.headers["Content-Type"] = "application/json; charset=utf-8"
            return resp, 410


        # Optional cleanup of stale entries
        cleaned = False
        for k in list(links.keys()):
            item = links.get(k)

            # 非 dict 的舊/壞資料：直接清掉（或 continue）
            if not isinstance(item, dict):
                del links[k]
                cleaned = True
                continue
            
            created_at = int(item.get("created_at") or 0)
            expires_at = int(item.get("expires_at") or 0)
            used_at = int(item.get("used_at") or 0)

            if (expires_at and expires_at < now - 3600) or (used_at and created_at and created_at < now - 3600):
                del links[k]
                cleaned = True

        if cleaned:
            write_json_atomic(PAY_LINKS_FILE, links)

        entry = links.get(code)
        if not isinstance(entry, dict):
            resp = jsonify({"ok": False, "error": "此付款連結不存在或已失效（可能已過期、已被清除或在不同環境產生），請重新下單"})
            resp.headers["Content-Type"] = "application/json; charset=utf-8"
            return resp, 410

        expires_at = int(entry.get("expires_at") or 0)
        if expires_at and now > expires_at:
            return jsonify({"ok": False, "error": "expired"}), 410

        booking_id = entry.get("booking_id")
        record_updated_time = entry.get("recordUpdatedTime")
        payment_method = entry.get("payment_method")
        if not booking_id or not payment_method:
            return jsonify({"ok": False, "error": "invalid pay_links entry"}), 400

        method_map = {
            "credit_card": "Credit Card",
            "rwcc_points": PAYMENT_METHOD_RWCC,
            "genting_points": "Genting Points",
        }
        allowed_methods = set(method_map.values())
        allowed_payment_for = set(PAYMENT_FOR_VALUES)

        def normalize_method(value):
            if value in method_map:
                return method_map[value]
            if value in allowed_methods:
                return value
            return None

        def normalize_payment_for(value):
            return _normalize_payment_for_label(value)

        raw_items = payment_method
        if isinstance(raw_items, str):
            raw_items = [{"payment_method": raw_items}]
        elif isinstance(raw_items, dict):
            raw_items = [raw_items]
        if not isinstance(raw_items, list) or not raw_items:
            return jsonify({"ok": False, "error": "invalid payment_method"}), 400

        normalized_items = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_for = item.get("payment_for") or PAYMENT_FOR_PORT_CHARGE
            raw_method = item.get("payment_method")
            mapped_method = normalize_method(raw_method)
            if isinstance(raw_for, list):
                for pf in raw_for:
                    mapped_for = normalize_payment_for(pf)
                    if not mapped_for or not mapped_method:
                        print(
                            f"[{ts()}] [CRUISE] invalid payment mapping: "
                            f"payment_for={raw_for} -> {mapped_for}, "
                            f"payment_method={raw_method} -> {mapped_method}",
                            flush=True,
                        )
                        return jsonify({
                            "ok": False,
                            "error": "invalid payment enum",
                            "allowed_payment_for": sorted(allowed_payment_for),
                            "allowed_payment_method": sorted(allowed_methods),
                        }), 400
                    normalized_items.append({
                        "payment_for": mapped_for,
                        "payment_method": mapped_method,
                    })
            else:
                mapped_for = normalize_payment_for(raw_for)
                if not mapped_for or not mapped_method:
                    print(
                        f"[{ts()}] [CRUISE] invalid payment mapping: "
                        f"payment_for={raw_for} -> {mapped_for}, "
                        f"payment_method={raw_method} -> {mapped_method}",
                        flush=True,
                    )
                    return jsonify({
                        "ok": False,
                        "error": "invalid payment enum",
                        "allowed_payment_for": sorted(allowed_payment_for),
                        "allowed_payment_method": sorted(allowed_methods),
                    }), 400
                normalized_items.append({
                    "payment_for": mapped_for,
                    "payment_method": mapped_method,
                })

        if not normalized_items:
            return jsonify({"ok": False, "error": "invalid payment_method"}), 400

        access_token = _latest_tokens.get("accessToken")
        if not access_token:
            return jsonify({"ok": False, "error": "missing access token"}), 401

        try:
            summary = fetch_booking_summary(access_token, booking_id)
        except Exception:
            summary = None

        latest_rut = None
        if isinstance(summary, dict):
            latest_rut = _extract_record_updated_time(summary, None)

        if latest_rut and isinstance(latest_rut, str) and latest_rut.strip():
            latest_rut = latest_rut.strip()
            if latest_rut != record_updated_time:
                record_updated_time = latest_rut
                entry["recordUpdatedTime"] = record_updated_time
                links[code] = entry
                write_json_atomic(PAY_LINKS_FILE, links)
        else:
            if not record_updated_time:
                return jsonify({"ok": False, "error": "missing recordUpdatedTime (cannot refresh)"}), 400

        unsupported_items = [
            item for item in normalized_items
            if item.get("payment_for") not in PAYMENT_FOR_BACKEND_VALUES
        ]
        if unsupported_items:
            print(
                f"[{ts()}] [CRUISE] pay link dropping unsupported payment items: "
                f"{unsupported_items} booking_id={booking_id}",
                flush=True,
            )
            normalized_items = [
                item for item in normalized_items
                if item.get("payment_for") in PAYMENT_FOR_BACKEND_VALUES
            ]

        # ----- pay precheck for surcharge (before payment) -----
        has_surcharge = any(item.get("payment_for") == PAYMENT_FOR_NON_MEMBER_SURCHARGE for item in normalized_items)
        if has_surcharge:
            passenger_list = []
            if isinstance(summary, dict):
                if isinstance(summary.get("passenger_list"), list):
                    passenger_list = summary.get("passenger_list")
                else:
                    cb = summary.get("current_booking") or {}
                    if isinstance(cb, dict) and isinstance(cb.get("passenger_list"), list):
                        passenger_list = cb.get("passenger_list")

            missing_all = []
            passport_aliases = [
                "passport_issuance_country",
                "passportIssuanceCountry",
                "issuing_country",
                "issuingCountry",
            ]
            for idx, p in enumerate(passenger_list, 1):
                if not isinstance(p, dict):
                    continue
                missing_keys = []
                if _is_missing(_get_nested_value(p, passport_aliases)):
                    missing_keys.append("passport_issuance_country")
                if missing_keys:
                    name = (
                        p.get("chinese_name")
                        or p.get("full_name")
                        or p.get("first_name")
                        or p.get("given_name")
                        or f"同行{idx}"
                    )
                    p_type = p.get("type") or ""
                    missing_all.append({
                        "passenger": name,
                        "type": p_type,
                        "missing": missing_keys,
                    })

            if missing_all:
                print(
                    f"[{ts()}] [CRUISE] pay precheck note: passport_issuance_country missing in passenger_list={missing_all} booking_id={booking_id}",
                    flush=True,
                )

            main_passenger = None
            if isinstance(summary, dict):
                if isinstance(summary.get("main_passenger"), dict):
                    main_passenger = summary.get("main_passenger")
                else:
                    cb = summary.get("current_booking") or {}
                    if isinstance(cb, dict) and isinstance(cb.get("main_passenger"), dict):
                        main_passenger = cb.get("main_passenger")

            # phone_number check removed per request
        # ----- end check -----

        # used_at removed: allow unlimited access within TTL

    def _norm_payment_for(s: str) -> str:
        return (s or "").strip().lower().replace("_", " ")

    items_to_payment = []
    has_port_charge = False
    seen_payment_items = set()
    for item in normalized_items:
        if _norm_payment_for(item.get("payment_for")) == "port charge":
            has_port_charge = True
        key = (item.get("payment_for"), item.get("payment_method"))
        if key in seen_payment_items:
            continue
        seen_payment_items.add(key)
        items_to_payment.append(item)
    if not has_port_charge:
        return jsonify({"ok": False, "error": "missing Port Charge payment item"}), 400

    print(
        f"[{ts()}] [CRUISE] payment prep: has_surcharge={has_surcharge} "
        f"items_sent_display={normalized_items} items_to_payment={items_to_payment} "
        f"rut_final={record_updated_time} booking_id={booking_id}",
        flush=True,
    )

    body = {
        "booking_id": booking_id,
        "payment_method": items_to_payment,
        "recordUpdatedTime": record_updated_time,
    }

    url = f"{CRUISE_BACKEND_BASE}/customers/v2/booking/payment/{booking_id}"

    last_status = None
    last_detail = None
    last_detail_text = ""
    last_error = None

    for attempt in (1, 2):
        access_token = _latest_tokens.get("accessToken")
        if not access_token:
            return jsonify({"ok": False, "error": "missing access token"}), 401
        try:
            r = request_cruise("POST", url, access_token=access_token, headers_type="payment", json=body)
            status = r.status_code
            print(
                f"[{ts()}] [CRUISE] payment attempt={attempt} status={status}",
                flush=True,
            )
            r.raise_for_status()
            data = r.json() or {}
            cs = (data.get("cybersource_response") or {})
            endpoint = cs.get("endPoint")
            config = cs.get("config") or {}
            if not endpoint or not isinstance(config, dict) or not config:
                raise ValueError("missing cybersource response")

            # keep entry until expiry for repeated access
            html_page = _build_auto_post_form(endpoint, config)
            return html_page, 200, {"Content-Type": "text/html; charset=utf-8"}
        except requests.HTTPError as ex:
            resp = ex.response
            status = resp.status_code if resp is not None else None
            body_head = ""
            detail = None
            last_error = ex
            if resp is not None:
                try:
                    detail = resp.json()
                    body_head = json.dumps(detail, ensure_ascii=False)[:1200]
                except Exception:
                    body_head = (resp.text or "")[:1200]
                    detail = body_head
            last_status = status
            last_detail = detail
            if _is_unauthorized_status(status):
                last_detail_text = f"status={status}"
                if body_head:
                    last_detail_text = f"{last_detail_text} body={body_head[:200]}"
                break
            print(
                f"[{ts()}] [CRUISE] payment failed: attempt={attempt} status={status} body_head={body_head}",
                flush=True,
            )
            break
        except Exception as ex:
            # timeout / json decode / ValueError
            last_error = ex
            break

    _handle_unauthorized(last_status, "payment", last_detail_text or f"status={last_status}", notify_mode="action_fail")
    if last_status is not None:
        return jsonify({"ok": False, "error": f"payment api failed ({last_status})", "detail": last_detail}), 502
    return jsonify({"ok": False, "error": f"payment api failed", "detail": str(last_error)}), 502


@app.post("/cruise/paylink/create")
def cruise_paylink_create():
    data = request.get_json(force=True, silent=True) or {}
    try:
        booking_id = int(data.get("booking_id"))
    except Exception:
        booking_id = 0
    if booking_id <= 0:
        return jsonify({"ok": False, "error": "invalid booking_id"}), 400

    record_updated_time = data.get("recordUpdatedTime")
    if not isinstance(record_updated_time, str) or not record_updated_time.strip():
        return jsonify({"ok": False, "error": "invalid recordUpdatedTime"}), 400

    payment_method = data.get("payment_method")
    if not isinstance(payment_method, list) or not payment_method:
        return jsonify({"ok": False, "error": "invalid payment_method"}), 400
    for item in payment_method:
        if not isinstance(item, dict):
            return jsonify({"ok": False, "error": "invalid payment_method item"}), 400
        if not item.get("payment_for") or not item.get("payment_method"):
            return jsonify({"ok": False, "error": "missing payment_for/payment_method"}), 400

    ttl_seconds = _normalize_ttl_seconds(data.get("ttl_seconds", 300))
    result = create_paylink_entry(booking_id, record_updated_time, payment_method, ttl_seconds)
    if not result:
        return jsonify({"ok": False, "error": "failed to generate code"}), 500

    code = result["code"]
    expires_at = result["expires_at"]
    resolved_base = get_public_base_url(request)
    pay_url = f"{resolved_base}/cruise/pay/{code}"
    _update_paylink_url(code, pay_url)
    print(
        f"[{ts()}] [CRUISE] paylink base_url PUBLIC_BASE_URL raw='{PUBLIC_BASE_URL}' "
        f"resolved_base='{resolved_base}' pay_url='{pay_url}'",
        flush=True,
    )

    access_token = get_latest_access_token()
    booking_summary = fetch_booking_summary(access_token, booking_id) if access_token else None
    summary_text = build_paylink_summary_text(
        booking_id=booking_id,
        pay_url=pay_url,
        ttl_seconds=ttl_seconds,
        booking_summary=booking_summary,
    )

    resp = jsonify({
        "ok": True,
        "code": code,
        "pay_url": pay_url,
        "expires_at": expires_at,
        "summary_text": summary_text,
    })
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    return resp, 200


@app.post("/cruise/book-and-paylink")
def cruise_book_and_paylink():
    admin_key = CRUISE_ADMIN_KEY or ""
    if not admin_key:
        print(f"[{ts()}] [CRUISE][ADMINKEY] rejected reason=disabled", flush=True)
        resp = jsonify({"ok": False, "error": "API_DISABLED", "message": "book-and-paylink API disabled"})
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp, 503
    provided_key = request.headers.get("X-CRUISE-ADMIN-KEY")
    if not provided_key or provided_key != admin_key:
        print(f"[{ts()}] [CRUISE][ADMINKEY] rejected reason=invalid", flush=True)
        resp = jsonify({"ok": False, "error": "UNAUTHORIZED", "message": "invalid admin key"})
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp, 401

    data = request.get_json(force=True, silent=True) or {}
    line_user_id = request.headers.get("X-Line-User-Id") or data.get("line_user_id")
    if not line_user_id:
        resp = jsonify({"ok": False, "error": "BAD_REQUEST", "message": "missing line_user_id"})
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp, 400
    if not is_cruise_daemon_enabled():
        resp = jsonify({"ok": False, "error": "FEATURE_DISABLED", "message": "訂房功能目前未啟用"})
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp, 503
    if not is_cruise_admin(line_user_id):
        resp = jsonify({"ok": False, "error": "FORBIDDEN", "message": "你沒有訂房權限（僅限管理者）"})
        resp.headers["Content-Type"] = "application/json; charset=utf-8"
        return resp, 403

    resolved_base = get_public_base_url(request)
    print(
        f"[{ts()}] [CRUISE] command base_url PUBLIC_BASE_URL raw='{PUBLIC_BASE_URL}' "
        f"resolved_base='{resolved_base}'",
        flush=True,
    )
    trace_id = _make_trace_id()
    payload, status = _book_and_paylink_flow(data, resolved_base, trace_id)
    resp = jsonify(payload)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    return resp, status


@app.post("/cruise/command")
def cruise_command():
    admin_key = CRUISE_ADMIN_KEY or ""
    if not admin_key:
        return jsonify({"ok": False, "error": "API_DISABLED", "message": "cruise command disabled"}), 503
    provided_key = request.headers.get("X-CRUISE-ADMIN-KEY")
    if not provided_key or provided_key != admin_key:
        return jsonify({"ok": False, "error": "UNAUTHORIZED", "message": "invalid admin key"}), 401

    data = request.get_json(force=True, silent=True) or {}
    text = data.get("text")
    line_user_id = data.get("line_user_id")
    reply = bool(data.get("reply", False))
    dry_run = bool(data.get("dry_run", False))
    if not text or not line_user_id:
        return jsonify({"ok": False, "error": "BAD_REQUEST", "message": "missing text/line_user_id"}), 400
    if not is_cruise_daemon_enabled():
        return jsonify({"ok": False, "error": "FEATURE_DISABLED", "message": "cruise disabled"}), 503
    if not is_cruise_admin(line_user_id):
        return jsonify({"ok": False, "error": "FORBIDDEN", "message": "not admin"}), 403

    result = process_cruise_text_command(
        text=text,
        line_user_id=line_user_id,
        reply=reply,
        dry_run=dry_run,
        source_type="test",
    )
    if result.get("ok"):
        return jsonify(result), 200
    error_type = result.get("error_type")
    if error_type == "relogin_required":
        return jsonify(result), 409
    if error_type in ("parse_error", "auth_mismatch"):
        return jsonify(result), 400
    if error_type == "upstream_error":
        return jsonify(result), 502
    return jsonify(result), 500


@app.get("/cruise/debug/profile/<user_id>")
def cruise_debug_profile(user_id: str):
    """Debug helper: verify current Cruise channel token can access this user profile."""
    admin_key = CRUISE_ADMIN_KEY or ""
    if not admin_key:
        return jsonify({"ok": False, "error": "API_DISABLED", "message": "debug API disabled"}), 503
    provided_key = request.headers.get("X-CRUISE-ADMIN-KEY")
    if not provided_key or provided_key != admin_key:
        return jsonify({"ok": False, "error": "UNAUTHORIZED", "message": "invalid admin key"}), 401

    user_id = (user_id or "").strip()
    if not user_id:
        return jsonify({"ok": False, "error": "BAD_REQUEST", "message": "missing user_id"}), 400

    try:
        bot = cruise_line_bot_api.get_bot_info(timeout=10)
        bot_info = bot.as_json_dict() if hasattr(bot, "as_json_dict") else {}
    except LineBotApiError as e:
        payload = {
            "ok": False,
            "stage": "get_bot_info",
            "line_status": getattr(e, "status_code", None),
            "request_id": getattr(e, "request_id", None),
            "accepted_request_id": getattr(e, "accepted_request_id", None),
            "error_response": getattr(getattr(e, "error", None), "as_json_dict", lambda: None)(),
        }
        return jsonify(payload), 502
    except Exception as e:
        return jsonify({"ok": False, "stage": "get_bot_info", "error": f"{type(e).__name__}: {e}"}), 502

    try:
        profile = cruise_line_bot_api.get_profile(user_id, timeout=10)
        profile_dict = profile.as_json_dict() if hasattr(profile, "as_json_dict") else {}
        return jsonify({"ok": True, "bot": bot_info, "profile": profile_dict}), 200
    except LineBotApiError as e:
        hint = (
            "常見原因：此 userId 不屬於此頻道、使用者未加此測試 Bot 為好友/已封鎖、"
            "或你拿到的是群組/房間情境下不支援查詢的 userId。"
        )
        payload = {
            "ok": False,
            "stage": "get_profile",
            "user_id": user_id,
            "bot": bot_info,
            "line_status": getattr(e, "status_code", None),
            "request_id": getattr(e, "request_id", None),
            "accepted_request_id": getattr(e, "accepted_request_id", None),
            "error_response": getattr(getattr(e, "error", None), "as_json_dict", lambda: None)(),
            "hint": hint,
        }
        return jsonify(payload), 502
    except Exception as e:
        return jsonify({
            "ok": False,
            "stage": "get_profile",
            "user_id": user_id,
            "bot": bot_info,
            "error": f"{type(e).__name__}: {e}",
        }), 502


@app.post("/cruise/paylink/notify")
def cruise_paylink_notify():
    if not feature_enabled("cruise_daemon"):
        return jsonify({"ok": False, "error": "cruise disabled"}), 503
    data = request.get_json(force=True, silent=True) or {}
    target = data.get("to")
    message = data.get("message")
    if not target or not message:
        return jsonify({"ok": False, "error": "missing to/message"}), 400
    try:
        cruise_line_bot_api.push_message(target, TextSendMessage(text=message))
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500
    return jsonify({"ok": True})

@app.post("/cruise/notify")
def cruise_notify():
    data = request.get_json(force=True, silent=True) or {}
    print(f"[{ts()}] [CRUISE NOTIFY]", json.dumps(data, ensure_ascii=False))

    if not feature_enabled("cruise_daemon"):
        print(f"[{ts()}] [CRUISE] cruise disabled", flush=True)
        return jsonify({"ok": False, "error": "cruise disabled"}), 503

    t = data.get("type", "CRUISE")
    line_api, users_file, channel_label = _resolve_cruise_notify_target(t)
    if not line_api:
        return jsonify({"ok": False, "error": f"LINE API not configured for channel={channel_label}"}), 503
    users = read_json(users_file, [])
    if not users:
        return jsonify({"ok": False, "error": f"no users yet for channel={channel_label}"}), 400

    if t == "CRUISE_CABIN_AVAILABLE":
        total = data.get("totalItems")
        cabins = data.get("cabins") or []
        text = f"🚢 有房通知！totalItems={total}\n" + "\n".join(cabins[:10])


    elif t == "CRUISE_TIER_AVAILABLE":
        tier = data.get("tier")
        tier_short = data.get("tier_short") or (str(tier) if tier is not None else "房型")
        tier_full = data.get("tier_full") or (f"{tier}客房" if tier is not None else "房型")
        date = data.get("date") or ""
        port_name = data.get("port_name") or ""
        itinerary_name = data.get("itinerary_name") or ""
        max_pax = data.get("max_pax")
        max_pax_text = f"（{max_pax}人）" if isinstance(max_pax, int) and max_pax > 0 else ""

        text = (
            f"郵輪【查到可訂房】{tier_short}{max_pax_text}\n"
            f"日期：{date}\n"
            f"出發：{port_name}\n"
            f"航程：{itinerary_name}\n"
            f"房型：{tier_full}"
        )

    elif t == "CRUISE_STANDBY_AVAILABLE":
        date = data.get("date") or ""
        port_name = data.get("port_name") or ""
        itinerary_name = data.get("itinerary_name") or ""
        max_pax = data.get("max_pax")
        max_pax_text = f"（{max_pax}人）" if isinstance(max_pax, int) and max_pax > 0 else ""

        text = (
            f"郵輪【查到可訂房】候補客房{max_pax_text}\n"
            f"日期：{date}\n"
            f"出發：{port_name}\n"
            f"航程：{itinerary_name}\n"
            "房型：候補客房"
        )

    elif t == "CRUISE_NEED_RELOGIN":
        # daemon 偵測到 refresh / cabin 401/403 時會送這個
        err = data.get("error") or ""
        text = (
            "⚠️ Cruise 需要重新登入一次（token 失效/未授權）\n"
            "請開啟 SDC 登入頁手動登入，Token Sync 會自動回灌 tokens。\n"
            f"{err}"
        )

    elif t == "CRUISE_REFRESH_TEMP_FAILED":
        err = data.get("error") or ""
        text = "⚠️ 刷新 Token 暫時失敗，將持續重試"
        if err:
            text += f"\n{err}"

    elif t == "CRUISE_TOKEN_RECOVERED":
        text = "✅ Cruise Token 已恢復，監控已恢復"

    else:
        # 其他事件先直接丟 type + error/message
        msg = data.get("message") or data.get("error") or ""
        text = f"⚠️ Cruise {t}\n{msg}"
    msg_obj = TextSendMessage(text=text)

    ok_count = 0
    errors = []
    for uid in users:
        try:
            line_api.push_message(uid, msg_obj)
            ok_count += 1
        except Exception as e:
            errors.append({"user": uid, "error": str(e)})

    result = {"ok": ok_count > 0, "sent": ok_count, "errors": errors, "channel": channel_label}
    if ok_count <= 0:
        return jsonify(result), 503
    return jsonify(result)

@app.post("/cruise/test_push")
def cruise_test_push():
    users = read_json(USERS_CRUISE_FILE, [])
    if not users:
        return jsonify({"ok": False, "error": "no cruise users yet. Please message cruise bot once."}), 400

    text = (request.get_json(silent=True) or {}).get("text") or "✅ Cruise 測試推播成功"
    msg = TextSendMessage(text=text)

    ok_count = 0
    errors = []

    for uid in users:
        try:
            cruise_line_bot_api.push_message(uid, msg)
            ok_count += 1
        except Exception as e:
            errors.append({"user": uid, "error": str(e)})

    return jsonify({"ok": True, "sent": ok_count, "errors": errors})


@app.post("/cruise/recaptcha")
def cruise_recaptcha():
    data = request.get_json(force=True, silent=True) or {}
    token = data.get("recaptcha_token")
    if not token:
        return jsonify({"ok": False, "error": "missing recaptcha_token"}), 400

    _latest_recaptcha["token"] = token
    _latest_recaptcha["at"] = time.time()
    _latest_recaptcha["action"] = data.get("action")

    print(f"[{ts()}] [CRUISE] recaptcha updated", _latest_recaptcha["action"])
    return jsonify({"ok": True})

@app.get("/cruise/recaptcha")
def cruise_recaptcha_get():
    return jsonify(_latest_recaptcha)

@app.post("/cruise/tokens/clear")
def cruise_tokens_clear():
    data = request.get_json(force=True, silent=True) or {}
    previous_access_meta = _token_metadata(_latest_tokens.get("accessToken"))
    previous_refresh_meta = _token_metadata(_latest_tokens.get("refreshToken"))
    _append_token_event(
        "tokens_cleared",
        source=str(data.get("source") or "api")[:80],
        reason=str(data.get("reason") or "requested")[:200],
        detail=str(data.get("detail") or "")[:500],
        previous_session=previous_access_meta.get("session") or previous_refresh_meta.get("session"),
        previous_sub=previous_access_meta.get("sub") or previous_refresh_meta.get("sub"),
        previous_access=previous_access_meta,
        previous_refresh=previous_refresh_meta,
    )
    _latest_tokens.update({
        "accessToken": None,
        "refreshToken": None,
        "user": None,
        "customer_id": None,
        "user_mmid": None,
        "at": None,
    })
    write_json_atomic(TOKENS_CACHE_FILE, _latest_tokens)  # 若你做了持久化
    return jsonify({"ok": True})
# ------------------------------------------------------
# 基本 JSON 工具（不加鎖的版本）
# ------------------------------------------------------
def read_json(path: str, default):
    try:
        if not os.path.exists(path):
            return default
        with open(path, "r", encoding="utf-8-sig") as f:
            content = f.read().strip()
        if not content:
            return default
        return json.loads(content)
    except Exception as e:
        print(f"[{ts()}] ⚠️ 讀取 {path} 失敗：{e}")
        return default


def write_json(path: str, data):
    try:
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"[{ts()}] ⚠️ 寫入 {path} 失敗：{e}")


def write_json_atomic(path: str, data):
    try:
        tmp_path = path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, path)
    except Exception as e:
        print(f"[{ts()}] ⚠️ 寫入 {path} 失敗:{type(e).__name__}: {e}")


def _save_latest_tokens() -> None:
    write_json_atomic(TOKENS_CACHE_FILE, _latest_tokens)


def load_features() -> dict:
    defaults = {
        "bot_server": True,
        "costco": True,
        "cruise_daemon": True,
        "ngrok": True,
    }
    try:
        if not os.path.exists(FEATURES_FILE):
            return defaults
        lock = FileLock(FEATURES_FILE + ".lock")
        with lock:
            data = read_json(FEATURES_FILE, defaults)
    except Exception as e:
        print(f"[{ts()}] ⚠️ 讀取 {FEATURES_FILE} 失敗：{e}")
        return defaults
    if not isinstance(data, dict):
        return defaults
    merged = defaults.copy()
    for key, value in data.items():
        if key in merged:
            merged[key] = bool(value)
    return merged


def feature_enabled(name: str) -> bool:
    return bool(FEATURES.get(name, True))


def _is_unauthorized_status(status: int | None, include_403: bool = True) -> bool:
    if status is None:
        return False
    if include_403:
        return status in (401, 403)
    return status == 401


_ACTION_LABELS = {
    "draft": "建立草稿",
    "check-status": "檢查訂單狀態",
    "booking": "取得訂單",
    "booking-refresh": "刷新訂單",
    "booking-update": "更新訂單",
    "cabin-allotment": "查詢房型",
    "fetch_itinerary": "查詢行程",
    "fetch_port": "查詢港口",
    "payment": "付款",
    "refresh": "刷新 Token",
    "validate-mmid": "會員驗證",
    "frequent-cruisers": "親友名單",
    "frequent-cruisers-customer": "親友名單",
    "customer-report": "查詢積分",
}




def _action_label(action: str) -> str:
    return _ACTION_LABELS.get(action, action)


def _unauthorized_error(action: str) -> str:
    label = _action_label(action)
    return f"{label}操作失敗"


def _notify_cruise_action_failed(action: str, detail: str = "") -> None:
    line_api, users_file, channel_label = _resolve_cruise_notify_target("CRUISE_ACTION_FAILED")
    if not line_api:
        print(
            f"[{ts()}] [CRUISE] action notify skipped: LINE api missing action={action} channel={channel_label}",
            flush=True,
        )
        return
    users = read_json(users_file, [])
    if not users:
        print(
            f"[{ts()}] [CRUISE] action notify skipped: no users action={action} channel={channel_label}",
            flush=True,
        )
        return
    label = _action_label(action)
    msg_text = f"⚠️ Cruise {label} 操作失敗"
    if detail:
        msg_text += f"\n{detail}"
    ok_count = 0
    error_count = 0
    msg = TextSendMessage(text=msg_text)
    for uid in users:
        try:
            line_api.push_message(uid, msg)
            ok_count += 1
        except Exception as e:
            error_count += 1
            print(f"[{ts()}] [CRUISE] action notify failed channel={channel_label}:", uid, repr(e), flush=True)
    print(
        f"[{ts()}] [CRUISE] action notify done action={action} channel={channel_label} sent={ok_count} errors={error_count}",
        flush=True,
    )


def _handle_unauthorized(
    status: int | None,
    reason: str,
    detail: str = "",
    include_403: bool = True,
    notify_mode: str = "relogin",
) -> bool:
    if _is_unauthorized_status(status, include_403=include_403):
        if notify_mode == "action_fail":
            _notify_cruise_action_failed(reason, detail or f"status={status}")
        else:
            trigger_relogin(reason, detail or f"status={status}")
        return True
    return False


def trigger_relogin(reason: str, detail: str = "") -> None:
    global CRUISE_RELOGIN_NEEDED
    if CRUISE_RELOGIN_NEEDED:
        print(f"[{ts()}] [CRUISE] relogin already needed reason={reason}", flush=True)
        return

    line_api, users_file, channel_label = _resolve_cruise_notify_target("CRUISE_NEED_RELOGIN")
    users = read_json(users_file, [])
    if users and line_api:
        ok_count = 0
        error_count = 0
        msg_text = (
            "⚠️ Cruise 需要重新登入一次（token 失效/未授權）\n"
            "請開啟 SDC 登入並讓 Token Sync 回灌\n"
            f"{detail or reason}"
        )
        msg = TextSendMessage(text=msg_text)
        for uid in users:
            try:
                line_api.push_message(uid, msg)
                ok_count += 1
            except Exception as e:
                error_count += 1
                print(f"[{ts()}] [CRUISE] relogin notify failed channel={channel_label}:", uid, repr(e), flush=True)
        print(
            f"[{ts()}] [CRUISE] relogin notify done channel={channel_label} sent={ok_count} errors={error_count} reason={reason}",
            flush=True,
        )
    else:
        print(
            f"[{ts()}] [CRUISE] relogin notify skipped: no users reason={reason} channel={channel_label}",
            flush=True,
        )

    _append_token_event(
        "relogin_triggered",
        source="bot_server",
        reason=str(reason)[:200],
        detail=str(detail)[:500],
        previous_access=_token_metadata(_latest_tokens.get("accessToken")),
        previous_refresh=_token_metadata(_latest_tokens.get("refreshToken")),
    )
    _latest_tokens.update({
        "accessToken": None,
        "refreshToken": None,
        "user": None,
        "customer_id": None,
        "user_mmid": None,
        "at": None,
    })
    write_json_atomic(TOKENS_CACHE_FILE, _latest_tokens)
    CRUISE_RELOGIN_NEEDED = True


def _is_feature_enabled_live(name: str, log_ctx: str = "") -> bool:
    """Reads features.json from disk to get the live value of a feature flag."""
    if not os.path.exists(FEATURES_FILE):
        print(f"[{ts()}] [{log_ctx}] features missing: {FEATURES_FILE}", flush=True)
        return False
    try:
        lock = FileLock(FEATURES_FILE + ".lock")
        with lock:
            data = read_json(FEATURES_FILE, None)
    except Exception as e:
        print(f"[{ts()}] [{log_ctx}] features read error: {e}", flush=True)
        return False
    if not isinstance(data, dict):
        print(f"[{ts()}] [{log_ctx}] features parse error", flush=True)
        return False
    if name not in data:
        print(f"[{ts()}] [{log_ctx}] features missing key: {name}", flush=True)
        return False
    enabled = bool(data.get(name))
    if not enabled:
        print(f"[{ts()}] [{log_ctx}] features {name} disabled", flush=True)
    return enabled


def is_cruise_daemon_enabled() -> bool:
    return _is_feature_enabled_live("cruise_daemon", "CRUISE")


def is_cruise_admin(user_id: str) -> bool:
    if not user_id:
        return False
    if not os.path.exists(CRUISE_ADMINS_FILE):
        print(f"[{ts()}] [CRUISE] admins missing: {CRUISE_ADMINS_FILE}", flush=True)
        return False
    try:
        lock = FileLock(CRUISE_ADMINS_FILE + ".lock")
        with lock:
            admins = read_json(CRUISE_ADMINS_FILE, [])
    except Exception as e:
        print(f"[{ts()}] [CRUISE] admins read error: {e}", flush=True)
        return False
    if not isinstance(admins, list):
        return False
    return user_id in admins


def set_feature(name: str, enabled: bool) -> bool:
    try:
        lock = FileLock(FEATURES_FILE + ".lock")
        with lock:
            data = read_json(FEATURES_FILE, {})
            if not isinstance(data, dict):
                data = {}
            data[name] = bool(enabled)
            write_json_atomic(FEATURES_FILE, data)
        FEATURES[name] = bool(enabled)
        return True
    except Exception as e:
        print(f"[{ts()}] ⚠️ 更新 {FEATURES_FILE} 失敗：{e}")
        return False


def get_latest_access_token():
    access = _latest_tokens.get("accessToken")
    if access:
        return access
    cached = read_json(TOKENS_CACHE_FILE, {})
    if isinstance(cached, dict):
        return cached.get("accessToken") or cached.get("access_token")
    return None


def refresh_access_token(reason: str) -> tuple[bool, str]:
    refresh_token = _latest_tokens.get("refreshToken")
    if not refresh_token:
        trigger_relogin("refresh", "missing refreshToken")
        return False, "missing refreshToken"

    url = f"{CRUISE_BACKEND_BASE}/auth/customer/refresh"
    payload = {"refreshToken": refresh_token}
    headers = {"Content-Type": "application/json"}
    try:
        r = request_cruise("POST", url, headers=headers, json=payload)
    except Exception as ex:
        body_head = str(ex)[:200]
        print(
            f"[{ts()}] [CRUISE] token refresh failed status=None body_head={body_head}",
            flush=True,
        )
        trigger_relogin("refresh", "refresh failed None")
        return False, "refresh failed None"

    status = r.status_code
    if status == 200:
        data = {}
        try:
            data = r.json() or {}
        except Exception:
            data = {}
        access_token = data.get("accessToken")
        new_refresh = data.get("refreshToken")
        if access_token and new_refresh:
            _latest_tokens["accessToken"] = access_token
            _latest_tokens["refreshToken"] = new_refresh
            _latest_tokens["at"] = time.time()
            _save_latest_tokens()
            print(
                f"[{ts()}] [CRUISE] token refreshed ok reason={reason} at={_latest_tokens['at']}",
                flush=True,
            )
            return True, ""
        trigger_relogin("refresh", "refresh failed missing tokens")
        return False, "refresh failed missing tokens"

    body_head = ""
    try:
        detail = r.json()
        body_head = json.dumps(detail, ensure_ascii=False)[:200]
    except Exception:
        body_head = (r.text or "")[:200]
    print(
        f"[{ts()}] [CRUISE] token refresh failed status={status} body_head={body_head}",
        flush=True,
    )
    trigger_relogin("refresh", f"refresh failed {status}")
    return False, f"refresh failed {status}"


def _cruise_payment_headers(access_token: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json",
        "timezone": "Asia/Taipei",
        "Origin": "https://sdr.stardreamcruises.com",
        "Referer": "https://sdr.stardreamcruises.com/",
    }


def _build_auto_post_form(endpoint: str, config: dict) -> str:
    inputs = []
    for k, v in sorted(config.items()):
        name = html.escape(str(k), quote=True)
        value = html.escape(str(v), quote=True)
        inputs.append(f'<input type="hidden" name="{name}" value="{value}">')
    inputs_html = "\n  ".join(inputs)
    action = html.escape(endpoint, quote=True)
    return (
        "<!doctype html>\n"
        "<html><head><meta charset=\"utf-8\"><title>Redirecting...</title></head>\n"
        "<body>\n"
        "  <form id=\"pay\" method=\"POST\" action=\"{action}\">\n"
        "  {inputs}\n"
        "  </form>\n"
        "  <script>document.getElementById('pay').submit();</script>\n"
        "</body></html>\n"
    ).format(action=action, inputs=inputs_html)

#
_latest_tokens.update(read_json(TOKENS_CACHE_FILE, _latest_tokens))
FEATURES = load_features()
#
# ------------------------------------------------------
# monitors.json 專用：一次 read-modify-write（有檔案鎖）
# ------------------------------------------------------
def _update_json_list_with_lock(file_path: str, mutator):
    """Reads, modifies, and writes a JSON file (expected to be a list) under a file lock."""
    lock = FileLock(file_path + ".lock")
    with lock:
        data = read_json(file_path, [])
        mutator(data)
        write_json_atomic(file_path, data)
        return data


def update_monitors(mutator):
    """mutator(monitors_list) 會在同一個 lock 裡讀 / 改 / 寫 monitors.json"""
    return _update_json_list_with_lock(MONITORS_FILE, mutator)


def update_cruise_monitors(mutator):
    """mutator(monitors_list) -> read/modify/write monitors_cruise.json under lock"""
    return _update_json_list_with_lock(CRUISE_MONITORS_FILE, mutator)


def read_cruise_monitors():
    lock = FileLock(CRUISE_MONITORS_FILE + ".lock")
    with lock:
        return read_json(CRUISE_MONITORS_FILE, [])


def _cruise_headers(access_token: str) -> dict:
    return {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json, text/plain, */*",
        "timezone": "Asia/Taipei",
    }


def _resolve_cruise_headers(access_token: str | None, headers_type: str | None) -> dict:
    if headers_type == "payment":
        return _cruise_payment_headers(access_token) if access_token else {}
    if headers_type == "basic":
        return _cruise_headers(access_token) if access_token else {}
    if headers_type in (None, "", "none"):
        return {}
    return {}


def request_cruise(
    method: str,
    url: str,
    *,
    access_token: str | None = None,
    headers_type: str | None = "payment",
    headers: dict | None = None,
    timeout: int | float = 20,
    retries: int = 1,
    retry_statuses: tuple[int, ...] = (502, 503, 504),
    **kwargs,
) -> requests.Response:
    req_headers = headers if headers is not None else _resolve_cruise_headers(access_token, headers_type)
    attempts = max(1, int(retries or 1))
    last_exc = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.request(method, url, headers=req_headers, timeout=timeout, **kwargs)
        except requests.RequestException as ex:
            last_exc = ex
            if attempt < attempts:
                print(
                    f"[{ts()}] [CRUISE] request retrying method={method} url={url} "
                    f"error={type(ex).__name__} attempt={attempt}/{attempts}",
                    flush=True,
                )
                continue
            raise
        if retry_statuses and resp.status_code in retry_statuses and attempt < attempts:
            print(
                f"[{ts()}] [CRUISE] request retrying method={method} url={url} "
                f"status={resp.status_code} attempt={attempt}/{attempts}",
                flush=True,
            )
            continue
        return resp
    if last_exc:
        raise last_exc
    return resp


def fetch_booking_summary(access_token: str, booking_id_numeric: int) -> dict | None:
    customers_url = f"{CRUISE_BACKEND_BASE}/customers/booking/{booking_id_numeric}"
    try:
        r = request_cruise("GET", customers_url, access_token=access_token, headers_type="basic")
        if r.status_code == 200:
            try:
                payload = r.json() or {}
            except Exception:
                payload = None
            print(
                f"[{ts()}] [CRUISE] booking summary source=customers/booking booking_id={booking_id_numeric}",
                flush=True,
            )
            if isinstance(payload, dict):
                payload["__booking_summary_source"] = "customers/booking"
            return payload if isinstance(payload, dict) else None
        body_head = ""
        try:
            body_head = (r.text or "")[:300]
        except Exception:
            body_head = ""
        print(
            f"[{ts()}] [CRUISE] customers/booking fetch failed status={r.status_code} body_head={body_head}",
            flush=True,
        )
    except Exception as ex:
        body_head = str(ex)[:200]
        print(
            f"[{ts()}] [CRUISE] customers/booking fetch failed status=None body_head={body_head}",
            flush=True,
        )

    url = f"{CRUISE_BACKEND_BASE}/booking/{booking_id_numeric}"
    try:
        r = request_cruise("GET", url, access_token=access_token, headers_type="basic")
        r.raise_for_status()
        payload = r.json() or {}
        if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
            payload["data"]["__booking_summary_source"] = "booking"
            print(
                f"[{ts()}] [CRUISE] booking summary source=booking booking_id={booking_id_numeric}",
                flush=True,
            )
            return payload.get("data")
        if isinstance(payload, dict):
            payload["__booking_summary_source"] = "booking"
            print(
                f"[{ts()}] [CRUISE] booking summary source=booking booking_id={booking_id_numeric}",
                flush=True,
            )
            return payload
        return None
    except Exception:
        return None


def _fmt_field(value) -> str:
    if value is None:
        return "（未提供）"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        text = value.strip()
        return text if text else "（未提供）"
    return "（未提供）"


def _fmt_amount(value) -> str:
    if value is None:
        return ""
    if isinstance(value, Decimal):
        text = format(value.normalize(), "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        return text or "0"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    if isinstance(value, str):
        return value.strip()
    return ""


def _amount_decimal(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        text = str(value).strip().replace(",", "")
        if not text:
            return None
        return Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _payment_status_is_paid(value) -> bool:
    if not isinstance(value, str):
        return False
    return value.strip().lower() in {"paid", "success", "succeeded", "completed"}


def _normalize_payment_for_label(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text in PAYMENT_FOR_VALUES:
        return text
    key = text.lower().replace("-", "_").replace(" ", "_")
    return PAYMENT_FOR_ALIASES.get(key)


def _summary_port_credit_card_amount(summary: dict) -> Decimal | None:
    if not isinstance(summary, dict):
        return None
    pcm = summary.get("port_charge_mode")
    if isinstance(pcm, dict):
        amount = _amount_decimal(pcm.get("credit_card"))
        if amount is not None:
            return amount
    return _amount_decimal(summary.get("credit_card"))


def _summary_gratuity_credit_card_amount(summary: dict) -> Decimal | None:
    if not isinstance(summary, dict):
        return None
    mode = summary.get("gratuity_charge_mode")
    if isinstance(mode, list):
        total = Decimal("0")
        found = False
        for item in mode:
            if not isinstance(item, dict) or item.get("is_config_free") is True:
                continue
            amount = _amount_decimal(item.get("credit_card_amount"))
            if amount is None:
                amount = _amount_decimal(item.get("amount"))
            if amount is not None:
                total += amount
                found = True
        if found:
            return total
    if isinstance(mode, dict):
        amount = _amount_decimal(mode.get("credit_card_amount"))
        if amount is None:
            amount = _amount_decimal(mode.get("credit_card"))
        if amount is not None:
            return amount
    return _amount_decimal(summary.get("gratuity_charge_amount"))


def _summary_non_member_surcharge_credit_card_amount(summary: dict) -> Decimal | None:
    if not isinstance(summary, dict):
        return None
    summary_by_method = summary.get("non_member_surcharge_summary")
    if isinstance(summary_by_method, dict):
        amount = _amount_decimal(summary_by_method.get("credit_card"))
        if amount is not None:
            return amount
    mode = summary.get("non_member_surcharge_mode")
    if isinstance(mode, list):
        total = Decimal("0")
        found = False
        for item in mode:
            if not isinstance(item, dict):
                continue
            amount = _amount_decimal(item.get("credit_card_amount"))
            if amount is None:
                amount = _amount_decimal(item.get("amount"))
            if amount is not None:
                total += amount
                found = True
        if found:
            return total
    if isinstance(mode, dict):
        amount = _amount_decimal(mode.get("credit_card_amount"))
        if amount is None:
            amount = _amount_decimal(mode.get("credit_card"))
        if amount is not None:
            return amount
    return _amount_decimal(summary.get("non_member_surcharge_amount"))


def _summary_has_payable_gratuity(summary: dict | None) -> bool:
    if not isinstance(summary, dict):
        return False
    if _payment_status_is_paid(summary.get("gratuity_charge_status")):
        return False
    amount = _summary_gratuity_credit_card_amount(summary)
    return amount is not None and amount > 0


def _summary_credit_card_total_amount(summary: dict, include_gratuity: bool = True) -> Decimal | None:
    if not isinstance(summary, dict):
        return None
    amounts = []
    if not _payment_status_is_paid(summary.get("port_charge_status")):
        port_amount = _summary_port_credit_card_amount(summary)
        if port_amount is not None and port_amount > 0:
            amounts.append(port_amount)
    if include_gratuity and _summary_has_payable_gratuity(summary):
        gratuity_amount = _summary_gratuity_credit_card_amount(summary)
        if gratuity_amount is not None and gratuity_amount > 0:
            amounts.append(gratuity_amount)
    surcharge_status = summary.get("non_member_surcharge_card_status") or summary.get("non_member_surcharge_status")
    if not _payment_status_is_paid(surcharge_status):
        surcharge_amount = _summary_non_member_surcharge_credit_card_amount(summary)
        if surcharge_amount is not None and surcharge_amount > 0:
            amounts.append(surcharge_amount)
    if not amounts:
        return None
    return sum(amounts, Decimal("0"))


def _full_name(person: dict) -> str:
    if not isinstance(person, dict):
        return ""
    name = (
        person.get("full_name")
        or person.get("english_name")
        or person.get("name_en")
        or ""
    )
    if name:
        return name
    given = person.get("given_name") or person.get("first_name") or ""
    surname = person.get("surname") or person.get("last_name") or ""
    if given and surname:
        return f"[{surname}] {given}"
    return " ".join([x for x in [given, surname] if x])


def _chinese_name(person: dict) -> str:
    if not isinstance(person, dict):
        return ""
    return (
        person.get("chinese_name")
        or person.get("traditional_chinese_name")
        or person.get("name_zh")
        or ""
    )


def _phone_number(person: dict) -> str:
    if not isinstance(person, dict):
        return ""
    number = person.get("phone_number") or person.get("phone") or person.get("mobile") or ""
    if  number:
        return f"{number}"
    return number or ""


def _extract_passengers(booking_summary: dict) -> list[dict]:
    for key in ("passenger_list", "passengers", "passengerList"):
        items = booking_summary.get(key)
        if isinstance(items, list):
            return [p for p in items if isinstance(p, dict)]
    return []


def build_paylink_summary_text(
    booking_id: int,
    pay_url: str,
    ttl_seconds: int,
    booking_summary: dict | None,
) -> str:
    ttl_minutes = max(1, int((ttl_seconds + 59) / 60))
    if not isinstance(booking_summary, dict):
        return "\n".join([
            "🧾【付款前二次確認】",
            f"訂單：{booking_id}",
            f"👉 前往付款：{pay_url}（連結有效 {ttl_minutes} 分鐘）",
        ])

    summary = booking_summary
    source_tag = ""
    if summary.get("__booking_summary_source") == "customers/booking":
        source_tag = "(付款前)"
    elif summary.get("__booking_summary_source") == "booking":
        source_tag = "(訂單)"
    order_id = summary.get("id") or booking_id
    departure_date = summary.get("departure_date") or ""
    arrival_date = summary.get("arrival_date") or ""
    port_name = summary.get("traditional_chinese_departing_port") or ""
    itinerary_name = summary.get("traditional_chinese_itinerary_name") or ""
    ship_name = (
        summary.get("traditional_chinese_ship_name")
        or summary.get("ship_name")
        or summary.get("ship_name_zh")
        or ""
    )
    cabin_name = summary.get("traditional_chinese_cabin_name") or ""
    pax = summary.get("design_pax") or summary.get("customer_pax")

    amount = _fmt_amount(_summary_credit_card_total_amount(summary, include_gratuity=False))
    if not amount:
        pcm = summary.get("port_charge_mode")
        if isinstance(pcm, dict):
            amount = _fmt_amount(pcm.get("credit_card"))
        if not amount:
            amount = _fmt_amount(summary.get("credit_card"))

    def _get_person_value(person: dict, aliases: list[str]):
        if not isinstance(person, dict):
            return None
        containers = [
            person,
            person.get("passport"),
            person.get("passportInfo"),
            person.get("passport_info"),
            person.get("personal_information"),
            person.get("personalInfo"),
            person.get("profile"),
            person.get("contact"),
            person.get("contactInfo"),
            person.get("details"),
        ]
        for src in containers:
            if not isinstance(src, dict):
                continue
            for key in aliases:
                val = src.get(key)
                if val is not None and not (isinstance(val, str) and not val.strip()):
                    return val
        return None

    def _append_if(lines: list[str], label: str, value) -> None:
        text = _fmt_field(value)
        if text != "（未提供）":
            lines.append(f"  {label}：{text}")

    def _gender_text(v: str) -> str:
        g = (v or "").strip().lower()
        if g in ("female", "f", "女"):
            return "女"
        if g in ("male", "m", "男"):
            return "男"
        return _fmt_field(v)

    def _fmt_date(v):
        if not v:
            return "（未提供）"
        s = str(v)
        return s.split("T")[0] if "T" in s else s

    passport_issue_aliases = [
        "passport_issuance_country",
        "passportIssuanceCountry",
        "issuing_country",
        "issuingCountry",
    ]

    main = summary.get("main_passenger") if isinstance(summary.get("main_passenger"), dict) else {}
    main_zh = _fmt_field(_chinese_name(main))
    main_en = _fmt_field(_full_name(main))
    main_passport = _fmt_field(_get_person_value(main, ["passport_number", "passportNumber", "passport"]))
    main_phone = _fmt_field(_phone_number(main))
    main_issue_country = _fmt_field(_get_person_value(main, passport_issue_aliases))

    emergency = summary.get("emergency_contact") if isinstance(summary.get("emergency_contact"), dict) else {}
    emergency_zh = _fmt_field(_chinese_name(emergency)) if emergency else ""
    emergency_en = _fmt_field(_full_name(emergency)) if emergency else ""
    emergency_phone = _fmt_field(_phone_number(emergency)) if emergency else ""
    emergency_rel = _fmt_field(emergency.get("relationship_type") or emergency.get("relationship")) if emergency else ""

    passengers = _extract_passengers(summary)
    passengers_available = bool(passengers)

    def passenger_lines(max_count: int) -> list[str]:
        lines = []
        if not passengers_available:
            lines.append("同行乘客：")
            lines.append("（後端未回傳/尚未完成）")
            return lines
        for idx, p in enumerate(passengers[:max_count], 1):
            zh = _fmt_field(_chinese_name(p))
            en = _fmt_field(_full_name(p))
            passport = _fmt_field(_get_person_value(p, ["passport_number", "passportNumber", "passport"]))
            issue_date = _fmt_date(_get_person_value(p, ["passport_issuance_date", "passportIssuanceDate"]))
            expiry_date = _fmt_date(_get_person_value(p, ["passport_expiry_date", "passportExpiryDate"]))
            issue_country = _fmt_field(_get_person_value(p, passport_issue_aliases))
            dob = _fmt_date(_get_person_value(p, ["date_of_birth", "dateOfBirth", "dob"]))
            gender = _gender_text(p.get("gender") or "")
            email = _fmt_field(_get_person_value(p, ["email"]))
            re_email = _fmt_field(_get_person_value(p, ["re-email", "re_email", "reEmail"]) or _get_person_value(p, ["email"]))
            phone = _fmt_field(_phone_number(p))
            lines.append(f"同行{idx}：")
            _append_if(lines, "中文名", zh)
            _append_if(lines, "英文名", en)
            _append_if(lines, "護照", passport)
            _append_if(lines, "發照日期", issue_date)
            _append_if(lines, "截止日期", expiry_date)
            _append_if(lines, "發照地", issue_country)
            _append_if(lines, "生日", dob)
            _append_if(lines, "性別", gender)
            if email != "（未提供）" or re_email != "（未提供）":
                lines.append(f"  Email：{email} / {re_email}")
            _append_if(lines, "電話", phone)
            lines.append("")
        if len(passengers) > max_count:
            lines.append("...其餘略")
        return lines

    def emergency_lines(include_details: bool) -> list[str]:
        lines = ["緊急聯絡人："]
        if not emergency:
            lines.append("（未提供）")
            return lines
        em_zh = emergency_zh
        if em_zh == "（未提供）":
            _, emergencies = _load_private_people()
            token = _full_name(emergency)
            match = _match_alias(token, emergencies)
            if isinstance(match, dict):
                em_zh = _fmt_field(match.get("chinese_name"))
            if em_zh == "（未提供）":
                def _norm_name(v: str) -> str:
                    return (v or "").strip().upper()
                g = _norm_name(emergency.get("first_name") or emergency.get("given_name"))
                s = _norm_name(emergency.get("last_name") or emergency.get("surname"))
                if g or s:
                    for item in emergencies:
                        if not isinstance(item, dict):
                            continue
                        contact = item.get("emergency_contact")
                        if not isinstance(contact, dict):
                            continue
                        cg = _norm_name(contact.get("first_name") or contact.get("given_name"))
                        cs = _norm_name(contact.get("last_name") or contact.get("surname"))
                        if g == cg and s == cs:
                            em_zh = _fmt_field(item.get("chinese_name"))
                            break
        lines.append(f"- 中文名：{_fmt_field(em_zh)}")
        _append_if(lines, "英文名", emergency_en)
        if include_details:
            _append_if(lines, "電話", emergency_phone)
            _append_if(lines, "關係", emergency_rel)
        return lines

    def assemble(max_count: int, include_emergency_details: bool) -> str:
        date_text = departure_date if not arrival_date else f"{departure_date} ～ {arrival_date}"
        lines = [
            f"🧾【付款前二次確認】{source_tag}",
            f"訂單：{_fmt_field(order_id)}",
            f"日期：{_fmt_field(date_text)}",
            f"出發：{_fmt_field(port_name)}",
            f"航程：{_fmt_field(itinerary_name)}",
        ]
        if ship_name:
            lines.append(f"船名：{_fmt_field(ship_name)}")
        lines.extend([
            f"房型：{_fmt_field(cabin_name)}",
            f"人數：{_fmt_field(pax)}",
            f"金額：TWD {_fmt_field(amount)}",
            "",
            "主要乘客：",
            f"- 中文名：{main_zh}",
        ])
        _append_if(lines, "英文名", main_en)
        _append_if(lines, "護照", main_passport)
        _append_if(lines, "發照日期", _fmt_date(_get_person_value(main, ["passport_issuance_date", "passportIssuanceDate"])))
        _append_if(lines, "截止日期", _fmt_date(_get_person_value(main, ["passport_expiry_date", "passportExpiryDate"])))
        _append_if(lines, "發照地", main_issue_country)
        _append_if(lines, "生日", _fmt_date(_get_person_value(main, ["date_of_birth", "dateOfBirth", "dob"])))
        _append_if(lines, "性別", _gender_text(main.get("gender") or ""))
        main_email = _fmt_field(_get_person_value(main, ["email"]))
        main_re_email = _fmt_field(_get_person_value(main, ["re-email", "re_email", "reEmail"]) or _get_person_value(main, ["email"]))
        if main_email != "（未提供）" or main_re_email != "（未提供）":
            lines.append(f"  Email：{main_email} / {main_re_email}")
        _append_if(lines, "電話", main_phone)
        lines.append("")
        lines.extend(passenger_lines(max_count))
        lines.append("")
        lines.extend(emergency_lines(include_emergency_details))
        lines.append("")
        lines.append(f"👉 前往付款：{pay_url}（連結有效 {ttl_minutes} 分鐘）")
        return "\n".join(lines).strip()

    max_count = min(len(passengers), 6) if passengers_available else 0
    include_emergency_details = True
    for _ in range(8):
        text = assemble(max_count, include_emergency_details)
        if len(text) <= 2000:
            return text
        if max_count > 1:
            max_count -= 1
            continue
        if include_emergency_details:
            include_emergency_details = False
            continue
        break

    return "\n".join([
        "🧾【付款前二次確認】",
        f"訂單：{booking_id}",
        f"👉 前往付款：{pay_url}（連結有效 {ttl_minutes} 分鐘）",
    ])


def _normalize_ttl_seconds(value) -> int:
    try:
        ttl_seconds = int(value)
    except Exception:
        ttl_seconds = 300
    if ttl_seconds < 60:
        ttl_seconds = 60
    if ttl_seconds > 300:
        ttl_seconds = 300
    return ttl_seconds


def _normalize_payment_method(value) -> list | None:
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        return [value]
    if isinstance(value, str) and value.strip():
        return [{"payment_for": PAYMENT_FOR_PORT_CHARGE, "payment_method": value.strip()}]
    return None


def _build_payment_items(
    method_value,
    include_surcharge: bool,
    include_gratuity: bool = False,
) -> list | None:
    items = _normalize_payment_method(method_value)
    if not items:
        return None
    normalized = []
    has_port_charge = False
    has_surcharge = False
    has_gratuity = False
    for item in items:
        if not isinstance(item, dict):
            return None
        entry = dict(item)
        if not entry.get("payment_for"):
            entry["payment_for"] = PAYMENT_FOR_PORT_CHARGE
        mapped_for = _normalize_payment_for_label(entry.get("payment_for"))
        if mapped_for:
            entry["payment_for"] = mapped_for
        if not entry.get("payment_method"):
            return None
        if entry.get("payment_for") == PAYMENT_FOR_PORT_CHARGE:
            has_port_charge = True
        if entry.get("payment_for") == PAYMENT_FOR_NON_MEMBER_SURCHARGE:
            has_surcharge = True
        if entry.get("payment_for") == PAYMENT_FOR_GRATUITY_CHARGE:
            has_gratuity = True
        normalized.append(entry)
    if not normalized:
        return None
    if not has_port_charge:
        normalized.insert(0, {
            "payment_for": PAYMENT_FOR_PORT_CHARGE,
            "payment_method": normalized[0].get("payment_method"),
        })
    if include_surcharge:
        if not has_surcharge:
            normalized.append({
                "payment_for": PAYMENT_FOR_NON_MEMBER_SURCHARGE,
                "payment_method": normalized[0].get("payment_method"),
            })
    else:
        normalized = [item for item in normalized if item.get("payment_for") != PAYMENT_FOR_NON_MEMBER_SURCHARGE]
    if include_gratuity and not has_gratuity:
        normalized.append({
            "payment_for": PAYMENT_FOR_GRATUITY_CHARGE,
            "payment_method": normalized[0].get("payment_method"),
        })
    elif not include_gratuity:
        normalized = [item for item in normalized if item.get("payment_for") != PAYMENT_FOR_GRATUITY_CHARGE]
    return normalized


def _make_trace_id() -> str:
    return f"{int(time.time())}-{secrets.token_hex(3)}"

_RECORD_UPDATED_TIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _gen_record_updated_time() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%SZ")


def _looks_like_record_updated_time(v: str | None) -> bool:
    return isinstance(v, str) and bool(_RECORD_UPDATED_TIME_RE.match(v.strip()))


def _ensure_record_updated_time(v: str | None) -> str:
    if _looks_like_record_updated_time(v):
        return v.strip()
    return _gen_record_updated_time()


def _extract_record_updated_time(summary: dict, fallback: str | None) -> str | None:
    for key in ("recordUpdatedTime", "record_updated_time", "record_updated_at", "updated_at"):
        value = summary.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    if isinstance(fallback, str) and fallback.strip():
        return fallback.strip()
    return None


def _is_booking_cancelled(summary: dict) -> bool:
    for key in ("deleted_at", "cancelled_at", "canceled_at"):
        if summary.get(key):
            return True
    status = (summary.get("status") or summary.get("booking_status") or "").lower()
    return "cancel" in status


def get_public_base_url(req=None) -> str:
    if PUBLIC_BASE_URL:
        return PUBLIC_BASE_URL.rstrip("/")
    try:
        if req is None:
            req = request
        proto = req.headers.get("X-Forwarded-Proto")
        host = req.headers.get("X-Forwarded-Host")
        if proto and host:
            return f"{proto}://{host}"
        return req.url_root.rstrip("/")
    except Exception:
        return "http://127.0.0.1:5000"


def _get_base_url() -> str:
    return get_public_base_url(request)


def create_paylink_entry(
    booking_id: int,
    record_updated_time: str,
    payment_method: list,
    ttl_seconds: int,
) -> dict | None:
    now = int(time.time())
    expires_at = now + ttl_seconds

    lock = FileLock(PAY_LINKS_LOCK)
    with lock:
        links = read_json(PAY_LINKS_FILE, {})
        if not isinstance(links, dict):
            links = {}

        code = None
        for _ in range(5):
            candidate = secrets.token_urlsafe(8)
            if candidate not in links:
                code = candidate
                break
        if not code:
            return None

        links[code] = {
            "booking_id": booking_id,
            "recordUpdatedTime": record_updated_time,
            "payment_method": payment_method,
            "created_at": now,
            "expires_at": expires_at,
            "used_at": 0,
        }
        write_json_atomic(PAY_LINKS_FILE, links)

    return {"code": code, "expires_at": expires_at}


def _update_paylink_url(code: str, pay_url: str) -> None:
    if not code or not pay_url:
        return
    lock = FileLock(PAY_LINKS_LOCK)
    with lock:
        links = read_json(PAY_LINKS_FILE, {})
        entry = links.get(code) if isinstance(links, dict) else None
        if isinstance(entry, dict):
            entry["pay_url"] = pay_url
            links[code] = entry
            write_json_atomic(PAY_LINKS_FILE, links)


def _refresh_booking_for_payment(access_token: str, booking_id: int, fallback_rut: str | None) -> tuple[dict | None, str | None]:
    booking_summary = fetch_booking_summary(access_token, booking_id) or {}
    if not isinstance(booking_summary, dict):
        booking_summary = {}
    latest_record_updated_time = _extract_record_updated_time(booking_summary, fallback_rut)
    return booking_summary, latest_record_updated_time


def _create_credit_card_paylink_for_booking(
    booking_id: int,
    record_updated_time: str,
    ttl_seconds: int,
    booking_summary: dict | None,
) -> tuple[dict, int]:
    payment_method = _build_payment_items(
        "credit_card",
        include_surcharge=False,
        include_gratuity=False,
    )
    if not payment_method:
        return {"ok": False, "error": "invalid payment_method"}, 400
    paylink_entry = create_paylink_entry(
        booking_id=booking_id,
        record_updated_time=record_updated_time,
        payment_method=payment_method,
        ttl_seconds=ttl_seconds,
    )
    if not paylink_entry:
        return {"ok": False, "error": "無法建立付款連結"}, 500

    pay_url = f"{_get_base_url()}/cruise/pay/{paylink_entry['code']}"
    _update_paylink_url(paylink_entry["code"], pay_url)
    summary_text = build_paylink_summary_text(
        booking_id=booking_id,
        pay_url=pay_url,
        ttl_seconds=ttl_seconds,
        booking_summary=booking_summary if isinstance(booking_summary, dict) else None,
    )
    return {
        "ok": True,
        "summary_text": summary_text,
        "pay_url": pay_url,
        "expires_at": datetime.fromtimestamp(paylink_entry["expires_at"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }, 200


def _rwcc_error_reason(response) -> tuple[str, dict]:
    # Only expose known diagnostics. Backend messages can echo passenger data.
    try:
        data = response.json()
    except ValueError:
        return "官網未回傳 JSON 錯誤說明", {}
    if not isinstance(data, dict):
        return "無法辨識官網錯誤格式", {}
    diagnostics = {}
    for key in ("code", "statusCode", "httpStatus"):
        if re.fullmatch(r"[0-9]{3,5}", str(data.get(key))):
            diagnostics[key] = data[key]
    messages = data.get("message") or data.get("error")
    if not isinstance(messages, list):
        messages = [messages]
    reasons = []
    fields = set()
    for message in messages:
        if not isinstance(message, str):
            continue
        msg = message.lower()
        fields.update(re.findall(
            r"\b(?:payment_method(?:\.\d{1,2}\.(?:payment_for|payment_method))?|payment_for|"
            r"recordupdatedtime|booking_id|port_charge|non_member_surcharge|rwcc_points)\b", msg
        ))
        if "insufficient" in msg or "not enough" in msg or "不足" in msg:
            reason = "官網提示餘額或可用額度不足"
        elif "already paid" in msg:
            reason = "官網顯示已付款，請勿重複付款"
        elif "recordupdatedtime" in msg or "record updated" in msg:
            reason = "請檢查訂單更新時間 (recordUpdatedTime)"
        elif "payment_for" in msg:
            reason = "請檢查付款項目 (payment_for)"
        elif "payment_method" in msg or "payment method" in msg:
            reason = "請檢查付款方式 (payment_method)"
        elif "booking_id" in msg:
            reason = "請檢查訂單編號 (booking_id)"
        elif "expired" in msg:
            reason = "官網提示已逾期，請確認訂單及登入狀態"
        else:
            continue
        if reason not in reasons:
            reasons.append(reason)
    diagnostics["fields"] = sorted(fields)
    reason = "、".join(reasons) or "官網未提供可辨識的原因，請確認訂單狀態"
    return reason, diagnostics


_rwcc_forms = {}
_rwcc_forms_lock = threading.Lock()


def _expire_rwcc_form(code):
    with _rwcc_forms_lock:
        _rwcc_forms.pop(code, None)


@app.route("/cruise/rwcc/<code>", methods=["GET", "POST"])
def cruise_rwcc_checkout(code):
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
               "X-Frame-Options": "DENY", "Content-Type": "text/html; charset=utf-8"}
    with _rwcc_forms_lock:
        item = _rwcc_forms.get(code)
        if not item or item["expires"] <= time.time():
            return "連結已使用或失效，請先至星夢官網確認訂單付款狀態。", 410, headers
        # LINE previews only GET the landing page. Release the signed form once.
        if request.method == "POST":
            _rwcc_forms.pop(code)
            return item["form"], 200, headers
    return (
        '<!doctype html><html lang="zh-Hant"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        '<title>星夢郵輪服務費</title><body style="max-width:30em;margin:10vh auto;padding:1em">'
        f'<h2>星夢郵輪服務費</h2><p>{html.escape(item["amount"])}</p>'
        '<p>若已付款，請勿重複操作。此連結僅可前往付款一次。</p>'
        '<form method="post"><button style="font-size:1.1em;padding:12px">前往信用卡付款</button></form></body></html>',
        200, headers,
    )


def _rwcc_gratuity_link(payload, diagnostics, summary, booking_id, points, ttl_seconds):
    amount = _to_decimal(diagnostics.get("amount"))
    if not amount or amount <= 0 or diagnostics.get("transaction_type") != "sale":
        return None
    if (not _summary_has_payable_gratuity(summary)
            or str(summary.get("id", booking_id)) != str(booking_id)
            or amount != _summary_gratuity_credit_card_amount(summary)
            or _payment_status_is_paid(summary.get("customer_order_status"))
            or summary.get("payment_method") != PAYMENT_METHOD_RWCC):
        return None
    modes = summary.get("gratuity_charge_mode") or []
    if isinstance(modes, dict):
        modes = [modes]
    currencies = {m.get("payment_gateway_currency_code") or m.get("currency")
                  for m in modes if isinstance(m, dict) and not m.get("is_config_free")}
    currency = diagnostics.get("currency")
    if not currency or currencies != {currency}:
        return None
    gateway = payload["cybersource_response"]
    endpoint, config = gateway["endPoint"], gateway["config"]
    if (not isinstance(endpoint, str)
            or not re.fullmatch(r"https://(?:[a-z0-9-]+\.)*cybersource\.com/[^\s\\]*", endpoint, re.I)
            or not config.get("signature") or not config.get("transaction_uuid")):
        return None
    fare = _to_decimal(summary.get("cabin_fare"))
    port = _to_decimal(points)
    if fare is None or not port:
        return None
    total = _fmt_decimal(fare + port)
    charge = f"{currency} {amount:,.2f}"
    ttl = _normalize_ttl_seconds(ttl_seconds)
    code = secrets.token_urlsafe(32)
    if not PUBLIC_BASE_URL.startswith("https://"):
        return None
    url = f"{PUBLIC_BASE_URL.rstrip('/')}/cruise/rwcc/{code}"
    expires = int(time.time()) + ttl
    with _rwcc_forms_lock:
        _rwcc_forms[code] = {
            "expires": expires, "amount": charge,
            "form": _build_auto_post_form(endpoint, config),
        }
    timer = threading.Timer(ttl, _expire_rwcc_form, args=(code,))
    timer.daemon = True
    timer.start()
    text = (
        f"郵輪訂單待付款｜{summary.get('departure_date') or ''}\n訂單：{booking_id}\n"
        f"預計使用 {total} 點客房積分（房費 {_fmt_decimal(fare)} 點、港務費 {_fmt_decimal(port)} 點）\n"
        f"服務費待刷卡：{charge}\n"
        f"請於 {datetime.fromtimestamp(expires):%H:%M:%S} 前開啟，限本人使用，請勿轉傳。\n"
        f"{url}\n付款完成後請至官網確認訂單與扣點狀態。"
    )
    return {"ok": True, "payment_pending": True, "pay_url": url, "summary_text": text}


def _rwcc_gateway_diagnostics(payload):
    gateway = payload.get("cybersource_response") if isinstance(payload, dict) else None
    if not isinstance(gateway, dict) or not gateway.get("endPoint"):
        return {}
    details = {"gateway": "cybersource"}
    config = gateway.get("config")
    if isinstance(config, dict):
        # Never store the signed form, customer fields or gateway URL.
        for key, pattern in (
            ("amount", r"[0-9]{1,12}(?:\.[0-9]{1,6})?"),
            ("currency", r"[A-Z]{3}"),
            ("transaction_type", r"[a-z_]{1,40}(?:,[a-z_]{1,40})?"),
        ):
            value = str(config.get(key, ""))
            if re.fullmatch(pattern, value):
                details[key] = value
    return details


def _pay_port_charge_with_rwcc(
    booking_id: int,
    record_updated_time: str,
    required_rwcc_points: str | None = None,
    ttl_seconds: int = 300,
) -> tuple[dict, int]:
    access_token = get_latest_access_token()
    if not access_token:
        return {"ok": False, "error": "請先手動登入一次讓 Token Sync 回灌"}, 401

    payment_method = _build_payment_items(PAYMENT_METHOD_RWCC, include_surcharge=False)
    if not payment_method:
        return {"ok": False, "error": "invalid payment_method"}, 400

    body = {
        "booking_id": booking_id,
        "payment_method": [item for item in payment_method if item.get("payment_for") == PAYMENT_FOR_PORT_CHARGE],
        "recordUpdatedTime": record_updated_time,
    }
    url = f"{CRUISE_BACKEND_BASE}/customers/v2/booking/payment/{booking_id}"
    trace = _make_trace_id()

    def log_result(status, reason, diagnostics=None):
        entry = {
            "time": ts(), "trace": trace, "status": status, "reason": reason,
            "response": diagnostics or {},
            "booking_id": "***" + str(booking_id)[-3:] if booking_id >= 1000 else "***",
            "payment_method": body["payment_method"],
            "recordUpdatedTime": record_updated_time if _RECORD_UPDATED_TIME_RE.fullmatch(record_updated_time) else "other",
        }
        path = os.path.join(STATE_DIR, "rwcc_payments.jsonl")
        try:
            with FileLock(path + ".lock", timeout=2), open(path, "a", encoding="utf-8") as log:
                log.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            print(f"[CRUISE] RWCC log failed trace={trace} {type(exc).__name__}", flush=True)

    try:
        r = request_cruise("POST", url, access_token=access_token, headers_type="payment", json=body)
    except Exception as ex:
        log_result(None, type(ex).__name__)
        return {"ok": False, "error": f"客房積分兌換結果未確認，請先查詢訂單，避免重複付款。\n查詢編號：{trace}"}, 502

    if _handle_unauthorized(r.status_code, "payment", f"status={r.status_code}", notify_mode="action_fail"):
        log_result(r.status_code, "unauthorized")
        return {"ok": False, "error": _unauthorized_error("payment")}, 401
    if r.status_code >= 400:
        reason, diagnostics = _rwcc_error_reason(r)
        log_result(r.status_code, reason, diagnostics)
        return {"ok": False, "error": f"客房積分兌換失敗 (status={r.status_code})\n{reason}\n查詢編號：{trace}"}, 502

    payload = {}
    try:
        payload = r.json() or {}
    except Exception:
        payload = {}
    diagnostics = _rwcc_gateway_diagnostics(payload)

    refreshed_summary = {}
    latest_record_updated_time = record_updated_time
    status_text = ""
    for attempt in range(2):
        refreshed_summary, latest_record_updated_time = _refresh_booking_for_payment(
            access_token,
            booking_id,
            latest_record_updated_time,
        )
        status_text = str(refreshed_summary.get("port_charge_status") or "").strip().lower()
        if _payment_status_is_paid(status_text):
            break
        if attempt == 0:
            time.sleep(1)
    diagnostics["port_charge_status"] = status_text if status_text in {
        "paid", "unpaid", "pending", "completed", "success", "succeeded", "failed"
    } else "unknown"
    link = _rwcc_gratuity_link(payload, diagnostics, refreshed_summary, booking_id,
                               required_rwcc_points, ttl_seconds)
    if link:
        log_result(r.status_code, "gratuity_payment_pending", diagnostics)
        return link, 200
    if diagnostics.get("gateway") and _to_decimal(diagnostics.get("amount")) != 0:
        log_result(r.status_code, "gateway_review_required", diagnostics)
        return {"ok": False, "error": f"無法核對剩餘款項或付款表單，請至官網確認，勿重複付款。\n查詢編號：{trace}"}, 502
    if not _payment_status_is_paid(status_text):
        log_result(r.status_code, "payment_unconfirmed", diagnostics)
        message = "港務費尚未確認付清"
        if diagnostics.get("gateway"):
            message = "官網回傳付款表單，積分兌換尚未確認"
            if "amount" in diagnostics and "currency" in diagnostics:
                message += f"（表單金額 {diagnostics['currency']} {diagnostics['amount']}）"
        return {
            "ok": False,
            "error": f"{message}。請先查詢官網訂單，勿重複付款。\n查詢編號：{trace}",
        }, 502

    log_result(r.status_code, "paid", diagnostics)
    if refreshed_summary.get("payment_method") != PAYMENT_METHOD_RWCC:
        return {"ok": True, "summary_text": f"訂單 {booking_id} 港務費已付清，請至官網確認付款方式。"}, 200
    required_text = _fmt_decimal(required_rwcc_points) if required_rwcc_points is not None else ""
    lines = [
        "✅ 已使用客房積分抵扣港務費",
        f"訂單：{booking_id}",
    ]
    if required_text:
        lines.append(f"本次抵扣：{required_text} 客房積分")
    if isinstance(refreshed_summary, dict):
        date_text = refreshed_summary.get("departure_date")
        itinerary = refreshed_summary.get("traditional_chinese_itinerary_name") or refreshed_summary.get("itinerary_name")
        cabin_name = refreshed_summary.get("traditional_chinese_cabin_name") or refreshed_summary.get("cabin_name")
        if date_text:
            lines.append(f"日期：{date_text}")
        if itinerary:
            lines.append(f"航程：{itinerary}")
        if cabin_name:
            lines.append(f"房型：{cabin_name}")
    return {
        "ok": True,
        "summary_text": "\n".join(lines),
        "recordUpdatedTime": latest_record_updated_time,
        "booking_summary": refreshed_summary if isinstance(refreshed_summary, dict) else None,
    }, 200


def _continue_rwcc_pending(line_user_id: str, use_rwcc: bool) -> tuple[dict, int]:
    pending = _get_rwcc_pending(line_user_id)
    if not pending:
        return {"ok": False, "error": "沒有待確認的客房積分訂單，請重新下訂"}, 400

    try:
        booking_id = int(pending.get("booking_id") or 0)
    except Exception:
        booking_id = 0
    record_updated_time = pending.get("recordUpdatedTime")
    ttl_seconds = int(pending.get("ttl_seconds") or 300)
    required_rwcc_points = pending.get("required_rwcc_points")
    if booking_id <= 0 or not isinstance(record_updated_time, str) or not record_updated_time.strip():
        return {"ok": False, "error": "待確認訂單資料不完整，請重新下訂"}, 400

    access_token = get_latest_access_token()
    if not access_token:
        return {"ok": False, "error": "請先手動登入一次讓 Token Sync 回灌"}, 401

    booking_summary, latest_record_updated_time = _refresh_booking_for_payment(access_token, booking_id, record_updated_time)
    if not latest_record_updated_time:
        return {"ok": False, "error": "無法取得 recordUpdatedTime，請重新下訂"}, 400

    if use_rwcc and not booking_summary:
        return {"ok": False, "error": "無法確認訂單，尚未送出積分付款。請稍後再試。"}, 502
    # Claim this exact confirmation before payment, without removing a newer order.
    if not _pop_rwcc_pending(line_user_id, pending):
        return {"ok": False, "error": "確認已處理或已變更，請查看最新訂單。"}, 409
    if use_rwcc:
        if _payment_status_is_paid(booking_summary.get("port_charge_status")):
            return {"ok": True, "summary_text": f"訂單 {booking_id} 港務費已付清，未再次扣點。"}, 200
        result, status = _pay_port_charge_with_rwcc(
            booking_id=booking_id,
            record_updated_time=latest_record_updated_time,
            required_rwcc_points=required_rwcc_points,
            ttl_seconds=ttl_seconds,
        )
        return result, status
    result, status = _create_credit_card_paylink_for_booking(
        booking_id=booking_id,
        record_updated_time=latest_record_updated_time,
        ttl_seconds=ttl_seconds,
        booking_summary=booking_summary,
    )
    return result, status


def _log_backend_response(trace_id: str, label: str, resp: requests.Response):
    body = ""
    try:
        body = resp.text or ""
    except Exception:
        body = ""
    body = body[:500]
    print(
        f"[{ts()}] [CRUISE] trace={trace_id} {label} status={resp.status_code} body={body}",
        flush=True,
    )


def _parse_json_response(resp: requests.Response) -> dict | None:
    try:
        data = resp.json()
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _book_and_paylink_flow(data: dict, base_url: str, trace_id: str) -> tuple[dict, int]:
    access_token = get_latest_access_token()
    if not access_token:
        return {"ok": False, "error": "請先手動登入一次讓 Token Sync 回灌"}, 401

    def to_int(value):
        try:
            return int(value)
        except Exception:
            return 0

    def to_int_or_none(value):
        try:
            v = int(value)
            return v if v > 0 else None
        except Exception:
            return None

    cabin_allotment_id = to_int(data.get("cabin_allotment_id"))
    customer_pax = to_int(data.get("customer_pax"))
    itinerary_id = to_int(data.get("itinerary_id"))
    non_member_surcharge_id = to_int_or_none(data.get("non_member_surcharge_id"))
    gratuity_charge_id = to_int_or_none(data.get("gratuity_charge_id") or data.get("gratuityChargeId"))
    record_updated_time = data.get("record_updated_time") or data.get("recordUpdatedTime")

    missing = []
    if cabin_allotment_id <= 0:
        missing.append("cabin_allotment_id")
    if customer_pax <= 0:
        missing.append("customer_pax")
    if itinerary_id <= 0:
        missing.append("itinerary_id")
    if missing:
        return {"ok": False, "error": f"缺少必要欄位: {', '.join(missing)}"}, 400

    record_updated_time = _ensure_record_updated_time(record_updated_time)

    payment_method = _build_payment_items(
        data.get("payment_method"),
        include_surcharge=non_member_surcharge_id is not None,
    )
    if not payment_method:
        return {"ok": False, "error": "invalid payment_method"}, 400

    ttl_seconds = _normalize_ttl_seconds(data.get("ttl_seconds", 300))
    headers = _cruise_payment_headers(access_token)

    print(f"[{ts()}] [CRUISE] trace={trace_id} draft record_updated_time={record_updated_time}", flush=True)
    draft_payload = {
        "cabin_allotment_id": cabin_allotment_id,
        "customer_pax": customer_pax,
        "gratuity_charge_id": gratuity_charge_id,
        "itinerary_id": itinerary_id,
        "record_updated_time": record_updated_time,
        "non_member_surcharge_id": non_member_surcharge_id,
    }

    for attempt in range(2):
        draft_url = f"{CRUISE_BACKEND_BASE}/customers/v2/booking/draft"
        try:
            r = request_cruise("POST", draft_url, headers=headers, json=draft_payload)
        except Exception as ex:
            print(f"[{ts()}] [CRUISE] trace={trace_id} draft error={type(ex).__name__}", flush=True)
            return {"ok": False, "error": "後端建立草稿失敗，請稍後重試"}, 502
        if _handle_unauthorized(r.status_code, "draft", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
            _log_backend_response(trace_id, "draft", r)
            return {"ok": False, "error": _unauthorized_error("draft")}, 401
        if r.status_code >= 400:
            _log_backend_response(trace_id, "draft", r)
            return {"ok": False, "error": "後端建立草稿失敗，請稍後重試"}, 502

        draft_data = _parse_json_response(r) or {}
        booking_id = draft_data.get("booking_id")
        if not booking_id:
            return {"ok": False, "error": "後端回傳缺少 booking_id"}, 502

        check_url = f"{CRUISE_BACKEND_BASE}/booking/check-status/{booking_id}"
        try:
            r = request_cruise("GET", check_url, headers=headers)
        except Exception as ex:
            print(f"[{ts()}] [CRUISE] trace={trace_id} check-status error={type(ex).__name__}", flush=True)
            return {"ok": False, "error": "後端查詢訂單狀態失敗，請稍後重試"}, 502
        if _handle_unauthorized(r.status_code, "check-status", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
            _log_backend_response(trace_id, "check-status", r)
            return {"ok": False, "error": _unauthorized_error("check-status")}, 401
        if r.status_code >= 400:
            _log_backend_response(trace_id, "check-status", r)
            return {"ok": False, "error": "後端查詢訂單狀態失敗，請稍後重試"}, 502

        check_data = _parse_json_response(r) or {}
        numeric_id = check_data.get("id") or check_data.get("booking_id")
        try:
            numeric_id = int(numeric_id)
        except Exception:
            numeric_id = 0
        if numeric_id <= 0:
            return {"ok": False, "error": "後端回傳缺少 numeric_id"}, 502

        booking_url = f"{CRUISE_BACKEND_BASE}/booking/{numeric_id}"
        try:
            r = request_cruise("GET", booking_url, headers=headers)
        except Exception as ex:
            print(f"[{ts()}] [CRUISE] trace={trace_id} booking error={type(ex).__name__}", flush=True)
            return {"ok": False, "error": "後端查詢訂單詳情失敗，請稍後重試"}, 502
        if _handle_unauthorized(r.status_code, "booking", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
            _log_backend_response(trace_id, "booking", r)
            return {"ok": False, "error": _unauthorized_error("booking")}, 401
        if r.status_code >= 400:
            _log_backend_response(trace_id, "booking", r)
            body_text = ""
            try:
                body_text = r.text or ""
            except Exception:
                body_text = ""
            if "Order has been cancelled" in body_text:
                if attempt == 0:
                    continue
                return {"ok": False, "error": "訂單已取消，請稍後重試"}, 400
            return {"ok": False, "error": "後端查詢訂單詳情失敗，請稍後重試"}, 502

        booking_payload = _parse_json_response(r) or {}
        booking_summary = booking_payload.get("data") if isinstance(booking_payload, dict) else None
        if booking_summary is None:
            booking_summary = booking_payload
        if not isinstance(booking_summary, dict):
            return {"ok": False, "error": "後端回傳訂單資料格式錯誤"}, 502

        if _is_booking_cancelled(booking_summary):
            if attempt == 0:
                continue
            return {"ok": False, "error": "訂單已取消，請稍後重試"}, 400

        latest_record_updated_time = _extract_record_updated_time(booking_summary, record_updated_time)
        if not latest_record_updated_time:
            print(f"[{ts()}] [CRUISE] trace={trace_id} missing recordUpdatedTime", flush=True)
            return {"ok": False, "error": "後端缺少 recordUpdatedTime"}, 502

        payment_method_for_link = _build_payment_items(
            payment_method,
            include_surcharge=non_member_surcharge_id is not None,
            include_gratuity=False,
        )
        if not payment_method_for_link:
            return {"ok": False, "error": "invalid payment_method"}, 400

        paylink_entry = create_paylink_entry(
            booking_id=numeric_id,
            record_updated_time=latest_record_updated_time,
            payment_method=payment_method_for_link,
            ttl_seconds=ttl_seconds,
        )
        if not paylink_entry:
            return {"ok": False, "error": "failed to generate code"}, 500

        code = paylink_entry["code"]
        expires_at_epoch = paylink_entry["expires_at"]
        expires_at_iso = datetime.fromtimestamp(expires_at_epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        pay_url = f"{base_url}/cruise/pay/{code}"
        print(
            f"[{ts()}] [CRUISE] paylink base_url PUBLIC_BASE_URL raw='{PUBLIC_BASE_URL}' "
            f"resolved_base_from_arg='{base_url}' pay_url='{pay_url}'",
            flush=True,
        )
        _update_paylink_url(code, pay_url)
        summary_text = build_paylink_summary_text(
            booking_id=numeric_id,
            pay_url=pay_url,
            ttl_seconds=ttl_seconds,
            booking_summary=booking_summary,
        )

        return {
            "ok": True,
            "booking_id": booking_id,
            "numeric_id": numeric_id,
            "summary_text": summary_text,
            "pay_url": pay_url,
            "expires_at": expires_at_iso,
            "code": code,
        }, 200

    return {"ok": False, "error": "訂單已取消，請稍後重試"}, 400


def _parse_flexible_date(text: str) -> str | None:
    m = re.search(r"(\d{4})[-/\.]?(\d{1,2})[-/\.]?(\d{1,2})", text)
    if not m:
        return None
    y, mo, d = (int(v) for v in m.groups())
    try:
        return datetime(y, mo, d).strftime("%Y-%m-%d")
    except ValueError:
        return None


def _is_past_date(date_text: str) -> bool:
    try:
        target = datetime.strptime(date_text, "%Y-%m-%d").date()
    except Exception:
        return False
    return target < datetime.now().date()


def _normalize_room_token(text: str) -> str:
    s = (text or "").strip()
    if s.endswith("房"):
        s = s[:-1]
    return s


def _parse_tier(text: str) -> int | None:
    ROOM_TIER_MAP = {
        1: {"內側", "內艙"},
        2: {"海景"},
        3: {"露台", "陽台", "露臺", "陽臺"},
    }
    token = _normalize_room_token(text)
    for tier, synonyms in ROOM_TIER_MAP.items():
        if token in synonyms:
            return tier
    return None


def _normalize_alias(text: str) -> str:
    return (text or "").strip().upper()


def _load_private_people() -> tuple[list, list]:
    data = read_json(PRIVATE_PEOPLE_FILE, {})
    if not isinstance(data, dict):
        return [], []
    people = data.get("people") if isinstance(data.get("people"), list) else []
    emergencies = data.get("emergencies") if isinstance(data.get("emergencies"), list) else []
    return people, emergencies


def _match_alias(token: str, entries: list) -> dict | None:
    needle = _normalize_alias(token)
    for item in entries:
        if not isinstance(item, dict):
            continue
        aliases = item.get("aliases") or []
        if not isinstance(aliases, list):
            continue
        for a in aliases:
            if _normalize_alias(a) == needle:
                return item
    return None


def _fetch_fc_list(access_token: str) -> tuple[list, str | None]:
    url = f"{CRUISE_BACKEND_BASE}/frequent-cruisers-customer"
    r = request_cruise("GET", url, access_token=access_token, headers_type="payment")
    if _handle_unauthorized(r.status_code, "frequent-cruisers", f"status={r.status_code}", notify_mode="action_fail"):
        raise PermissionError("fc unauthorized")
    r.raise_for_status()
    payload = r.json() or {}
    customer_mmid = None
    if isinstance(payload, dict):
        customer_mmid = payload.get("customer_mmid") or payload.get("customerMmid")
        data = payload.get("data")
        if isinstance(data, list):
            fc_list = [x for x in data if isinstance(x, dict)]
            if not customer_mmid:
                for item in fc_list:
                    mmid = item.get("customer_mmid") or item.get("customerMmid")
                    if mmid:
                        customer_mmid = mmid
                        break
            return fc_list, customer_mmid
    if isinstance(payload, list):
        fc_list = [x for x in payload if isinstance(x, dict)]
        if not customer_mmid:
            for item in fc_list:
                mmid = item.get("customer_mmid") or item.get("customerMmid")
                if mmid:
                    customer_mmid = mmid
                    break
        return fc_list, customer_mmid
    return [], customer_mmid


def _fetch_customer_report(access_token: str) -> dict:
    url = f"{CRUISE_BACKEND_BASE}/auth/customer/report"
    r = request_cruise("GET", url, access_token=access_token, headers_type="payment")
    if _handle_unauthorized(r.status_code, "customer-report", f"status={r.status_code}", notify_mode="action_fail"):
        raise PermissionError("customer-report unauthorized")
    r.raise_for_status()
    payload = r.json() or {}
    if isinstance(payload, dict) and isinstance(payload.get("data"), dict):
        return payload.get("data")
    return payload if isinstance(payload, dict) else {}


def _build_customer_points_text(report: dict) -> str:
    if not isinstance(report, dict):
        return "查無積分資料"
    name = report.get("name") or _full_name(report) or _chinese_name(report) or report.get("id")
    return "\n".join([
        f"主乘客: {_fmt_field(name)}",
        f"客房積分: {_fmt_field(report.get('cabin_credits'))}",
        f"獎勵積分: {_fmt_field(report.get('genting_points'))}",
        f"等級積分: {_fmt_field(report.get('tier_points'))}",
    ])


def _to_decimal(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    try:
        text = str(value).strip()
        if not text:
            return None
        return Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _fmt_decimal(value) -> str:
    dec = _to_decimal(value)
    if dec is None:
        return ""
    normalized = dec.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _rwcc_confirmation_text(required_points, total_points) -> str:
    need_text = _fmt_decimal(required_points) or "0"
    total_text = _fmt_decimal(total_points) or "0"
    return (
        f"此行程可用客房積分{need_text}點來抵港務費，目前總共有{total_text}點，是否要用點數?\n"
        "回覆：是 / 否"
    )


def _extract_rwcc_offer(booking_summary: dict) -> dict | None:
    if not isinstance(booking_summary, dict):
        return None
    if (booking_summary.get("port_charge_status") or "").strip().lower() == "paid":
        return None
    port_charge_mode = booking_summary.get("port_charge_mode")
    if not isinstance(port_charge_mode, dict):
        return None
    required_points = _to_decimal(port_charge_mode.get("rwcc_points"))
    if required_points is None or required_points <= 0:
        return None
    port_charge_passengers = port_charge_mode.get("port_charge_passengers")
    if not isinstance(port_charge_passengers, dict):
        return None
    rwcc_passengers = port_charge_passengers.get("rwcc_points")
    if not isinstance(rwcc_passengers, list) or not any(
        isinstance(item, dict) and (_to_decimal(item.get("port_charge")) or Decimal("0")) > 0
        for item in rwcc_passengers
    ):
        return None
    cabin_fare_points = _to_decimal(booking_summary.get("cabin_fare")) or Decimal("0")
    total_required_points = cabin_fare_points + required_points
    return {
        "required_rwcc_points": required_points,
        "cabin_fare_points": cabin_fare_points,
        "total_required_cabin_credits": total_required_points,
    }


def _get_rwcc_confirmation_offer(access_token: str, booking_summary: dict) -> dict | None:
    offer = _extract_rwcc_offer(booking_summary)
    if not offer:
        return None
    try:
        report = _fetch_customer_report(access_token)
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] customer report skipped for rwcc offer: {type(ex).__name__}", flush=True)
        return None

    total_points = _to_decimal(report.get("cabin_credits"))
    total_required_points = offer.get("total_required_cabin_credits") or Decimal("0")
    if total_points is None or total_points <= 0 or total_points < total_required_points:
        return None

    prompt = _rwcc_confirmation_text(offer["required_rwcc_points"], total_points)
    if _summary_has_payable_gratuity(booking_summary):
        modes = booking_summary.get("gratuity_charge_mode") or []
        if isinstance(modes, dict):
            modes = [modes]
        mode = modes[0] if modes and isinstance(modes[0], dict) else {}
        currency = mode.get("payment_gateway_currency_code") or mode.get("currency") or ""
        amount = _summary_gratuity_credit_card_amount(booking_summary)
        prompt = (f"含房費預計共用 {_fmt_decimal(total_required_points)} 點，"
                  f"另需刷卡支付服務費 {currency} {amount:,.2f}。\n" + prompt)
    return {
        "required_rwcc_points": _fmt_decimal(offer.get("required_rwcc_points")),
        "cabin_fare_points": _fmt_decimal(offer.get("cabin_fare_points")),
        "total_required_cabin_credits": _fmt_decimal(total_required_points),
        "available_cabin_credits": _fmt_decimal(total_points),
        "prompt_text": prompt,
    }


def _mutate_rwcc_pending(mutator):
    lock = FileLock(PENDING_RWCC_CONFIRM_LOCK)
    with lock:
        data = read_json(PENDING_RWCC_CONFIRM_FILE, {})
        if not isinstance(data, dict):
            data = {}
        now = int(time.time())
        expired_keys = []
        for key, value in data.items():
            if not isinstance(value, dict):
                expired_keys.append(key)
                continue
            expires_at = int(value.get("expires_at") or 0)
            if expires_at and expires_at <= now:
                expired_keys.append(key)
        for key in expired_keys:
            data.pop(key, None)
        result = mutator(data)
        write_json_atomic(PENDING_RWCC_CONFIRM_FILE, data)
        return result


def _save_rwcc_pending(line_user_id: str, payload: dict) -> None:
    if not line_user_id or not isinstance(payload, dict):
        return

    def _mutator(data: dict):
        data[line_user_id] = payload

    _mutate_rwcc_pending(_mutator)


def _get_rwcc_pending(line_user_id: str) -> dict | None:
    if not line_user_id:
        return None

    def _mutator(data: dict):
        item = data.get(line_user_id)
        return item if isinstance(item, dict) else None

    return _mutate_rwcc_pending(_mutator)


def _pop_rwcc_pending(line_user_id: str, expected: dict) -> dict | None:
    if not line_user_id:
        return None

    def _mutator(data: dict):
        if data.get(line_user_id) != expected:
            return None
        item = data.pop(line_user_id, None)
        return item if isinstance(item, dict) else None

    return _mutate_rwcc_pending(_mutator)


def _clear_rwcc_pending(line_user_id: str) -> None:
    if not line_user_id:
        return

    def _mutator(data: dict):
        data.pop(line_user_id, None)

    _mutate_rwcc_pending(_mutator)


def _match_fc_person(fc_list: list, fc_match: dict) -> dict | None:
    if not isinstance(fc_match, dict):
        return None
    passport = fc_match.get("passport_number")
    given = fc_match.get("given_name")
    surname = fc_match.get("surname")
    chinese = fc_match.get("chinese_name")
    for p in fc_list:
        if passport and p.get("passport_number") == passport:
            return p
    for p in fc_list:
        if chinese and p.get("chinese_name") == chinese:
            return p
        if given and surname and p.get("given_name") == given and p.get("surname") == surname:
            return p
    return None


def _normalize_name_value(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _find_fc_matches(
    fc_list: list,
    token: str,
    hints: dict | None,
) -> tuple[dict | None, str | None]:
    if not isinstance(fc_list, list):
        return None, "無法取得常用旅客清單，請先加入常用旅客或補 private_people.json"
    hints = hints or {}
    token_norm = _normalize_name_value(token)

    chinese = _normalize_name_value(hints.get("chinese_name")) or token_norm
    given = _normalize_name_value(hints.get("first_name"))
    surname = _normalize_name_value(hints.get("last_name"))
    passport = _normalize_name_value(hints.get("passport_number"))
    dob = _normalize_name_value(hints.get("date_of_birth"))

    if token_norm and (" " in token_norm or "-" in token_norm):
        parts = [p for p in re.split(r"[\s]+", token_norm) if p]
        if len(parts) >= 2 and not (given and surname):
            given = given or parts[0]
            surname = surname or parts[-1]

    def match_by(field: str, value: str) -> list:
        if not value:
            return []
        matches = []
        for p in fc_list:
            v = _normalize_name_value(p.get(field))
            if v and v == value:
                matches.append(p)
        return matches

    matches = match_by("chinese_name", chinese)
    if matches:
        if len(matches) > 1:
            return None, "常用旅客比對到多筆結果，請補充更多資訊（護照號碼或生日）"
        return matches[0], None

    if given and surname:
        matches = [
            p for p in fc_list
            if _normalize_name_value(p.get("given_name")) == given
            and _normalize_name_value(p.get("surname")) == surname
        ]
        if matches:
            if len(matches) > 1:
                return None, "常用旅客比對到多筆結果，請補充更多資訊（護照號碼或生日）"
            return matches[0], None

    matches = match_by("passport_number", passport)
    if matches:
        if len(matches) > 1:
            return None, "常用旅客比對到多筆結果，請補充更多資訊（護照號碼或生日）"
        return matches[0], None

    matches = match_by("date_of_birth", dob)
    if matches:
        if len(matches) > 1:
            return None, "常用旅客比對到多筆結果，請補充更多資訊（護照號碼或生日）"
        return matches[0], None

    return None, f"找不到{token}的親友資料，請確認官網親友名單；若使用別名再補 private_people.json alias/hints"
def _merge_dict(base: dict, override: dict) -> dict:
    merged = dict(base or {})
    for k, v in (override or {}).items():
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        merged[k] = v
    return merged


def _map_fc_to_passenger(fc: dict) -> dict:
    if not isinstance(fc, dict):
        return {}
    return {
        "first_name": fc.get("given_name") or "",
        "last_name": fc.get("surname") or "",
        "chinese_name": fc.get("chinese_name") or "",
        "date_of_birth": fc.get("date_of_birth") or "",
        "gender": fc.get("gender") or "",
        "nationality": fc.get("nationality") or "",
        "passport_issuance_country": fc.get("passport_issuance_country") or "",
        "passport_number": fc.get("passport_number") or "",
        "passport_issuance_date": fc.get("passport_issuance_date") or "",
        "passport_expiry_date": fc.get("passport_expiry_date") or "",
    }


def _private_entry_passenger_parts(entry: dict | None) -> tuple[dict, dict]:
    passenger = entry.get("passenger") if isinstance(entry, dict) and isinstance(entry.get("passenger"), dict) else {}
    overrides = (
        entry.get("passenger_overrides")
        if isinstance(entry, dict) and isinstance(entry.get("passenger_overrides"), dict)
        else {}
    )
    return passenger, overrides


def _resolve_fc_passenger_from_list(
    fc_list: list,
    token: str,
    entry: dict | None = None,
) -> tuple[dict | None, int | None, str | None]:
    passenger, overrides = _private_entry_passenger_parts(entry)
    hints = dict(passenger) if passenger else {}
    if overrides:
        hints = _merge_dict(hints, overrides)

    fc_person, err = _find_fc_matches(fc_list, token, hints)
    if err:
        return None, None, err

    fc_id_raw = fc_person.get("id")
    try:
        fc_id = int(fc_id_raw)
    except Exception:
        fc_id = None
    if not fc_id:
        return None, None, f"找不到{token}的親友資料，請確認官網親友名單；若使用別名再補 private_people.json alias/hints"

    base = _map_fc_to_passenger(fc_person)
    if overrides:
        base = _merge_dict(base, overrides)
    return base, fc_id, None


def _finalize_passenger_fields(
    base: dict,
    label: str,
    *,
    is_main: bool,
    is_member: bool,
    require_phone: bool = False,
) -> tuple[dict | None, str | None]:
    base = dict(base or {})
    base["gender"] = _normalize_gender(base.get("gender"))
    if base.get("phone_number"):
        base["phone_number"] = _normalize_phone_digits(base.get("phone_number"))
    nat = base.get("nationality")
    if not base.get("passport_issuance_country"):
        if nat:
            base["passport_issuance_country"] = nat
        else:
            return None, f"{label}缺少 passport_issuance_country"
    if not base.get("nationality"):
        base["nationality"] = "TW"
    if base.get("email"):
        base["re-email"] = base.get("email")
    if is_main and require_phone and not base.get("phone_number"):
        return None, "主乘客缺少 phone_number，請到 SDC 常用旅客資料補齊再試"

    missing = _require_fields(
        base,
        label,
        require_contact=is_main,
        require_passport=is_member or is_main,
    )
    if missing:
        return None, "缺少必填欄位：" + ", ".join(missing)
    return base, None


def _normalize_gender(value: str) -> str:
    if not isinstance(value, str):
        return value
    v = value.strip().lower()
    if v in ("m", "male"):
        return "male"
    if v in ("f", "female"):
        return "female"
    return value


def _normalize_phone_digits(value: str) -> str:
    if not isinstance(value, str):
        return value
    return re.sub(r"[^\d]", "", value)


def _normalize_iso31661_alpha2(value: str | None, lower: bool = True) -> str | None:
    if not isinstance(value, str):
        return None
    v = value.strip()
    if not re.match(r"^[A-Za-z]{2}$", v):
        return None
    return v.lower() if lower else v.upper()


def _mask_id(value: str | int | None, keep: int = 5) -> str:
    if value is None:
        return ""
    s = str(value)
    if len(s) <= keep:
        return s
    return s[:keep] + "***"


def _looks_like_mmid(value: str | None) -> bool:
    if not isinstance(value, str):
        return False
    return re.fullmatch(r"\d+", value.strip()) is not None


def set_current_user_mmid(mmid: str) -> None:
    if not isinstance(mmid, str) or not mmid.strip().isdigit():
        return
    _latest_tokens["user_mmid"] = mmid.strip()
    write_json(TOKENS_CACHE_FILE, _latest_tokens)


def _validate_mmid(
    access_token: str,
    booking_id: int,
    record_updated_time: str,
    mmid_list: list[str] | None = None,
    fc_ids: list[int] | None = None,
) -> tuple[bool, dict | str]:
    if (not mmid_list and not fc_ids) or (mmid_list and fc_ids):
        return False, "validate-mmid 參數錯誤：請提供 mmid 或 fc_ids"
    url = f"{CRUISE_BACKEND_BASE}/customers/v2/validate-mmid"
    payload = {
        "mmid": [m for m in (mmid_list or []) if m],
        "fc_ids": [i for i in (fc_ids or []) if i],
        "id": booking_id,
        "recordUpdatedTime": record_updated_time,
    }
    r = request_cruise("POST", url, access_token=access_token, headers_type="payment", json=payload)
    if _handle_unauthorized(r.status_code, "validate-mmid", f"status={r.status_code}", notify_mode="action_fail"):
        return False, _unauthorized_error("validate-mmid")
    if r.status_code >= 400:
        return False, f"validate-mmid failed ({r.status_code})"
    data = r.json() or {}
    if isinstance(data, dict) and (data.get("status_code") or data.get("messages")):
        msg = data.get("messages") or data.get("message") or "validate-mmid failed"
        return False, msg
    return True, data if isinstance(data, dict) else {}


def _require_fields(
    passenger: dict,
    label: str,
    require_contact: bool = True,
    require_passport: bool = True,
) -> list:
    required = [
        "first_name",
        "last_name",
        "date_of_birth",
        "gender",
        "nationality",
    ]
    if require_passport:
        required += [
            "passport_issuance_country",
            "passport_number",
            "passport_issuance_date",
            "passport_expiry_date",
        ]
    if require_contact:
        required += [
            "email",
            "re-email",
            "phone_country_code",
            "phone_number",
        ]
    missing = []
    for key in required:
        v = passenger.get(key)
        if not v or (isinstance(v, str) and not v.strip()):
            missing.append(f"{label}:{key}")
    return missing


def _require_emergency_fields(emergency: dict) -> list:
    required = [
        "given_name",
        "surname",
        "relationship_type",
        "phone_country_code",
        "phone_country_code_number",
        "phone_number",
        "email",
    ]
    missing = []
    for key in required:
        v = emergency.get(key)
        if not v or (isinstance(v, str) and not v.strip()):
            missing.append(f"緊急聯絡人:{key}")
    return missing


def _resolve_allotment(access_token: str, date: str, tier: int, pax: int) -> tuple[dict | None, str | None]:
    itinerary_name = fetch_itinerary(access_token, date)
    if not itinerary_name:
        return None, "該日期沒有探索星號航程"
    port_info = fetch_port(access_token, date)
    if not port_info or port_info.get("departure_port") is None:
        return None, "查無可用出發港口"

    params = {
        "itinerary_name": itinerary_name,
        "departure_date": date,
        "departure_port": str(port_info.get("departure_port")),
        "pax": str(pax),
        "lang": "hant",
    }
    try:
        r = request_cruise(
            "GET",
            f"{CRUISE_BACKEND_BASE}/customers/cabin-allotment",
            access_token=access_token,
            headers_type="payment",
            params=params,
        )
    except Exception:
        return None, "查詢房型失敗，請稍後再試"
    if _handle_unauthorized(r.status_code, "cabin-allotment", f"status={r.status_code}", notify_mode="action_fail"):
        return None, _unauthorized_error("cabin-allotment")
    try:
        r.raise_for_status()
    except Exception:
        return None, "查詢房型失敗，請稍後再試"
    data = r.json() or {}
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        items = []

    tier_keywords = {
        3: ["balcony", "terrace", "balcony cabin", "露台", "陽台"],
        2: ["oceanview", "ocean view", "海景"],
        1: ["interior", "內側", "內艙"],
    }
    keywords = tier_keywords.get(tier, [])

    def pick_item():
        for it in items:
            name = (it.get("cabin_name") or it.get("cabin_category_name") or "").lower()
            for kw in keywords:
                if kw.lower() in name:
                    return it
        return None

    picked = pick_item()
    if not picked:
        TIER_LABEL = {1: "內側", 2: "海景", 3: "露台"}
        label = TIER_LABEL.get(tier, "指定")
        return None, f"沒有{label}房"

    try:
        print(f"[{ts()}] [CRUISE] allotment picked keys: {list(picked.keys())}", flush=True)
        picked_head = json.dumps(picked, ensure_ascii=False)[:800]
        print(f"[{ts()}] [CRUISE] allotment picked head: {picked_head}", flush=True)
        data_head = json.dumps(data, ensure_ascii=False)[:800] if isinstance(data, dict) else ""
        if data_head:
            print(f"[{ts()}] [CRUISE] allotment data head: {data_head}", flush=True)
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] allotment debug log failed:", repr(ex), flush=True)

    result = {
        "cabin_allotment_id": picked.get("cabin_allotment_id") or picked.get("id"),
        "itinerary_id": (data.get("itinerary_id") or data.get("itineraryId")) if isinstance(data, dict) else None,
        "non_member_surcharge_id": (data.get("non_member_surcharge_id") or data.get("nonMemberSurchargeId")) if isinstance(data, dict) else None,
        "gratuity_charge_id": (data.get("gratuity_charge_id") or data.get("gratuityChargeId")) if isinstance(data, dict) else None,
        "record_updated_time": picked.get("recordUpdatedTime") or picked.get("record_updated_time") or data.get("recordUpdatedTime"),
        "itinerary_name": itinerary_name,
        "port_name": port_info.get("port_name") or "",
    }
    if not result["itinerary_id"]:
        result["itinerary_id"] = picked.get("itinerary_id") or picked.get("itineraryId")
    if not result["non_member_surcharge_id"]:
        result["non_member_surcharge_id"] = picked.get("non_member_surcharge_id") or picked.get("nonMemberSurchargeId")
    if not result["gratuity_charge_id"]:
        result["gratuity_charge_id"] = picked.get("gratuity_charge_id") or picked.get("gratuityChargeId")
    missing = []
    if not result["cabin_allotment_id"]:
        missing.append("cabin_allotment_id")
    if not result["itinerary_id"]:
        missing.append("itinerary_id")
    if missing:
        return None, f"無法取得訂房參數，缺少：{', '.join(missing)}"
    return result, None


def _build_booking_payload(
    numeric_id: int,
    cabin_allotment_id: int,
    customer_pax: int,
    record_updated_time: str,
    main_passenger: dict,
    passengers: list,
    emergency_contact: dict,
) -> dict:
    passenger_list = []
    for idx, p in enumerate(passengers or []):
        if not isinstance(p, dict):
            continue
        item = dict(p)
        # 官網 passenger_list 的 pax_number：主乘客=1；同行從 2 開始。
        if not item.get("pax_number"):
            item["pax_number"] = idx + 2

        # 官網會送出 phone_country_code（ISO3166-1 alpha2，小寫），即使沒有 phone_number。
        cc = _normalize_iso31661_alpha2(item.get("phone_country_code"), lower=True)
        if not cc:
            cc_guess = (
                (main_passenger or {}).get("phone_country_code")
                or (main_passenger or {}).get("nationality")
                or item.get("nationality")
                or "TW"
            )
            cc = _normalize_iso31661_alpha2(cc_guess, lower=True) or "tw"
        item["phone_country_code"] = cc
        passenger_list.append(item)
    return {
        "id": numeric_id,
        "cabin_allotment_id": cabin_allotment_id,
        "customer_pax": customer_pax,
        "recordUpdatedTime": record_updated_time,
        "email": main_passenger.get("email"),
        "given_name": main_passenger.get("first_name"),
        "surname": main_passenger.get("last_name"),
        "emergency_contact": emergency_contact,
        "main_passenger": main_passenger,
        "passenger_list": passenger_list,
    }


def _format_passenger_details(passenger: dict) -> str:
    return "\n".join([
        f"中文名：{passenger.get('chinese_name') or ''}",
        f"English：{passenger.get('first_name')} {passenger.get('last_name')}",
        f"護照：{passenger.get('passport_number')} / {passenger.get('passport_issuance_date')} / {passenger.get('passport_expiry_date')}",
        f"發照地：{passenger.get('passport_issuance_country')}",
        f"生日：{passenger.get('date_of_birth')}  性別：{passenger.get('gender')}",
        f"Email：{passenger.get('email')} / {passenger.get('re-email')}",
        f"電話：{passenger.get('phone_country_code')} {passenger.get('phone_number')}",
    ])


def _format_emergency_details(emergency: dict) -> str:
    return "\n".join([
        f"中文名：{emergency.get('chinese_name') or ''}",
        f"English：{emergency.get('given_name')} {emergency.get('surname')}",
        f"關係：{emergency.get('relationship_type')}",
        f"電話：{emergency.get('phone_country_code')} +{emergency.get('phone_country_code_number')} {emergency.get('phone_number')}",
        f"Email：{emergency.get('email')}",
    ])


def _split_line_messages(text: str, limit: int = 1800) -> list[str]:
    if len(text) <= limit:
        return [text]
    parts = []
    buf = []
    count = 0
    for line in text.splitlines():
        if count + len(line) + 1 > limit and buf:
            parts.append("\n".join(buf))
            buf = [line]
            count = len(line) + 1
        else:
            buf.append(line)
            count += len(line) + 1
    if buf:
        parts.append("\n".join(buf))
    return parts


def reply_long_message(
    api,
    text: str,
    reply_token: str | None = None,
    line_user_id: str | None = None,
    limit: int = 1800,
) -> bool:
    if not text:
        return False
    chunks = _split_line_messages(text, limit=limit)
    messages = [TextSendMessage(text=c) for c in chunks]
    try:
        if reply_token:
            api.reply_message(reply_token, messages[:5])
            remaining = messages[5:]
        else:
            remaining = messages
        if remaining and line_user_id:
            for i in range(0, len(remaining), 5):
                api.push_message(line_user_id, remaining[i:i+5])
        elif remaining:
            print(f"[{ts()}] [LINE] reply_long_message dropped {len(remaining)} messages (no user id)", flush=True)
        return True
    except Exception as e:
        print(f"[{ts()}] [LINE] reply_long_message failed: {e}", flush=True)
        return False


def _prepare_passengers_from_private(names: list[str]) -> tuple[dict | None, list | None, dict | None, list]:
    people, emergencies = _load_private_people()
    errors = []
    access_token = get_latest_access_token()
    login_customer_id = (_latest_tokens or {}).get("customer_id") or (_latest_tokens or {}).get("user_mmid")
    fc_list = None
    fc_list_error = None

    def get_fc_list() -> list | None:
        nonlocal fc_list, fc_list_error
        if fc_list is not None:
            return fc_list
        if fc_list_error is not None:
            return None
        if not access_token:
            fc_list_error = "尚未登入/未同步 token，無法取得常用旅客清單"
            errors.append(fc_list_error)
            return None
        try:
            fc_list, _ = _fetch_fc_list(access_token)
        except PermissionError:
            fc_list_error = _unauthorized_error("frequent-cruisers")
            errors.append(fc_list_error)
            return None
        except Exception as ex:
            fc_list_error = f"無法取得常用旅客清單：{type(ex).__name__}"
            errors.append(fc_list_error)
            return None
        return fc_list

    def _build_private_passenger(token: str, label: str, is_main: bool) -> dict | None:
        entry = _match_alias(token, people)
        if is_main:
            if not entry:
                errors.append(f"找不到{label}資料：{label}({token})")
                return None
            is_member = bool(entry.get("is_member"))
            mmid = entry.get("mmid")
            if not is_member or not isinstance(mmid, str) or not mmid.strip():
                errors.append("主乘客必須在 private_people.json 設定 is_member=true 並填 mmid")
                return None
            if login_customer_id and str(mmid).strip() != str(login_customer_id).strip():
                errors.append(
                    f"主乘客帳號不合：當前登入 customer_id={login_customer_id} ，主乘客 mmid={mmid} 。請切換登入主乘客帳號後再試"
                )
                return None
            passenger, overrides = _private_entry_passenger_parts(entry)
            base = _merge_dict(passenger, overrides)
        else:
            is_member = bool(entry and entry.get("is_member"))
            if is_member:
                mmid = entry.get("mmid")
                if not isinstance(mmid, str) or not mmid.strip():
                    errors.append("會員乘客缺少 mmid，請在 private_people.json 補齊")
                    return None
                passenger, overrides = _private_entry_passenger_parts(entry)
                base = _merge_dict(passenger, overrides)
            else:
                fc_list_local = get_fc_list()
                if fc_list_local is None:
                    return None
                base, fc_id, err = _resolve_fc_passenger_from_list(fc_list_local, token, entry)
                if err:
                    errors.append(err)
                    return None
                base["type"] = "frequent_cruiser"
                base["fc_id"] = fc_id

        base, err = _finalize_passenger_fields(
            base,
            label,
            is_main=is_main,
            is_member=is_member,
        )
        if err:
            errors.append(err)
            return None
        return base

    main = _build_private_passenger(names[0], "主乘客", True)
    companions = []
    for idx, token in enumerate(names[1:-1], 1):
        p = _build_private_passenger(token, f"同行{idx}", False)
        if p:
            companions.append(p)

    emergency_entry = _match_alias(names[-1], emergencies)
    emergency = None
    if not emergency_entry:
        errors.append(f"找不到緊急聯絡人：{names[-1]}")
    else:
        emergency = emergency_entry.get("emergency_contact") if isinstance(emergency_entry.get("emergency_contact"), dict) else {}
        missing_emg = _require_emergency_fields(emergency)
        if missing_emg:
            errors.append("緊急聯絡人缺欄：" + ", ".join(missing_emg))

    return main, companions, emergency, errors


def _send_cruise_booking_reply(flow_result: dict, line_user_id: str, reply_token: str | None = None) -> bool:
    """Helper to send cruise booking results via Line."""
    if not flow_result or not flow_result.get("ok"):
        return False

    summary = flow_result.get("summary_text") or ""
    if not summary:
        return False

    return reply_long_message(
        cruise_line_bot_api,
        summary,
        reply_token=reply_token,
        line_user_id=line_user_id,
    )


def process_cruise_text_command(
    text: str,
    line_user_id: str,
    reply_token: str | None = None,
    reply: bool = False,
    dry_run: bool = False,
    source_type: str = "webhook",
) -> dict:
    result = {
        "ok": False,
        "input": {"text": text, "line_user_id": line_user_id},
        "parsed": {},
        "actions": {
            "booking": {"attempted": False},
            "paylink": {"attempted": False},
        },
        "errors": [],
    }

    raw_text = (text or "").strip()
    if not raw_text:
        result["errors"].append("missing text")
        return result
    if not raw_text.startswith(("訂房", "订房")):
        result["errors"].append("unsupported command")
        return result

    json_mode = raw_text.startswith(("訂房 {", "订房 {"))
    if json_mode:
        payload_text = raw_text[2:].strip()
        if not payload_text:
            result["errors"].append("missing JSON payload")
            result["error_type"] = "parse_error"
            return result
        try:
            payload = json.loads(payload_text)
        except Exception:
            result["errors"].append("invalid JSON payload")
            result["error_type"] = "parse_error"
            return result
        result["parsed"] = {"send_flag": True}
        if dry_run:
            result["actions"]["booking"] = {"attempted": False, "booking_request": payload}
            result["actions"]["paylink"] = {"attempted": False, "paylink_record": {"ttl_seconds": payload.get("ttl_seconds")}} # Added ttl_seconds here
            result["ok"] = True
            return result

        trace_id = _make_trace_id()
        flow_result, status = _book_and_paylink_flow(payload, _get_base_url(), trace_id)
        result["actions"]["booking"]["attempted"] = True
        result["actions"]["paylink"]["attempted"] = True
        if status != 200 or not flow_result.get("ok"):
            result["errors"].append(flow_result.get("error") or "booking failed")
            if CRUISE_RELOGIN_NEEDED:
                result["relogin_required"] = True
                result["error_type"] = "relogin_required"
            elif status >= 500:
                result["error_type"] = "upstream_error"
            else:
                result["error_type"] = "parse_error"
            return result
        result["ok"] = True
        result["actions"]["paylink"].update({
            "pay_url": flow_result.get("pay_url"),
            "expires_at": flow_result.get("expires_at"),
            "summary_text": flow_result.get("summary_text"),
        })

        if reply or reply_token:
            if _send_cruise_booking_reply(flow_result, line_user_id, reply_token):
                result["sent_to"] = line_user_id
        return result

    parts = raw_text.split()
    if len(parts) < 5:
        result["errors"].append(
            "格式錯誤，請用：\n"
            "訂房 <日期> <房型> <主乘客> [同行乘客...] <緊急聯絡人>\n"
            "緊急聯絡人 / 親友名單\n"
            "日期支援：2026-02-22 / 2026/2/22 / 2026.02.22 / 20260222\n"
            "房型：內側 / 海景 / 露台 / 陽台（露台=陽台）"
        )
        result["error_type"] = "parse_error"
        return result
    date_text = _parse_flexible_date(parts[1])
    tier = _parse_tier(parts[2])
    names = parts[3:]
    result["parsed"] = {
        "date": date_text,
        "cabin_type": parts[2],
        "passengers": names,
        "main_passenger": names[0] if names else None,
        "emergency_contact": names[-1] if names else None,
        "send_flag": True,
    }
    if not date_text:
        result["errors"].append("日期格式錯誤")
        result["error_type"] = "parse_error"
        return result
    if not tier:
        result["errors"].append("invalid cabin type")
        result["error_type"] = "parse_error"
        return result
    if len(names) < 2:
        result["errors"].append(
            "格式錯誤，請用：\n"
            "訂房 <日期> <房型> <主乘客> [同行乘客...] <緊急聯絡人>\n"
            "日期支援：2026-02-22 / 2026/2/22 / 2026.02.22 / 20260222\n"
            "房型：內側 / 海景 / 露台 / 陽台（露台=陽台）"
        )
        result["error_type"] = "parse_error"
        return result

    if dry_run:
        main, companions, emergency, errors = _prepare_passengers_from_private(names)
        if errors:
            result["errors"].extend(errors)
        booking_request = {
            "customer_pax": max(len(names) - 1, 0),
            "recordUpdatedTime": None,
            "main_passenger": main,
            "passenger_list": companions or [],
            "emergency_contact": emergency,
        }
        result["actions"]["booking"] = {"attempted": False, "booking_request": booking_request}
        result["actions"]["paylink"] = {"attempted": False, "paylink_record": {"ttl_seconds": 300}}
        result["ok"] = not result["errors"]
        if result["errors"]:
            result["error_type"] = "parse_error"
        return result

    people_list, _ = _load_private_people()
    selected_main = _match_alias(names[0], people_list)
    if not selected_main:
        result["errors"].append(f"main passenger not found: {names[0]}")
        result["error_type"] = "parse_error"
        return result
    current_user = _latest_tokens.get("user_mmid")
    if not _looks_like_mmid(current_user):
        current_user = None
    main_is_member = bool(selected_main.get("is_member"))
    main_mmid = selected_main.get("mmid")

    trace_id = _make_trace_id()
    flow_result, status = _book_and_paylink_with_people(
        date=date_text,
        tier=tier,
        names=names,
        ttl_seconds=300,
        trace_id=trace_id,
    )
    result["actions"]["booking"]["attempted"] = True
    result["actions"]["paylink"]["attempted"] = True
    if status != 200 or not flow_result.get("ok"):
        result["errors"].append(flow_result.get("error") or "booking failed")
        if CRUISE_RELOGIN_NEEDED:
            result["relogin_required"] = True
            result["error_type"] = "relogin_required"
        elif status >= 500:
            result["error_type"] = "upstream_error"
        else:
            result["error_type"] = "parse_error"
        return result
    result["ok"] = True
    if flow_result.get("confirmation_required"):
        expires_at = int(time.time()) + PENDING_RWCC_CONFIRM_TTL_SECONDS
        _save_rwcc_pending(line_user_id, {
            "booking_id": flow_result.get("booking_id"),
            "recordUpdatedTime": flow_result.get("recordUpdatedTime"),
            "required_rwcc_points": flow_result.get("required_rwcc_points"),
            "available_cabin_credits": flow_result.get("available_cabin_credits"),
            "total_required_cabin_credits": flow_result.get("total_required_cabin_credits"),
            "ttl_seconds": flow_result.get("ttl_seconds") or 300,
            "created_at": int(time.time()),
            "expires_at": expires_at,
        })
        result["confirmation_required"] = True
        result["confirmation_text"] = flow_result.get("confirmation_text") or flow_result.get("summary_text")
        result["actions"]["paylink"]["attempted"] = False
        result["actions"]["booking"]["pending_rwcc_confirmation"] = True
        result["actions"]["booking"]["booking_id"] = flow_result.get("booking_id")
        result["actions"]["booking"]["expires_at"] = expires_at
    else:
        result["actions"]["paylink"].update({
            "pay_url": flow_result.get("pay_url"),
            "expires_at": flow_result.get("expires_at"),
            "summary_text": flow_result.get("summary_text"),
        })

    if CRUISE_RELOGIN_NEEDED:
        result["relogin_required"] = True

    if reply or reply_token:
        if _send_cruise_booking_reply(flow_result, line_user_id, reply_token):
            result["sent_to"] = line_user_id
    return result

def _resolve_passengers_and_emergency(
    access_token: str,
    numeric_id: int,
    record_updated_time: str,
    names: list[str],
    require_phone: bool = False,
) -> tuple[dict | None, list | None, dict | None, str | None]:
    people, emergencies = _load_private_people()

    booking_summary = fetch_booking_summary(access_token, numeric_id) or {}
    latest_record_updated_time = _extract_record_updated_time(booking_summary, record_updated_time)
    if not latest_record_updated_time:
        return None, None, None, "無法取得 recordUpdatedTime，請重試"

    login_customer_id = (_latest_tokens or {}).get("customer_id") or (_latest_tokens or {}).get("user_mmid")
    if not login_customer_id:
        return None, None, None, "尚未登入/未同步 token"

    fc_list = None

    def get_fc_list():
        nonlocal fc_list
        if fc_list is None:
            fc_list, _ = _fetch_fc_list(access_token)
        return fc_list

    def merge_validate_fields(base: dict, result: dict):
        if not isinstance(result, dict):
            return base
        if not base.get("date_of_birth") and result.get("dob"):
            base["date_of_birth"] = result.get("dob")
        if not base.get("gender") and result.get("gender"):
            base["gender"] = result.get("gender")
        if not base.get("email") and result.get("email"):
            base["email"] = result.get("email")
        if not base.get("phone_number") and result.get("phone_number"):
            base["phone_number"] = result.get("phone_number")
        return base

    main_token = names[0]
    companion_tokens = names[1:-1]
    emergency_token = names[-1]

    def _build_resolved_passenger(token: str, label: str, is_main: bool) -> tuple[dict | None, str | None]:
        entry = _match_alias(token, people)
        if is_main:
            if not entry:
                return None, f"找不到{label}資料，請在 private_people.json 補 alias"
            is_member = bool(entry.get("is_member"))
            mmid = entry.get("mmid") if isinstance(entry, dict) else None
            if is_member and isinstance(mmid, str) and mmid.strip():
                if str(mmid).strip() == str(login_customer_id).strip():
                    passenger, overrides = _private_entry_passenger_parts(entry)
                    base = _merge_dict(passenger, overrides)
                else:
                    return None, (
                        f"主乘客帳號不合：當前登入 customer_id={login_customer_id} ，主乘客 mmid={mmid} 。"
                        "請切換登入主乘客帳號後再試"
                    )
            else:
                return None, "主乘客必須在 private_people.json 設定 is_member=true 並填 mmid (用於登入者比對)"
        else:
            is_member = bool(entry and entry.get("is_member"))
            if is_member:
                mmid = entry.get("mmid")
                if not isinstance(mmid, str) or not mmid.strip():
                    return None, "會員乘客缺少 mmid，請在 private_people.json 補齊"

                passenger, overrides = _private_entry_passenger_parts(entry)
                base = _merge_dict(passenger, overrides)
                ok, result = _validate_mmid(
                    access_token,
                    numeric_id,
                    latest_record_updated_time,
                    mmid_list=[mmid],
                    fc_ids=[],
                )
                if not ok:
                    return None, f"會員驗證失敗：mmid={mmid} {result}"
                base = merge_validate_fields(base, result if isinstance(result, dict) else {})
            else:
                try:
                    fc_list_local = get_fc_list()
                except PermissionError:
                    return None, _unauthorized_error("frequent-cruisers")

                base, fc_id, err = _resolve_fc_passenger_from_list(fc_list_local, token, entry)
                if err:
                    return None, err
                base["type"] = "frequent_cruiser"
                base["fc_id"] = fc_id

                ok, result = _validate_mmid(
                    access_token,
                    numeric_id,
                    latest_record_updated_time,
                    mmid_list=[],
                    fc_ids=[fc_id],
                )
                if not ok:
                    return None, f"常用旅客驗證失敗：{result}"
                base = merge_validate_fields(base, result if isinstance(result, dict) else {})
        base, err = _finalize_passenger_fields(
            base,
            label,
            is_main=is_main,
            is_member=is_member,
            require_phone=require_phone,
        )
        if err:
            return None, err
        return base, None

    main_passenger, err = _build_resolved_passenger(main_token, "主乘客", True)
    if err:
        return None, None, None, err

    companions = []
    for idx, token in enumerate(companion_tokens, 1):
        passenger, err = _build_resolved_passenger(token, f"同行{idx}", False)
        if err:
            return None, None, None, err
        companions.append(passenger)

    emergency_entry = _match_alias(emergency_token, emergencies)
    if not emergency_entry:
        return None, None, None, f"找不到緊急聯絡人：{emergency_token}"
    emergency = emergency_entry.get("emergency_contact") if isinstance(emergency_entry.get("emergency_contact"), dict) else {}
    missing_emg = _require_emergency_fields(emergency)
    if missing_emg:
        return None, None, None, "緊急聯絡人缺欄：" + ", ".join(missing_emg)

    return main_passenger, companions, emergency, None


def _book_and_paylink_with_people(
    date: str,
    tier: int,
    names: list[str],
    ttl_seconds: int,
    trace_id: str,
) -> tuple[dict, int]:
    access_token = get_latest_access_token()
    if not access_token:
        return {"ok": False, "error": "請先手動登入一次讓 Token Sync 回灌"}, 401

    pax = max(len(names) - 1, 0)
    allotment, err = _resolve_allotment(access_token, date, tier, pax)
    if err:
        return {"ok": False, "error": err}, 400

    cabin_allotment_id = int(allotment.get("cabin_allotment_id") or 0)
    itinerary_id = int(allotment.get("itinerary_id") or 0)
    non_member_surcharge_id = allotment.get("non_member_surcharge_id")
    gratuity_charge_id = allotment.get("gratuity_charge_id")
    try:
        non_member_surcharge_id = int(non_member_surcharge_id)
    except Exception:
        non_member_surcharge_id = None
    if non_member_surcharge_id is not None and non_member_surcharge_id <= 0:
        non_member_surcharge_id = None
    try:
        gratuity_charge_id = int(gratuity_charge_id)
    except Exception:
        gratuity_charge_id = None
    if gratuity_charge_id is not None and gratuity_charge_id <= 0:
        gratuity_charge_id = None
    record_updated_time = _ensure_record_updated_time(None)

    draft_payload = {
        "cabin_allotment_id": cabin_allotment_id,
        "customer_pax": pax,
        "gratuity_charge_id": gratuity_charge_id,
        "itinerary_id": itinerary_id,
        "record_updated_time": record_updated_time,
    }
    if non_member_surcharge_id is not None:
        draft_payload["non_member_surcharge_id"] = non_member_surcharge_id

    headers = _cruise_payment_headers(access_token)
    draft_url = f"{CRUISE_BACKEND_BASE}/customers/v2/booking/draft"
    try:
        r = request_cruise("POST", draft_url, headers=headers, json=draft_payload)
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] trace={trace_id} draft error={type(ex).__name__}", flush=True)
        return {"ok": False, "error": "建立草稿失敗，請稍後重試"}, 502
    if _handle_unauthorized(r.status_code, "draft", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
        _log_backend_response(trace_id, "draft", r)
        return {"ok": False, "error": _unauthorized_error("draft")}, 401
    if r.status_code >= 400:
        _log_backend_response(trace_id, "draft", r)
        body_head = ""
        try:
            body_head = (r.text or "")[:300]
        except Exception:
            body_head = ""
        return {
            "ok": False,
            "error": "後端建立草稿失敗，請稍後重試",
            "debug": {"status": r.status_code, "body_head": body_head}
        }, 502

    draft_data = _parse_json_response(r) or {}
    booking_id = draft_data.get("booking_id")
    if not booking_id:
        return {"ok": False, "error": "後端回傳缺少 booking_id"}, 502

    check_url = f"{CRUISE_BACKEND_BASE}/booking/check-status/{booking_id}"
    r = request_cruise("GET", check_url, headers=headers)
    if _handle_unauthorized(r.status_code, "check-status", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
        _log_backend_response(trace_id, "check-status", r)
        return {"ok": False, "error": _unauthorized_error("check-status")}, 401
    r.raise_for_status()
    check_data = _parse_json_response(r) or {}
    numeric_id = check_data.get("id") or check_data.get("booking_id")
    try:
        numeric_id = int(numeric_id)
    except Exception:
        numeric_id = 0
    if numeric_id <= 0:
        return {"ok": False, "error": "無法取得 numeric_id"}, 502

    booking_url = f"{CRUISE_BACKEND_BASE}/booking/{numeric_id}"
    r = request_cruise("GET", booking_url, headers=headers)
    if _handle_unauthorized(r.status_code, "booking", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
        _log_backend_response(trace_id, "booking", r)
        return {"ok": False, "error": _unauthorized_error("booking")}, 401
    r.raise_for_status()
    booking_payload = _parse_json_response(r) or {}
    if isinstance(booking_payload, dict) and isinstance(booking_payload.get("data"), dict):
        booking_summary = booking_payload.get("data")
    else:
        booking_summary = booking_payload if isinstance(booking_payload, dict) else {}
    if not isinstance(booking_summary, dict):
        return {"ok": False, "error": "訂單資料格式錯誤"}, 502

    latest_record_updated_time = _extract_record_updated_time(booking_summary, record_updated_time)
    if not latest_record_updated_time:
        r = request_cruise("GET", booking_url, headers=headers)
        if _handle_unauthorized(r.status_code, "booking-refresh", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
            _log_backend_response(trace_id, "booking-refresh", r)
            return {"ok": False, "error": _unauthorized_error("booking-refresh")}, 401
        r.raise_for_status()
        booking_payload = _parse_json_response(r) or {}
        if isinstance(booking_payload, dict) and isinstance(booking_payload.get("data"), dict):
            booking_summary = booking_payload.get("data")
        else:
            booking_summary = booking_payload if isinstance(booking_payload, dict) else {}
        latest_record_updated_time = _extract_record_updated_time(booking_summary, None)
        if not latest_record_updated_time:
            return {"ok": False, "error": "無法取得 recordUpdatedTime，請重試"}, 400

    require_phone = non_member_surcharge_id is not None
    main_passenger, companions, emergency, err = _resolve_passengers_and_emergency(
        access_token, numeric_id, latest_record_updated_time, names, require_phone=require_phone
    )
    if err:
        return {"ok": False, "error": err}, 400

    booking_payload = _build_booking_payload(
        numeric_id=numeric_id,
        cabin_allotment_id=cabin_allotment_id,
        customer_pax=pax,
        record_updated_time=latest_record_updated_time,
        main_passenger=main_passenger,
        passengers=companions,
        emergency_contact=emergency,
    )

    update_url = f"{CRUISE_BACKEND_BASE}/customers/v2/booking"
    r = request_cruise("POST", update_url, headers=headers, json=booking_payload)
    if _handle_unauthorized(r.status_code, "booking-update", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
        _log_backend_response(trace_id, "booking-update", r)
        return {"ok": False, "error": _unauthorized_error("booking-update")}, 401
    if r.status_code >= 400:
        _log_backend_response(trace_id, "booking-update", r)
        return {"ok": False, "error": "更新乘客資料失敗"}, 502

    r = request_cruise("GET", booking_url, headers=headers)
    if _handle_unauthorized(r.status_code, "booking-refresh", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
        _log_backend_response(trace_id, "booking-refresh", r)
        return {"ok": False, "error": _unauthorized_error("booking-refresh")}, 401
    r.raise_for_status()
    booking_payload = _parse_json_response(r) or {}
    if isinstance(booking_payload, dict) and isinstance(booking_payload.get("data"), dict):
        booking_summary = booking_payload.get("data")
    else:
        booking_summary = booking_payload if isinstance(booking_payload, dict) else {}
    latest_record_updated_time = _extract_record_updated_time(booking_summary, latest_record_updated_time)
    if not latest_record_updated_time:
        r = request_cruise("GET", booking_url, headers=headers)
        if _handle_unauthorized(r.status_code, "booking-refresh", f"status={r.status_code}", include_403=False, notify_mode="action_fail"):
            _log_backend_response(trace_id, "booking-refresh", r)
            return {"ok": False, "error": _unauthorized_error("booking-refresh")}, 401
        r.raise_for_status()
        booking_payload = _parse_json_response(r) or {}
        if isinstance(booking_payload, dict) and isinstance(booking_payload.get("data"), dict):
            booking_summary = booking_payload.get("data")
        else:
            booking_summary = booking_payload if isinstance(booking_payload, dict) else {}
        latest_record_updated_time = _extract_record_updated_time(booking_summary, None)
        if not latest_record_updated_time:
            return {"ok": False, "error": "無法取得 recordUpdatedTime，請重試"}, 400

    rwcc_offer = _get_rwcc_confirmation_offer(access_token, booking_summary if isinstance(booking_summary, dict) else {})
    if rwcc_offer:
        return {
            "ok": True,
            "confirmation_required": True,
            "summary_text": rwcc_offer.get("prompt_text"),
            "confirmation_text": rwcc_offer.get("prompt_text"),
            "booking_id": numeric_id,
            "recordUpdatedTime": latest_record_updated_time,
            "required_rwcc_points": rwcc_offer.get("required_rwcc_points"),
            "available_cabin_credits": rwcc_offer.get("available_cabin_credits"),
            "total_required_cabin_credits": rwcc_offer.get("total_required_cabin_credits"),
            "ttl_seconds": ttl_seconds,
        }, 200

    return _create_credit_card_paylink_for_booking(
        booking_id=numeric_id,
        record_updated_time=latest_record_updated_time,
        ttl_seconds=ttl_seconds,
        booking_summary=booking_summary if isinstance(booking_summary, dict) else None,
    )

def fetch_itinerary(access_token: str, date: str) -> str | None:
    url = f"{CRUISE_BACKEND_BASE}/customers/list/itinerary"
    params = {"departure_date": date, "lang": "hant", "page": 1}
    r = request_cruise("GET", url, access_token=access_token, headers_type="basic", params=params)
    if _handle_unauthorized(r.status_code, "fetch_itinerary", f"status={r.status_code}", notify_mode="action_fail"):
        return None
    r.raise_for_status()
    items = (r.json() or {}).get("items") or []
    for it in items:
        name = it.get("traditional_chinese_name") or ""
        if "探索星號" in name:
            return name
    return None


def _request_cruise_list(access_token: str, path: str, params: dict):
    url = f"{CRUISE_BACKEND_BASE}{path}"
    response = request_cruise(
        "GET",
        url,
        access_token=access_token,
        headers_type="basic",
        params=params,
    )
    if response.status_code in (401, 403):
        raise PermissionError(f"{path} status={response.status_code}")
    response.raise_for_status()
    return response.json()


def _fetch_cruise_itinerary_names(access_token: str) -> list[str]:
    names = []
    page = 1
    total_pages = 1
    while page <= total_pages:
        payload = _request_cruise_list(
            access_token,
            "/customers/list/itinerary",
            {"lang": "hant", "page": page},
        ) or {}
        items = payload.get("items") if isinstance(payload, dict) else []
        for item in items or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("traditional_chinese_name") or "").strip()
            if "探索星號" in name and name not in names:
                names.append(name)
        meta = payload.get("meta") if isinstance(payload, dict) else {}
        try:
            total_pages = max(1, int((meta or {}).get("totalPages") or 1))
        except (TypeError, ValueError):
            total_pages = 1
        page += 1
    return names


def _fetch_cruise_departure_dates(access_token: str, itinerary_name: str) -> list[str]:
    payload = _request_cruise_list(
        access_token,
        "/customers/list/departure-date",
        {"itinerary_name": itinerary_name, "lang": "hant"},
    ) or []
    if isinstance(payload, dict):
        payload = payload.get("items") or []
    return [str(value).strip() for value in payload if str(value).strip()]


def _parse_cruise_itinerary_name(itinerary_name: str) -> dict | None:
    cleaned_name = re.sub(r"^\[(?:單程|单程)\]\s*", "", (itinerary_name or "").strip())
    parts = [part.strip() for part in cleaned_name.split(" - ") if part.strip()]
    nights_index = None
    nights = None
    for index, part in enumerate(parts):
        match = re.fullmatch(r"(\d+)\s*晚", part)
        if match:
            nights_index = index
            nights = int(match.group(1))
            break
    if nights_index is None or nights is None or nights < 0:
        return None

    ship = " - ".join(parts[:nights_index]).strip() or "未標示船名"
    destination_parts = []
    for part in parts[nights_index + 1:]:
        destination = re.sub(r"\s*海上遊\s*$", "", part).strip()
        if destination:
            destination_parts.append(destination)
    destination_text = "、".join(destination_parts) or "未標示目的地"
    return {
        "ship": ship,
        "destinations": destination_text,
        "nights": nights,
        "total_days": nights + 1,
    }


def fetch_all_cruise_sailings(
    access_token: str,
    today: date | None = None,
    force_refresh: bool = False,
) -> list[dict]:
    today = today or datetime.now().date()
    now = time.time()
    with _all_cruise_sailings_cache_lock:
        cache_age = now - float(_all_cruise_sailings_cache.get("at") or 0)
        cached_items = _all_cruise_sailings_cache.get("items") or []
        if not force_refresh and cached_items and cache_age < ALL_CRUISE_SAILINGS_CACHE_TTL_SECONDS:
            return [item.copy() for item in cached_items if item.get("departure_date") >= today]

    itinerary_names = _fetch_cruise_itinerary_names(access_token)
    departures_by_itinerary = {}
    worker_count = min(6, max(1, len(itinerary_names)))
    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(_fetch_cruise_departure_dates, access_token, name): name
            for name in itinerary_names
        }
        for future in as_completed(futures):
            itinerary_name = futures[future]
            departures_by_itinerary[itinerary_name] = future.result()

    sailings = []
    seen = set()
    for itinerary_name, departure_values in departures_by_itinerary.items():
        parsed_itinerary = _parse_cruise_itinerary_name(itinerary_name)
        if not parsed_itinerary:
            print(
                f"[{ts()}] [CRUISE] all sailings skipped unknown itinerary format={itinerary_name!r}",
                flush=True,
            )
            continue
        for departure_value in departure_values:
            try:
                departure_date = datetime.strptime(departure_value[:10], "%Y-%m-%d").date()
            except (TypeError, ValueError):
                continue
            if departure_date < today:
                continue
            key = (departure_date, itinerary_name)
            if key in seen:
                continue
            seen.add(key)
            total_days = parsed_itinerary["total_days"]
            sailings.append({
                "departure_date": departure_date,
                "return_date": departure_date + timedelta(days=total_days - 1),
                "itinerary_name": itinerary_name,
                **parsed_itinerary,
            })

    sailings.sort(key=lambda item: (
        item["departure_date"],
        item["ship"],
        item["destinations"],
    ))
    with _all_cruise_sailings_cache_lock:
        _all_cruise_sailings_cache["at"] = time.time()
        _all_cruise_sailings_cache["items"] = [item.copy() for item in sailings]
    return sailings


def _format_cruise_date(value: date) -> str:
    weekday = "一二三四五六日"[value.weekday()]
    return f"{value.year}年{value.month}月{value.day}日（星期{weekday}）"


def format_all_cruise_sailings(sailings: list[dict]) -> str:
    if not sailings:
        return "今天以後目前沒有探索星號可預訂航程"
    lines = [f"探索星號全部航程（今天以後，共 {len(sailings)} 個航次）"]
    for index, sailing in enumerate(sailings, 1):
        lines.extend([
            "",
            f"{index}. {sailing['ship']}｜{sailing['destinations']}",
            (
                f"{_format_cruise_date(sailing['departure_date'])} ～ "
                f"{_format_cruise_date(sailing['return_date'])}"
                f"（共{sailing['total_days']}天）"
            ),
        ])
    return "\n".join(lines)


def _cruise_sailing_action_id(sailing: dict) -> str:
    departure_date = sailing.get("departure_date")
    date_text = departure_date.isoformat() if isinstance(departure_date, date) else str(departure_date or "")
    raw = f"{date_text}|{sailing.get('itinerary_name') or ''}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]


def build_all_cruise_flex_messages(sailings: list[dict], per_message: int = 8) -> list[FlexSendMessage]:
    messages = []
    total = len(sailings)
    for start in range(0, total, per_message):
        group = sailings[start:start + per_message]
        rows = []
        for sailing in group:
            departure_date = sailing["departure_date"]
            return_date = sailing["return_date"]
            weekday = "一二三四五六日"[departure_date.weekday()]
            return_weekday = "一二三四五六日"[return_date.weekday()]
            action_data = urlencode({
                "action": "monitor_sailing",
                "date": departure_date.isoformat(),
                "id": _cruise_sailing_action_id(sailing),
            })
            rows.append({
                "type": "box",
                "layout": "vertical",
                "spacing": "xs",
                "margin": "md",
                "paddingAll": "12px",
                "backgroundColor": "#F4F1EA",
                "cornerRadius": "8px",
                "action": {
                    "type": "postback",
                    "label": "加入監控",
                    "data": action_data,
                    "displayText": f"監控 {departure_date.isoformat()} {sailing['destinations']}",
                },
                "contents": [
                    {
                        "type": "text",
                        "text": f"{departure_date.month}/{departure_date.day}（週{weekday}） {sailing['destinations']}",
                        "weight": "bold",
                        "size": "sm",
                        "wrap": True,
                        "color": "#173B35",
                    },
                    {
                        "type": "text",
                        "text": (
                            f"至 {return_date.month}/{return_date.day}（週{return_weekday}）"
                            f"｜共{sailing['total_days']}天｜點擊監控"
                        ),
                        "size": "xs",
                        "wrap": True,
                        "color": "#5B665F",
                    },
                ],
            })

        end = start + len(group)
        contents = BubbleContainer.new_from_json_dict({
            "type": "bubble",
            "size": "mega",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#173B35",
                "paddingAll": "16px",
                "contents": [
                    {
                        "type": "text",
                        "text": "探索星號全部航程",
                        "weight": "bold",
                        "size": "lg",
                        "color": "#FFFFFF",
                    },
                    {
                        "type": "text",
                        "text": f"第 {start + 1}–{end} 筆，共 {total} 筆",
                        "size": "xs",
                        "color": "#D9E7E1",
                        "margin": "sm",
                    },
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "12px",
                "contents": rows,
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "paddingAll": "12px",
                "contents": [{
                    "type": "text",
                    "text": "點擊航程後，以內艙規則監控 2人、4人",
                    "size": "xs",
                    "wrap": True,
                    "align": "center",
                    "color": "#6D756F",
                }],
            },
        })
        messages.append(FlexSendMessage(
            alt_text=f"探索星號航程 {start + 1}-{end}，點擊可加入監控",
            contents=contents,
        ))
    return messages


def _send_line_message_batches(api, messages: list, reply_token: str, line_user_id: str) -> bool:
    if not messages:
        return False
    try:
        api.reply_message(reply_token, messages[:5])
        for start in range(5, len(messages), 5):
            api.push_message(line_user_id, messages[start:start + 5])
        return True
    except Exception as ex:
        print(f"[{ts()}] [LINE] message batch failed: {ex!r}", flush=True)
        return False


def _upsert_default_cruise_monitor(date_text: str, itinerary_name: str, port_info: dict) -> str:
    result = {"updated": False}

    def _upsert(monitors_list):
        for monitor in monitors_list:
            if monitor.get("date") != date_text:
                continue
            monitor.update({
                "enabled": True,
                "lang": "hant",
                "itinerary_name": itinerary_name,
                "departure_port": port_info.get("departure_port"),
                "port_code": port_info.get("port_code"),
                "port_name": port_info.get("port_name") or "",
                "baseline_tier": 1,
                "notify_mode": "per_tier_first_seen",
                "max_pax": None,
                "notified_tiers": [],
                "notified_standby": False,
                "no_room_until_epoch": 0,
            })
            result["updated"] = True
            return

        monitors_list.append({
            "date": date_text,
            "enabled": True,
            "lang": "hant",
            "itinerary_name": itinerary_name,
            "departure_port": port_info.get("departure_port"),
            "port_code": port_info.get("port_code"),
            "port_name": port_info.get("port_name") or "",
            "baseline_tier": 1,
            "notify_mode": "per_tier_first_seen",
            "max_pax": None,
            "last_check_at": None,
            "last_http": None,
            "last_seen_cabins": [],
            "last_seen_tiers": [],
            "notified_tiers": [],
            "last_seen_has_standby": False,
            "notified_standby": False,
            "no_room_until_epoch": 0,
        })

    update_cruise_monitors(_upsert)
    return "更新" if result["updated"] else "新增"


def fetch_port(access_token: str, date: str, itinerary_name: str | None = None) -> dict | None:
    url = f"{CRUISE_BACKEND_BASE}/customers/list/port"
    params = {"departure_date": date, "lang": "hant", "page": 1}
    if itinerary_name:
        params["itinerary_name"] = itinerary_name
    r = request_cruise("GET", url, access_token=access_token, headers_type="basic", params=params)
    if _handle_unauthorized(r.status_code, "fetch_port", f"status={r.status_code}", notify_mode="action_fail"):
        return None
    r.raise_for_status()
    items = (r.json() or {}).get("items") or []
    if not items:
        return None

    def pick_port(match_name: str, match_code: str):
        for p in items:
            if (p.get("traditional_chinese_port_name") == match_name) or (p.get("port_code") == match_code):
                return p
        return None

    picked = (
        pick_port("基隆", "KEL")
        or pick_port("高雄", "KHH")
        or items[0]
    )
    return {
        "departure_port": picked.get("id"),
        "port_code": picked.get("port_code"),
        "port_name": picked.get("traditional_chinese_port_name") or picked.get("port_name") or "",
    }


def now_ts() -> float:
    return time.time()


def now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def calc_alive(m: dict, now: float | None = None) -> bool:
    """根據 last_check_ts + interval 判斷監控是否還活著"""
    if now is None:
        now = now_ts()
    last_ts = float(m.get("last_check_ts") or 0)
    interval = int(m.get("interval", 180))
    timeout = max(interval * 3, 600)  # 至少 3 倍間隔或 10 分鐘
    return (now - last_ts) <= timeout


# ------------------------------------------------------
# 使用者管理（只有 bot_server 會改，不需要 file lock）
# ------------------------------------------------------
def _add_user_to_file(user_id: str, file_path: str, log_prefix: str):
    """Adds a user ID to a JSON list file if it's not already present."""
    users = read_json(file_path, [])
    if user_id not in users:
        users.append(user_id)
        write_json_atomic(file_path, users)
        print(f"[{ts()}] ⭐ {log_prefix}:", user_id)


def add_user(user_id: str):
    _add_user_to_file(user_id, USERS_FILE, "新增使用者")


def add_cruise_user(user_id: str):
    _add_user_to_file(user_id, USERS_CRUISE_FILE, "新增 Cruise 使用者")


# ------------------------------------------------------
# 商品名稱 / 即時查庫存
# ------------------------------------------------------
def add_cruise_log_user(user_id: str):
    _add_user_to_file(user_id, USERS_CRUISE_LOG_FILE, "[CRUISE LOG] add user")


HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    )
}


def get_product_name(url: str) -> str:
    try:
        resp = requests.get(url, headers=HEADERS, timeout=10)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        h1 = soup.find("h1")
        if h1:
            return h1.text.strip()

        title = soup.find("title")
        if title:
            return title.text.strip()
    except Exception as e:
        print(f"[{ts()}] ⚠️ 取得商品名稱失敗：{url} -> {e}")

    return "未命名商品"


def check_stock_once(url: str) -> bool:
    """立刻請求網站檢查是否有貨（盡量避免誤判）"""
    resp = requests.get(url, headers=HEADERS, timeout=(5, 20))
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    def is_disabled(btn) -> bool:
        if btn is None:
            return True
        if btn.has_attr("disabled"):
            return True
        if (btn.get("aria-disabled") or "").lower() == "true":
            return True
        return False

    # 1) 優先判斷：id=add-to-cart-button（你新貼的「有貨」HTML就是這顆）
    cart_btn = soup.select_one("#add-to-cart-button")
    if cart_btn:
        txt = cart_btn.get_text(strip=True)
        if ("加入購物車" in txt) and (not is_disabled(cart_btn)):
            return True
        return False  # 有按鈕但 disabled 或文字不是加入購物車 → 當缺貨

    # 2) 次要判斷：找主要按鈕文字包含「加入購物車」的（對應你貼過的另一種版型）
    for b in soup.select("button"):
        txt = b.get_text(strip=True)
        if "加入購物車" in txt:
            return not is_disabled(b)

    # 3) 保險：頁面文字包含「缺貨」→ 缺貨
    page_text = soup.get_text(" ", strip=True)
    if "缺貨" in page_text:
        return False

    # 4) 其他未知狀況（通常是缺貨/頁面結構變了）
    return False


# ------------------------------------------------------
# Webhook
# ------------------------------------------------------


def _handle_callback(handler):
    signature = request.headers["X-Line-Signature"]
    body = request.get_data(as_text=True)

    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)

    return "OK"


@app.route("/callback/costco", methods=["POST"])
def callback_costco():
    return _handle_callback(costco_handler)


@app.route("/callback/cruise", methods=["POST"])
def callback_cruise():
    return _handle_callback(cruise_handler)


@app.route("/callback/log", methods=["POST"])
def callback_log():
    if cruise_log_handler is None:
        return jsonify({"ok": False, "error": "log channel secret missing"}), 503
    return _handle_callback(cruise_log_handler)


# ------------------------------------------------------
# 處理訊息
# ------------------------------------------------------
@costco_handler.add(MessageEvent, message=TextMessage)
def handle_costco_message(event):

    user_id = event.source.user_id
    add_user(user_id)

    raw_text = event.message.text.strip()
    text = raw_text.lower()
    parts = raw_text.split()
    cmd = parts[0].lower() if parts else ""
    raw_text_lower = raw_text.lower()

    enable_cmds = ("啟用", "開啟", "开启", "enable", "on")
    disable_cmds = ("停用", "關閉", "关闭", "disable", "off")
    toggle = None
    if cmd in enable_cmds or raw_text in enable_cmds or raw_text_lower in enable_cmds:
        toggle = True
    elif cmd in disable_cmds or raw_text in disable_cmds or raw_text_lower in disable_cmds:
        toggle = False
    elif any(raw_text.startswith(k) for k in enable_cmds):
        toggle = True
    elif any(raw_text.startswith(k) for k in disable_cmds):
        toggle = False

    if toggle is not None:
        ok = set_feature("costco", toggle)
        state = "啟用" if toggle else "停用"
        print(f"[{ts()}] [COSTCO] feature {state}", flush=True)
        reply = f"✅ Costco 功能已{state}" if ok else "❗ 無法更新 features.json"
        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if not feature_enabled("costco"):
        reply = "Costco 功能目前停用"
        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    # ==================================================
    # 1) 查庫存 / stock
    #    - 立即掃一次所有監控網址
    #    - 再把結果「合併寫回」monitors.json
    # ==================================================
    if cmd in ("庫存", "查庫存", "stock"):
        monitors_snapshot = read_json(MONITORS_FILE, [])

        if not monitors_snapshot:
            reply = "目前沒有任何監控項目。"
        else:
            status_updates = {}
            lines = ["📦 目前庫存（即時重查）：\n"]
            now = now_ts()

            for i, m in enumerate(monitors_snapshot, 1):
                url = m["url"]
                name = m.get("name", "未命名商品")

                in_stock = check_stock_once(url)
                status_updates[url] = {
                    "last_in_stock": in_stock,
                    "last_check_ts": now,
                    "last_check": now_str(),
                }

                status_txt = "有貨 ✔️" if in_stock else "缺貨 ❌"
                lines.append(
                    f"{i}. {name}\n"
                    f"🔗 {url}\n"
                    f"➡️ 狀態：{status_txt}\n"
                    f"🕒 更新時間：{status_updates[url]['last_check']}\n"
                )

            # 合併寫回（短時間持有 lock，不做網路 I/O）
            def _apply_status_updates(monitors_list):
                for m in monitors_list:
                    url = m["url"]
                    if url in status_updates:
                        m.update(status_updates[url])
                    # 每次更新完順便重算 alive
                    m["alive"] = calc_alive(m, now)

            update_monitors(_apply_status_updates)
            reply = "\n".join(lines)

        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    # ==================================================
    # 2) 新增監控 / add
    #    新增 URL [秒數]  （秒數省略預設 180）
    # ==================================================
    if cmd in ("新增", "add","新增監控"):
        if len(parts) < 2:
            reply = "格式：\n\n新增 URL [秒數]\nadd URL [秒數]\n\n秒數省略則預設 180 秒。"
            costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        url = parts[1]
        if len(parts) >= 3 and parts[2].isdigit():
            sec = int(parts[2])
        else:
            sec = 180  # 預設 3 分鐘

        name = get_product_name(url)
        now = now_ts()
        now_s = now_str()

        result = {"added": False, "duplicate": False}

        def _add_stock_monitor(monitors_list):
            # 檢查是否已存在
            if any(m["url"] == url for m in monitors_list):
                result["duplicate"] = True
                return

            monitors_list.append(
                {
                    "url": url,
                    "interval": sec,
                    "name": name,
                    "last_in_stock": None,
                    "last_check_ts": now,
                    "last_check": now_s,
                    "alive": True,
                }
            )
            result["added"] = True

        update_monitors(_add_stock_monitor)

        if result["duplicate"]:
            reply = "❗ 此 URL 已在監控列表中。"
        elif result["added"]:
            reply = (
                "✅ 已新增監控：\n\n"
                f"{name}\n"
                f"🔗 {url}\n"
                f"⏱ 頻率：{sec} 秒"
            )
        else:
            reply = "⚠️ 新增監控時發生未知錯誤（理論上不會到這裡）。"

        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    # ==================================================
    # 3) 移除監控 / remove / del
    # ==================================================
    if cmd in ("移除", "刪除", "remove", "del"):
        if len(parts) < 2:
            reply = "格式：\n\n移除 URL\nremove URL"
            costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        url = parts[1]
        result = {"removed": False}

        def _remove_stock_monitor(monitors_list):
            before = len(monitors_list)
            monitors_list[:] = [m for m in monitors_list if m["url"] != url]
            if len(monitors_list) < before:
                result["removed"] = True

        update_monitors(_remove_stock_monitor)

        if result["removed"]:
            reply = f"🗑 已移除監控：\n{url}"
        else:
            reply = "找不到這個 URL 的監控。"

        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    # ==================================================
    # 4) 列出監控 / list
    #    只讀檔，用 last_check_ts 即時計算 alive，不寫檔
    # ==================================================
    if cmd in ("列出監控", "監控", "list"):
        monitors = read_json(MONITORS_FILE, [])

        if not monitors:
            reply = "目前沒有監控項目。"
        else:
            now = now_ts()
            msg_lines = ["📄 監控列表：\n"]
            for i, m in enumerate(monitors, 1):
                name = m.get("name", "未命名商品")
                url = m["url"]
                interval = m.get("interval", 180)
                last_check = m.get("last_check", "尚未檢查")
                in_stock = m.get("last_in_stock", None)

                alive = calc_alive(m, now)
                status_txt = (
                    "有貨 ✔️" if in_stock is True
                    else "缺貨 ❌" if in_stock is False
                    else "未知 ⏳"
                )
                alive_txt = "🟢 監控中" if alive else "🔴 監控異常"

                msg_lines.append(
                    f"{i}. {name}\n"
                    f"🔗 {url}\n"
                    f"⏱ 每 {interval} 秒\n"
                    f"➡️ 庫存：{status_txt}\n"
                    f"🕒 最後檢查：{last_check}\n"
                    f"{alive_txt}\n"
                )

            reply = "\n".join(msg_lines)

        costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    # ==================================================
    # 其他訊息 -> 顯示幫助
    # ==================================================
    help_text = (
        "可用指令：\n\n"
        "📦 庫存 / stock  → 立即重查所有庫存\n"
        "📄 列出監控 / 監控 / list  → 顯示監控清單與狀態\n"
        "功能開關：啟用 / 停用\n"
        "➕ 新增 [URL] [秒數] / add [URL] [秒數]  (未輸入秒數預設3分鐘)\n"
        "➖ 移除 [URL] / remove [URL]"
    )

    costco_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=help_text))


if cruise_log_handler:
    @cruise_log_handler.add(MessageEvent, message=TextMessage)
    def handle_cruise_log_message(event):
        user_id = event.source.user_id
        add_cruise_log_user(user_id)


@cruise_handler.add(PostbackEvent)
def handle_cruise_postback(event):
    values = parse_qs(event.postback.data or "")
    if (values.get("action") or [""])[0] != "monitor_sailing":
        return

    user_id = event.source.user_id
    add_cruise_user(user_id)
    if not feature_enabled("cruise_daemon"):
        cruise_line_bot_api.reply_message(
            event.reply_token,
            TextSendMessage(text="Cruise 功能目前停用"),
        )
        return

    date_text = (values.get("date") or [""])[0]
    sailing_id = (values.get("id") or [""])[0]
    try:
        departure_date = datetime.strptime(date_text, "%Y-%m-%d").date()
    except ValueError:
        departure_date = None
    if not departure_date or departure_date < datetime.now().date() or not sailing_id:
        cruise_line_bot_api.reply_message(
            event.reply_token,
            TextSendMessage(text="這個航程按鈕已失效，請重新傳送「全部航程」"),
        )
        return

    access = get_latest_access_token()
    access_meta = _token_metadata(access)
    if not access or access_meta.get("seconds_until_expiry", 0) <= 30:
        refreshed, _ = refresh_access_token("monitor_sailing_postback")
        if not refreshed:
            cruise_line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text="Cruise 需要重新登入一次，請先重連網站"),
            )
            return
        access = get_latest_access_token()

    try:
        sailings = fetch_all_cruise_sailings(access)
        sailing = next(
            (
                item for item in sailings
                if item.get("departure_date") == departure_date
                and _cruise_sailing_action_id(item) == sailing_id
            ),
            None,
        )
        if not sailing:
            cruise_line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text="找不到這個航程，請重新傳送「全部航程」"),
            )
            return
        port_info = fetch_port(access, date_text, sailing["itinerary_name"])
        if not port_info or port_info.get("departure_port") is None:
            raise ValueError("missing departure port")
        status = _upsert_default_cruise_monitor(
            date_text,
            sailing["itinerary_name"],
            port_info,
        )
    except PermissionError:
        reply = "Cruise 需要重新登入一次，請先重連網站"
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] monitor sailing postback failed: {ex!r}", flush=True)
        reply = "新增航程監控失敗，請稍後再試"
    else:
        reply = (
            f"✅ 已{status}監控\n"
            f"日期：{date_text}\n"
            f"目的地：{sailing['destinations']}\n"
            "房型：內艙起始規則\n"
            "人數：2人、4人"
        )
    cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))


@cruise_handler.add(MessageEvent, message=TextMessage)
def handle_cruise_message(event):
    user_id = event.source.user_id
    add_cruise_user(user_id)

    raw_text = (event.message.text or "").strip()
    raw_text_lower = raw_text.lower()

    enable_cmds = ("啟用", "開啟", "开启", "enable", "on")
    disable_cmds = ("停用", "關閉", "关闭", "disable", "off")
    toggle = None
    if raw_text in enable_cmds or raw_text_lower in enable_cmds:
        toggle = True
    elif raw_text in disable_cmds or raw_text_lower in disable_cmds:
        toggle = False
    elif any(raw_text.startswith(k) for k in enable_cmds):
        toggle = True
    elif any(raw_text.startswith(k) for k in disable_cmds):
        toggle = False

    if toggle is not None:
        ok = set_feature("cruise_daemon", toggle)
        state = "啟用" if toggle else "停用"
        print(f"[{ts()}] [CRUISE] feature {state}", flush=True)
        reply = f"✅ Cruise 功能已{state}" if ok else "❗ 無法更新 features.json"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if not feature_enabled("cruise_daemon"):
        reply = "Cruise 功能目前停用"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    pending_rwcc = _get_rwcc_pending(user_id)
    yes_tokens = {"是", "好", "要", "yes", "y", "用點數", "用客房積分"}
    no_tokens = {"否", "不要", "不用", "no", "n", "不用點數", "不用客房積分"}
    if pending_rwcc and (raw_text in yes_tokens or raw_text_lower in yes_tokens or raw_text in no_tokens or raw_text_lower in no_tokens):
        use_rwcc = raw_text in yes_tokens or raw_text_lower in yes_tokens
        flow_result, status = _continue_rwcc_pending(user_id, use_rwcc=use_rwcc)
        if status != 200 or not flow_result.get("ok"):
            reply = flow_result.get("error") or "處理失敗，請重新下訂"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        if not _send_cruise_booking_reply(flow_result, user_id, event.reply_token):
            reply = flow_result.get("summary_text") or "處理完成"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if raw_text in ("緊急聯絡人", "聯絡人"):
        _, emergencies = _load_private_people()
        names = []
        if isinstance(emergencies, list):
            for item in emergencies:
                if not isinstance(item, dict):
                    continue
                name = item.get("chinese_name")
                if isinstance(name, str) and name.strip():
                    names.append(name.strip())
        reply = " ".join(names) if names else "找不到緊急聯絡人資料"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if raw_text in ("親友名單", "親友", "名單"):
        access = get_latest_access_token()
        if not access:
            reply = "請先手動登入一次讓 Token Sync 回灌"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        url = f"{CRUISE_BACKEND_BASE}/frequent-cruisers-customer"
        try:
            r = request_cruise("GET", url, access_token=access, headers_type="payment")
        except Exception as ex:
            reply = f"查詢親友名單失敗：{type(ex).__name__}"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        if _handle_unauthorized(
            r.status_code,
            "frequent-cruisers",
            f"status={r.status_code}",
            notify_mode="action_fail",
        ):
            reply = _unauthorized_error("frequent-cruisers")
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        if r.status_code >= 400:
            reply = f"查詢親友名單失敗 (status={r.status_code})"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        try:
            payload = r.json() or {}
        except Exception:
            payload = {}

        def _fmt_date(v):
            if not v:
                return ""
            s = str(v).strip()
            return s.split("T")[0] if "T" in s else s

        def _gender_text(v: str) -> str:
            g = (v or "").strip().lower()
            if g in ("female", "f", "女"):
                return "女"
            if g in ("male", "m", "男"):
                return "男"
            return v or ""

        def _append(lines_out: list[str], label: str, value) -> None:
            if value is None:
                return
            if isinstance(value, str):
                text = value.strip()
                if not text:
                    return
            else:
                text = str(value)
            lines_out.append(f"{label}：{text}")

        def _render_person(person: dict) -> list[str]:
            lines_out = []
            if not isinstance(person, dict):
                return lines_out
            zh = person.get("chinese_name")
            given = person.get("given_name") or ""
            surname = person.get("surname") or ""
            en = f"[{surname}] {given}".strip() if (surname or given) else ""
            _append(lines_out, "中文名", zh)
            _append(lines_out, "英文名", en)
            _append(lines_out, "護照", person.get("passport_number"))
            _append(lines_out, "發照日期", _fmt_date(person.get("passport_issuance_date")))
            _append(lines_out, "截止日期", _fmt_date(person.get("passport_expiry_date")))
            _append(lines_out, "發照地", person.get("passport_issuance_country"))
            _append(lines_out, "生日", _fmt_date(person.get("date_of_birth")))
            _append(lines_out, "性別", _gender_text(person.get("gender")))
            return lines_out

        lines_out = []
        main_person = None
        fc_list = []
        if isinstance(payload, dict):
            main_person = (
                payload.get("customer")
                or payload.get("customer_info")
                or payload.get("customer_profile")
                or payload.get("main_passenger")
            )
            data_list = payload.get("data")
            if isinstance(data_list, list):
                fc_list = [p for p in data_list if isinstance(p, dict)]
        elif isinstance(payload, list):
            fc_list = [p for p in payload if isinstance(p, dict)]

        if main_person:
            lines_out.append("主乘客")
            lines_out.extend(_render_person(main_person))
            lines_out.append("")

        for idx, person in enumerate(fc_list, 1):
            lines_out.append(f"親友{idx}")
            lines_out.extend(_render_person(person))
            lines_out.append("")

        if not lines_out:
            reply = "親友名單沒有資料"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        text = "\n".join(lines_out)
        reply_long_message(
            cruise_line_bot_api,
            text,
            reply_token=event.reply_token,
            line_user_id=user_id,
        )
        return
    if raw_text in ("積分", "客房積分", "獎勵積分", "奖励积分", "等級積分", "等级积分"):
        access = get_latest_access_token()
        if not access:
            reply = "請先手動登入一次讓 Token Sync 回灌"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        try:
            report = _fetch_customer_report(access)
        except PermissionError:
            reply = _unauthorized_error("customer-report")
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        except requests.HTTPError as ex:
            status = ex.response.status_code if getattr(ex, "response", None) is not None else None
            reply = f"查詢積分失敗 (status={status})" if status else "查詢積分失敗"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        except Exception as ex:
            reply = f"查詢積分失敗：{type(ex).__name__}"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        reply = _build_customer_points_text(report)
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return
    if raw_text == "全部航程":
        access = get_latest_access_token()
        if not access:
            reply = "請先手動登入一次讓 Token Sync 回灌"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        access_meta = _token_metadata(access)
        if access_meta.get("seconds_until_expiry", 60) <= 30:
            refreshed, _ = refresh_access_token("all_sailings")
            if not refreshed:
                reply = "Cruise 需要重新登入一次，請先重連網站"
                cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
                return
            access = get_latest_access_token()

        try:
            sailings = fetch_all_cruise_sailings(access)
        except PermissionError:
            refreshed, _ = refresh_access_token("all_sailings_unauthorized")
            if not refreshed:
                reply = "Cruise 需要重新登入一次，請先重連網站"
                cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
                return
            try:
                sailings = fetch_all_cruise_sailings(
                    get_latest_access_token(),
                    force_refresh=True,
                )
            except Exception as ex:
                print(f"[{ts()}] [CRUISE] all sailings retry failed: {ex!r}", flush=True)
                reply = "查詢全部航程失敗，請稍後再試"
                cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
                return
        except Exception as ex:
            print(f"[{ts()}] [CRUISE] all sailings failed: {ex!r}", flush=True)
            reply = "查詢全部航程失敗，請稍後再試"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        if not sailings:
            cruise_line_bot_api.reply_message(
                event.reply_token,
                TextSendMessage(text=format_all_cruise_sailings(sailings)),
            )
            return
        _send_line_message_batches(
            cruise_line_bot_api,
            build_all_cruise_flex_messages(sailings),
            event.reply_token,
            user_id,
        )
        return
    if raw_text.startswith(("訂房", "订房")):
        if not is_cruise_daemon_enabled():
            reply = "訂房功能目前未啟用"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        if not is_cruise_admin(event.source.user_id):
            reply = "你沒有訂房權限（僅限管理者）"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        _clear_rwcc_pending(event.source.user_id)
        result = process_cruise_text_command(
            text=raw_text,
            line_user_id=event.source.user_id,
            reply_token=event.reply_token,
            reply=True,
            dry_run=False,
            source_type="webhook",
        )
        if not result.get("ok"):
            reason = (result.get("errors") or [""])[0]
            short_error = reason or "處理失敗，請稍後再試"
            usage_help = (
                "格式錯誤，請用：\n"
                "訂房 <日期> <房型> <主乘客> [同行乘客...] <緊急聯絡人> \n"
                "日期支援：2026-02-22 / 2026/2/22 / 2026.02.22 / 20260222\n"
                "房型：內側 / 海景 / 露台 / 陽台（露台=陽台）\n"
                "訂房完整格式如：訂房 2026/02/22 海景房 周惠X 李X樂 李X貴 李X昇\n"
            )
            msg = short_error
            if result.get("error_type") == "parse_error":
                reason_lower = (reason or "").lower()
                business_keywords = [
                    "會員驗證失敗",
                    "驗證失敗",
                    "unauthorized",
                    "未授權",
                    "沒有",
                    "booking",
                    "payment",
                    "訂單",
                    "後端",
                ]
                if not any(k.lower() in reason_lower for k in business_keywords) and not reason:
                    msg = usage_help
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=msg))
        return

    list_keywords = ("列出監控", "監控列表", "顯示監控", "列出", "列表","LIST","List","list")
    delete_keywords = ("刪除", "移除", "取消","DELETE","Delete","delete","DEL","Del","del")

    if any(k in raw_text for k in list_keywords):
        monitors = read_cruise_monitors()
        if not monitors:
            reply = "目前沒有監控航程"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        def to_int_or_none(v):
            try:
                return int(v)
            except Exception:
                return None

        def tier_name(tier):
            if tier == 3:
                return "露台"
            if tier == 2:
                return "海景"
            if tier == 1:
                return "內側"
            return str(tier)

        def parse_date(v: str):
            try:
                return datetime.strptime(v, "%Y-%m-%d")
            except Exception:
                return datetime.max

        monitors_sorted = sorted(monitors, key=lambda m: parse_date(m.get("date") or ""))

        lines = []
        for m in monitors_sorted:
            date = m.get("date") or ""
            enabled = bool(m.get("enabled", False))
            status_txt = "啟用" if enabled else "停用"
            port_name = m.get("port_name") or str(m.get("departure_port") or "")
            itinerary_name = m.get("itinerary_name") or ""
            notify_mode = m.get("notify_mode")
            baseline_tier = to_int_or_none(m.get("baseline_tier"))

            if notify_mode == "per_tier_first_seen":
                rule = "各等級首次出現各通知一次"
            elif notify_mode == "above_baseline_first_seen" and baseline_tier == 1:
                rule = "海景/露台出現才通知"
            elif notify_mode == "above_baseline_first_seen" and baseline_tier == 2:
                rule = "只通知露台"
            else:
                if baseline_tier is None:
                    rule = "（未知規則）"
                else:
                    rule = f"{tier_name(baseline_tier)}以上才通知"

            max_pax = m.get("max_pax")
            pax_text = f"{max_pax}人" if isinstance(max_pax, int) and max_pax > 0 else "未確定"
            last_check = m.get("last_check_at") or "尚未檢查"

            tiers = m.get("last_seen_tiers") or []
            room_types = [tier_name(t) for t in tiers]
            if m.get("last_seen_has_standby"):
                room_types.insert(0, "候補")
            if room_types:
                tiers_txt = "/".join(room_types)
            else:
                tiers_txt = "目前無房"

            block = "\n".join([
                f"日期：{date}",
                f"出發：{port_name}",
                f"航程：{itinerary_name}",
                f"人數：{pax_text}",
                f"最後監控：{last_check}",
                f"目前房型：{tiers_txt}",
            ])
            lines.append(block)

        reply = "\n\n".join(lines)
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if any(k in raw_text for k in delete_keywords):
        date = _parse_flexible_date(raw_text)
        if not date:
            reply = "請輸入：刪除 YYYY-MM-DD（也支援 YYYYMMDD / YYYY/MM/DD / YYYY.MM.DD）"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
        result = {"removed": False}

        def _remove_cruise_monitor(monitors_list):
            before = len(monitors_list)
            monitors_list[:] = [m for m in monitors_list if m.get("date") != date]
            if len(monitors_list) < before:
                result["removed"] = True

        update_cruise_monitors(_remove_cruise_monitor)

        if result["removed"]:
            reply = f"✅ 已刪除監控：{date}"
        else:
            reply = f"找不到監控：{date}"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return
    date = _parse_flexible_date(raw_text)
    if not date:
        help_text = (
            "可用指令：\n\n"
            "列出監控 / 監控列表 / 顯示監控 / 列出 / 列表 / list \n"
            "新增監控 YYYY-MM-DD (可帶房型)\n"
            "例如：2026-02-27 海景\n"
            "刪除/del YYYY-MM-DD\n"
            "緊急聯絡人 / 親友名單\n"
            "積分 / 客房積分 / 獎勵積分 / 等級積分\n"
            "全部航程（列出今天以後所有航次）\n"
            "訂房完整格式如：訂房 2026/02/22 海景房 周惠X 李X樂 李X貴 李X昇\n"
            "若收到客房積分提示，回覆：是 / 否\n"
            "全部指令日期支援 YYYY-MM-DD / YYYYMMDD / YYYY/MM/DD / YYYY.MM.DD\n"
        )
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=help_text))
        return

    if _is_past_date(date):
        today_text = datetime.now().strftime("%Y-%m-%d")
        reply = f"日期不可小於今天（今天：{today_text}，你輸入：{date}），不會新增監控。"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    if any(k in raw_text for k in ("露台", "露臺", "陽台")):
        tier_short = "露台"
        notify_mode = "above_baseline_first_seen"
        baseline_tier = 2
    elif "海景" in raw_text:
        tier_short = "海景"
        notify_mode = "above_baseline_first_seen"
        baseline_tier = 1
    elif ("內側" in raw_text) or ("內艙" in raw_text):
        tier_short = "內側"
        notify_mode = "per_tier_first_seen"
        baseline_tier = 1
    else:
        tier_short = "內側"
        notify_mode = "per_tier_first_seen"
        baseline_tier = 1

    if notify_mode == "per_tier_first_seen":
        rule_text = "各等級首次出現各通知一次"
    elif notify_mode == "above_baseline_first_seen":
        if tier_short == "海景":
            rule_text = "海景/露台出現才通知"
        elif tier_short == "露台":
            rule_text = "只通知露台"
        else:
            rule_text = f"{tier_short}以上才通知"
    else:
        rule_text = f"{tier_short}以上才通知"

    access = _latest_tokens.get("accessToken")
    if not access:
        reply = "請先手動登入一次讓 Token Sync 回灌"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    try:
        itinerary_name = fetch_itinerary(access, date)
        if not itinerary_name:
            reply = "該日期沒有探索星號航程"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return

        port_info = fetch_port(access, date)
        if not port_info or port_info.get("departure_port") is None:
            reply = "查無可用出發港口"
            cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
            return
    except Exception as ex:
        print(f"[{ts()}] [CRUISE] warn: failed to fetch cruise list:", repr(ex), flush=True)
        reply = "查詢航程失敗，請稍後再試"
        cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))
        return

    result = {"updated": False, "added": False}

    def _upsert_cruise_monitor(monitors_list):
        for m in monitors_list:
            if m.get("date") == date:
                m["lang"] = "hant"
                m["itinerary_name"] = itinerary_name
                m["departure_port"] = port_info.get("departure_port")
                m["port_code"] = port_info.get("port_code")
                m["port_name"] = port_info.get("port_name")
                m["notify_mode"] = notify_mode
                m["baseline_tier"] = baseline_tier
                m["notified_tiers"] = []
                m["enabled"] = True
                m["no_room_until_epoch"] = 0
                m.setdefault("last_seen_has_standby", False)
                m.setdefault("notified_standby", False)
                result["updated"] = True
                return

        monitors_list.append({
            "date": date,
            "enabled": True,
            "lang": "hant",
            "itinerary_name": itinerary_name,
            "departure_port": port_info.get("departure_port") ,
            "port_code": port_info.get("port_code") ,
            "port_name": port_info.get("port_name") or "",
            "baseline_tier": baseline_tier,
            "notify_mode": notify_mode,
            "max_pax": None,
            "last_check_at": None,
            "last_http": None,
            "last_seen_cabins": [],
            "last_seen_tiers": [],
            "notified_tiers": [],
            "last_seen_has_standby": False,
            "notified_standby": False,
            "no_room_until_epoch": 0,
        })
        result["added"] = True

    update_cruise_monitors(_upsert_cruise_monitor)

    status = "✅ 已更新監控" if result["updated"] else "✅ 已新增監控"
    reply = (
        f"{status}\n"
        f"日期：{date}\n"
        f"出發：{port_info.get('port_name', '')}\n"
        f"航程：{itinerary_name}\n"
        f"通知規則：{rule_text}\n"
        "daemon 會自動查房"
    )
    cruise_line_bot_api.reply_message(event.reply_token, TextSendMessage(text=reply))


# ------------------------------------------------------
# 主程式
# ------------------------------------------------------
if __name__ == "__main__":
    app.run(port=5000)
