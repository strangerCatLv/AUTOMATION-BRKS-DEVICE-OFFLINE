import datetime
import json
import logging
import os
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import requests
from dotenv import load_dotenv

load_dotenv()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("tb-device-report")

WIB = datetime.timezone(datetime.timedelta(hours=7))


@dataclass
class Config:
    tb_url: str
    tb_user: str
    tb_pass: str
    profile_ids: List[str]
    telemetry_key: str
    offline_threshold_seconds: int
    poll_interval: int
    check_interval: int
    max_workers: int
    state_file: str

    telegram_bot_token: str
    telegram_chat_id: str

    wa_api_url: str
    wa_api_key: str
    wa_sender: str
    wa_recipient: str

    @classmethod
    def from_env(cls) -> "Config":
        profiles = [
            os.getenv("DEVICE_PROFILE_1", "").strip(),
            os.getenv("DEVICE_PROFILE_2", "").strip(),
        ]
        # Mendukung DEVICE_PROFILE_3, dst. jika ditambahkan di .env
        for key, val in sorted(os.environ.items()):
            if key.startswith("DEVICE_PROFILE_") and key not in ("DEVICE_PROFILE_1", "DEVICE_PROFILE_2"):
                v = val.strip()
                if v and v not in profiles:
                    profiles.append(v)

        profile_ids = [p for p in profiles if p]
        if not profile_ids:
            raise ValueError("DEVICE_PROFILE_1 / DEVICE_PROFILE_2 belum diisi di .env")

        threshold = int(
            os.getenv(
                "OFFLINE_THRESHOLD_SECONDS",
                os.getenv("COOLDOWN_SECONDS", os.getenv("REPORT_INTERVAL_SECONDS", "600")),
            )
        )
        check_interval = int(
            os.getenv(
                "CHECK_INTERVAL_SECONDS",
                os.getenv("POLL_INTERVAL_SECONDS", "30"),
            )
        )

        return cls(
            tb_url=os.environ["TB_URL"].strip().rstrip("/"),
            tb_user=os.environ["TB_USER"].strip(),
            tb_pass=os.environ["TB_PASS"],
            profile_ids=profile_ids,
            telemetry_key=os.getenv("TELEMETRY_KEY", "acPT").strip(),
            offline_threshold_seconds=threshold,
            poll_interval=int(os.getenv("POLL_INTERVAL_SECONDS", "3")),
            check_interval=max(1, check_interval),
            max_workers=int(os.getenv("MAX_WORKERS", "10")),
            state_file=os.getenv("STATE_FILE", "device_last_telemetry.json").strip(),
            telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip(),
            telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip(),
            wa_api_url=os.getenv("WA_API_URL", "").strip(),
            wa_api_key=os.getenv("WA_API_KEY", "").strip(),
            wa_sender=os.getenv("WA_SENDER", "").strip(),
            wa_recipient=os.getenv("WA_RECIPIENT", "").strip(),
        )


class ThingsBoardClient:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.session = requests.Session()
        self.token: Optional[str] = None
        self.token_acquired_at: float = 0.0
        self.token_ttl: float = 7200.0

    def login(self) -> None:
        url = f"{self.cfg.tb_url}/api/auth/login"
        resp = self.session.post(
            url,
            json={"username": self.cfg.tb_user, "password": self.cfg.tb_pass},
            timeout=15,
        )
        resp.raise_for_status()
        self.token = resp.json()["token"]
        self.token_acquired_at = time.monotonic()
        logger.info("Authenticated with ThingsBoard successfully.")

    def _headers(self) -> Dict[str, str]:
        if not self.token or (time.monotonic() - self.token_acquired_at) >= self.token_ttl:
            self.login()
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/json",
        }

    def _request_with_reauth(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        url = f"{self.cfg.tb_url}{path}"
        resp = self.session.request(method, url, headers=self._headers(), timeout=20, **kwargs)
        if resp.status_code in (401, 403):
            logger.warning("Token expired/rejected (%s), logging in again...", resp.status_code)
            self.login()
            resp = self.session.request(method, url, headers=self._headers(), timeout=20, **kwargs)
        resp.raise_for_status()
        return resp

    def get_devices_by_profile(self, profile_id: str) -> List[Dict[str, str]]:
        allowed_profiles = set(self.cfg.profile_ids)
        devices: List[Dict[str, str]] = []
        page = 0
        page_size = 100
        use_device_infos = True

        while True:
            params = {
                "pageSize": page_size,
                "page": page,
                "deviceProfileId": profile_id,
                "sortProperty": "name",
                "sortOrder": "ASC",
            }
            path = "/api/tenant/deviceInfos" if use_device_infos else "/api/tenant/devices"
            try:
                resp = self._request_with_reauth("GET", path, params=params)
            except requests.HTTPError as exc:
                if use_device_infos and exc.response is not None and exc.response.status_code in (400, 404):
                    use_device_infos = False
                    continue
                raise

            payload = resp.json()
            data = payload.get("data", [])
            for item in data:
                item_profile_id = (item.get("deviceProfileId") or {}).get("id")
                if item_profile_id and item_profile_id != profile_id:
                    continue
                if item_profile_id and item_profile_id not in allowed_profiles:
                    continue

                dev_id = (item.get("id") or {}).get("id")
                name = item.get("name") or dev_id
                if dev_id:
                    devices.append({"id": dev_id, "name": str(name), "profile_id": profile_id})

            if not payload.get("hasNext"):
                break
            page += 1

        return devices

    def get_site_name(self, device_id: str) -> str:
        params = {"keys": "siteName"}
        items: Any = []
        try:
            resp = self._request_with_reauth(
                "GET",
                f"/api/plugins/telemetry/DEVICE/{device_id}/values/attributes/SERVER_SCOPE",
                params=params,
            )
            items = resp.json()
        except requests.HTTPError:
            try:
                resp = self._request_with_reauth(
                    "GET",
                    f"/api/plugins/telemetry/DEVICE/{device_id}/values/attributes",
                    params=params,
                )
                items = resp.json()
            except requests.HTTPError:
                return "-"

        if isinstance(items, list):
            for row in items:
                if row.get("key") == "siteName":
                    val = row.get("value")
                    if val is not None and str(val).strip():
                        return str(val).strip()
        return "-"

    def get_latest_telemetry_ts(self, device_id: str, key: str) -> Optional[int]:
        params = {"keys": key, "limit": 1}
        resp = self._request_with_reauth(
            "GET",
            f"/api/plugins/telemetry/DEVICE/{device_id}/values/timeseries",
            params=params,
        )
        data = resp.json()
        points = data.get(key) or []
        if not points:
            return None

        latest = points[0]
        ts = latest.get("ts")
        val = latest.get("value")
        if ts is None or val is None or str(val).strip() == "":
            return None
        return int(ts)


def format_down_time_wib(ts_ms: int) -> str:
    dt = datetime.datetime.fromtimestamp(ts_ms / 1000.0, tz=WIB)
    return dt.strftime("%a %b %d %Y %H:%M:%S WIB")


def format_iso_wib(dt: datetime.datetime) -> str:
    return dt.astimezone(WIB).strftime("%Y-%m-%d %H:%M:%S WIB")


def load_state(state_file: str) -> Dict[str, Dict[str, Any]]:
    if not os.path.exists(state_file):
        return {}
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if isinstance(raw, dict):
            devices = raw.get("devices", raw)
            if isinstance(devices, dict):
                return devices
    except Exception as exc:
        logger.warning("Failed to load state file %s: %s", state_file, exc)
    return {}


def save_state_atomic(state_file: str, devices_state: Dict[str, Dict[str, Any]]) -> None:
    folder = os.path.dirname(os.path.abspath(state_file))
    os.makedirs(folder, exist_ok=True)
    payload = {
        "updated_at_wib": format_iso_wib(datetime.datetime.now(WIB)),
        "devices": devices_state,
    }
    fd, tmp_path = tempfile.mkstemp(prefix=".tb_state_", suffix=".json", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp_path, state_file)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def build_down_message(name: str, site_name: str, last_ts_ms: Optional[int], threshold_sec: int) -> str:
    minutes = max(1, threshold_sec // 60)
    down_at = format_down_time_wib(last_ts_ms) if last_ts_ms is not None else "Belum pernah ada data"
    return (
        "🚨 BRKS DEVICE DOWN 🚨 \n\n"
        f"Device: {name}\n"
        "Alarm: DEVICE OFFLINE\n"
        f"Down At: {down_at}\n\n"
        f"Device tidak mengirim data lebih dari {minutes} menit."
    )


def build_up_message(name: str, site_name: str, back_at_dt: datetime.datetime) -> str:
    return (
        "✅ BRKS DEVICE UP ✅\n\n"
        f"Device: {name}\n"
        "Status: UP\n"
        f"Back At: {format_iso_wib(back_at_dt)}"
    )


def normalize_phone(phone: str) -> str:
    digits = "".join(ch for ch in phone if ch.isdigit())
    if digits.startswith("0"):
        return "62" + digits[1:]
    return digits


def send_telegram(cfg: Config, text: str) -> None:
    if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
        return
    url = f"https://api.telegram.org/bot{cfg.telegram_bot_token}/sendMessage"
    for i in range(0, len(text), 4000):
        chunk = text[i : i + 4000]
        resp = requests.post(
            url,
            json={"chat_id": cfg.telegram_chat_id, "text": chunk},
            timeout=15,
        )
        resp.raise_for_status()
    logger.info("Sent Telegram alert to chat_id=%s", cfg.telegram_chat_id)


def send_whatsapp_fonnte(cfg: Config, text: str) -> None:
    if not cfg.wa_api_url or not cfg.wa_recipient:
        return
    target = cfg.wa_recipient if "@g.us" in cfg.wa_recipient else normalize_phone(cfg.wa_recipient)
    headers = {"Authorization": cfg.wa_api_key}
    payload = {
        "target": target,
        "message": text,
        "countryCode": "62",
    }
    resp = requests.post(cfg.wa_api_url, headers=headers, data=payload, timeout=15)
    resp.raise_for_status()
    res = resp.json()
    logger.info("Fonnte response: %s", res)
    if isinstance(res, dict) and res.get("status") is False:
        raise RuntimeError(f"Fonnte failed: {res}")


def dispatch_alert(cfg: Config, message: str) -> None:
    try:
        send_telegram(cfg, message)
    except Exception as exc:
        logger.error("Failed sending Telegram alert: %s", exc)

    try:
        send_whatsapp_fonnte(cfg, message)
    except Exception as exc:
        logger.error("Failed sending WhatsApp alert: %s", exc)


def collect_device_snapshot(client: ThingsBoardClient, dev: Dict[str, str], key: str) -> Dict[str, Any]:
    site_name = client.get_site_name(dev["id"])
    last_ts_ms = client.get_latest_telemetry_ts(dev["id"], key)
    return {
        "id": dev["id"],
        "name": dev["name"],
        "profile_id": dev["profile_id"],
        "site_name": site_name,
        "last_ts_ms": last_ts_ms,
    }


def evaluate_and_notify(cfg: Config, client: ThingsBoardClient, state: Dict[str, Dict[str, Any]]) -> None:
    seen_ids = set()
    devices: List[Dict[str, str]] = []
    for profile_id in cfg.profile_ids:
        for d in client.get_devices_by_profile(profile_id):
            if d["id"] not in seen_ids:
                seen_ids.add(d["id"])
                devices.append(d)

    snapshots: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=cfg.max_workers) as pool:
        futures = {
            pool.submit(collect_device_snapshot, client, dev, cfg.telemetry_key): dev
            for dev in devices
        }
        for future in as_completed(futures):
            dev = futures[future]
            try:
                snapshots.append(future.result())
            except Exception as exc:
                logger.error("Failed fetching telemetry for %s (%s): %s", dev["name"], dev["id"], exc)

    snapshots.sort(key=lambda x: x["name"].lower())
    now_dt = datetime.datetime.now(WIB)
    now_ms = int(now_dt.timestamp() * 1000)
    threshold_ms = cfg.offline_threshold_seconds * 1000
    state_changed = False

    for snap in snapshots:
        dev_id = snap["id"]
        name = snap["name"]
        site_name = snap["site_name"] if snap["site_name"] != "-" else state.get(dev_id, {}).get("site_name", "-")
        last_ts_ms = snap["last_ts_ms"]

        prev = state.get(dev_id, {})
        prev_last_ts_ms = prev.get("last_ts_ms")
        prev_alerted_down = bool(prev.get("alerted_down", False))
        effective_ts_ms = last_ts_ms if last_ts_ms is not None else prev_last_ts_ms

        if effective_ts_ms is None:
            is_stale = True
        else:
            is_stale = (now_ms - effective_ts_ms) > threshold_ms

        # Simpan nama, site, dan waktu last telemetry ke state
        new_entry = {
            "name": name,
            "site_name": site_name,
            "last_ts_ms": effective_ts_ms,
            "last_telemetry_wib": format_down_time_wib(effective_ts_ms) if effective_ts_ms is not None else None,
            "status": "OFFLINE" if is_stale else "ONLINE",
            "alerted_down": prev_alerted_down,
        }

        # Transisi ke OFFLINE (kirim 1x saja)
        if is_stale and not prev_alerted_down:
            msg = build_down_message(name, site_name, effective_ts_ms, cfg.offline_threshold_seconds)
            logger.warning("DEVICE DOWN: %s (%s) last_ts=%s", name, site_name, new_entry["last_telemetry_wib"])
            dispatch_alert(cfg, msg)
            new_entry["alerted_down"] = True
            new_entry["down_alerted_at_wib"] = format_iso_wib(now_dt)
            state_changed = True

        # Transisi kembali UP setelah sebelumnya diinfokan OFFLINE
        elif not is_stale and prev_alerted_down:
            msg = build_up_message(name, site_name, now_dt)
            logger.info("DEVICE UP: %s (%s) back_at=%s", name, site_name, format_iso_wib(now_dt))
            dispatch_alert(cfg, msg)
            new_entry["alerted_down"] = False
            new_entry["up_alerted_at_wib"] = format_iso_wib(now_dt)
            state_changed = True

        if prev != new_entry:
            state[dev_id] = new_entry
            state_changed = True

    if state_changed:
        save_state_atomic(cfg.state_file, state)


def run_service(cfg: Config) -> None:
    client = ThingsBoardClient(cfg)
    client.login()

    state = load_state(cfg.state_file)
    last_check_at: float = 0.0

    logger.info(
        "Starting telemetry monitor (profiles=%s, key=%s, threshold=%ss, check_interval=%ss, state=%s)...",
        cfg.profile_ids,
        cfg.telemetry_key,
        cfg.offline_threshold_seconds,
        cfg.check_interval,
        cfg.state_file,
    )

    while True:
        now = time.monotonic()
        if last_check_at == 0.0 or (now - last_check_at) >= cfg.check_interval:
            try:
                evaluate_and_notify(cfg, client, state)
                last_check_at = time.monotonic()
            except Exception as exc:
                logger.exception("Error evaluating device telemetry: %s", exc)

        time.sleep(cfg.poll_interval)


if __name__ == "__main__":
    config = Config.from_env()
    run_service(config)