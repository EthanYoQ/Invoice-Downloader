import base64
import ctypes
import hashlib
import json
import os
import sys
from ctypes import wintypes


APP_DIR_NAME = "InvoiceFlowAI"
LEGACY_APP_DIR_NAMES = (
    " ".join(("InvoiceFlowAI", "External", "Test")),
)
SETTINGS_FILE_NAME = "user_settings.json"
SENSITIVE_KEYS = {"auth_code", "api_key"}
DEFAULT_OUTPUT_DIR_NAME = "发票整理"
DEFAULT_GLM_PROFILE_LIMITS = {"ocr": 2, "text": 4, "vision_quality": 2}
# 旧版本把当时的默认值整组写进了设置文件，原样等于它说明用户没有改过，读取时换成新默认值。
LEGACY_DEFAULT_GLM_PROFILE_LIMITS = {"ocr": 2, "text": 2, "vision_quality": 2}
DEFAULT_GLM_MODEL_CANDIDATES = {
    "text": [],
    "vision_quality": [],
}


def _is_macos():
    return sys.platform == "darwin"


class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _appdata_root():
    if _is_macos():
        return os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    return os.getenv("APPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Roaming")


def _localappdata_root():
    if _is_macos():
        return os.path.join(os.path.expanduser("~"), "Library", "Caches")
    return os.getenv("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")


def _settings_dir_for(app_dir_name):
    settings_dir = os.path.join(_appdata_root(), app_dir_name)
    os.makedirs(settings_dir, exist_ok=True)
    return settings_dir


def get_settings_dir():
    return _settings_dir_for(APP_DIR_NAME)


def get_settings_path():
    return os.path.join(get_settings_dir(), SETTINGS_FILE_NAME)


def get_legacy_settings_paths():
    paths = []
    for app_dir_name in LEGACY_APP_DIR_NAMES:
        settings_path = os.path.join(_appdata_root(), app_dir_name, SETTINGS_FILE_NAME)
        if os.path.exists(settings_path):
            paths.append(settings_path)
    return paths


def get_runtime_data_dir():
    runtime_dir = os.path.join(_localappdata_root(), APP_DIR_NAME)
    os.makedirs(runtime_dir, exist_ok=True)
    return runtime_dir


def get_runtime_diagnostics_dir():
    diagnostics_dir = os.path.join(get_runtime_data_dir(), "diagnostics")
    os.makedirs(diagnostics_dir, exist_ok=True)
    return diagnostics_dir


def get_packaged_diagnostics_dir():
    packaged_dir = os.path.join(get_runtime_diagnostics_dir(), "packaged_5p")
    os.makedirs(packaged_dir, exist_ok=True)
    return packaged_dir


def get_default_debug_trace_path():
    return os.path.join(get_runtime_diagnostics_dir(), "debug_trace.jsonl")


def ensure_directory(path):
    resolved = os.path.abspath(str(path or "").strip())
    if not resolved:
        raise ValueError("Path is required")
    os.makedirs(resolved, exist_ok=True)
    return resolved


def get_default_save_path():
    desktop_path = os.path.join(os.path.expanduser("~"), "Desktop")
    return os.path.join(desktop_path, DEFAULT_OUTPUT_DIR_NAME)


def get_output_state_dir(output_path):
    normalized_output_path = os.path.normcase(
        os.path.abspath(str(output_path or get_default_save_path()).strip())
    )
    digest = hashlib.sha256(normalized_output_path.encode("utf-8")).hexdigest()[:16]
    return ensure_directory(os.path.join(get_settings_dir(), "state", "output_scoped", digest))


def _blob_from_bytes(raw_bytes):
    if raw_bytes is None:
        raw_bytes = b""
    buffer = ctypes.create_string_buffer(raw_bytes)
    blob = DATA_BLOB(len(raw_bytes), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    return blob, buffer


def _protect_bytes(raw_bytes):
    if os.name != "nt":
        return raw_bytes

    in_blob, in_buffer = _blob_from_bytes(raw_bytes)
    out_blob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        APP_DIR_NAME,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def _unprotect_bytes(raw_bytes):
    if os.name != "nt":
        return raw_bytes

    in_blob, in_buffer = _blob_from_bytes(raw_bytes)
    out_blob = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()

    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def _protect_text(value):
    protected = _protect_bytes(str(value or "").encode("utf-8"))
    return base64.b64encode(protected).decode("ascii")


def _unprotect_text(value):
    if not value:
        return ""
    raw_bytes = base64.b64decode(value.encode("ascii"))
    return _unprotect_bytes(raw_bytes).decode("utf-8")


def _macos_keychain_service(settings_path, key):
    path_digest = hashlib.sha256(
        os.path.abspath(str(settings_path)).encode("utf-8")
    ).hexdigest()
    return f"{APP_DIR_NAME}/{path_digest}/{key}"


def _macos_keyring():
    try:
        import keyring
    except ImportError as exc:
        raise RuntimeError("macOS Keychain support is unavailable") from exc
    return keyring


def _store_macos_keychain_secret(settings_path, key, value):
    service = _macos_keychain_service(settings_path, key)
    _macos_keyring().set_password(service, APP_DIR_NAME, str(value or ""))
    return f"keychain:{service}"


def _load_macos_keychain_secret(marker):
    service = str(marker or "").removeprefix("keychain:")
    if not service:
        return ""
    return str(_macos_keyring().get_password(service, APP_DIR_NAME) or "")


def _delete_macos_keychain_secret(marker):
    service = str(marker or "").removeprefix("keychain:")
    if not service:
        return
    try:
        _macos_keyring().delete_password(service, APP_DIR_NAME)
    except Exception:
        return


class UserSettingsStore:
    def __init__(self, settings_path=None):
        self.settings_path = settings_path or get_settings_path()
        self._fallback_paths = [path for path in get_legacy_settings_paths() if os.path.abspath(path) != os.path.abspath(self.settings_path)]

    def load(self):
        for candidate_path in [self.settings_path, *self._fallback_paths]:
            if not os.path.exists(candidate_path):
                continue

            try:
                with open(candidate_path, "r", encoding="utf-8") as handle:
                    payload = json.load(handle)
            except Exception:
                continue

            values = dict(payload.get("values") or {})
            protected = dict(payload.get("protected") or {})
            for key, encoded in protected.items():
                try:
                    if _is_macos() and str(encoded).startswith("keychain:"):
                        values[key] = _load_macos_keychain_secret(encoded)
                    else:
                        values[key] = _unprotect_text(encoded)
                except Exception:
                    values[key] = ""
            if values.get("glm_profile_limits") == LEGACY_DEFAULT_GLM_PROFILE_LIMITS:
                values["glm_profile_limits"] = dict(DEFAULT_GLM_PROFILE_LIMITS)
            return values
        return {}

    def save(self, settings):
        os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
        payload = {"version": 1, "values": {}, "protected": {}}

        for key, value in dict(settings or {}).items():
            clean_value = value if value is not None else ""
            if key in SENSITIVE_KEYS:
                if _is_macos():
                    payload["protected"][key] = _store_macos_keychain_secret(
                        self.settings_path, key, clean_value
                    )
                else:
                    payload["protected"][key] = _protect_text(clean_value)
            else:
                payload["values"][key] = clean_value

        temp_path = f"{self.settings_path}.tmp"
        with open(temp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(temp_path, self.settings_path)
        return self.settings_path

    def clear(self):
        if _is_macos() and os.path.exists(self.settings_path):
            try:
                with open(self.settings_path, "r", encoding="utf-8") as handle:
                    protected = dict((json.load(handle).get("protected") or {}))
            except Exception:
                protected = {}
            for marker in protected.values():
                if str(marker).startswith("keychain:"):
                    _delete_macos_keychain_secret(marker)
        if os.path.exists(self.settings_path):
            os.remove(self.settings_path)
