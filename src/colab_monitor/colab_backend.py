"""Pure-Python cross-platform Google Colab REST & OAuth2 backend."""

from __future__ import annotations

import json
import os
import re
import threading
import uuid
import webbrowser
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import quote

import requests
from colab_cli import auth as colab_auth
from colab_cli.client import (
    COLAB_XSRF_TOKEN_HEADER,
    TUN_ENDPOINT,
    XSSI_PREFIX,
    Accelerator,
    Assignment,
    Client,
    ColabRequestError,
    GetAssignmentResponse,
    PostAssignmentResponse,
    Prod,
    Shape,
    TooManyAssignmentsError,
    Variant,
    resolve_assign_shape,
    shape_display_label,
)
from colab_cli.utils import get_status_code
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

from colab_monitor.paths import get_config_dir, resource_path

GPU_TARGETS = frozenset({"H100", "A100", "G4", "L4", "T4"})
TPU_TARGETS = frozenset({"V6E1", "V5E1"})
SUPPORTED_TARGETS = GPU_TARGETS | TPU_TARGETS
MULTI_SHAPE_TARGETS = frozenset({"A100", "T4"})
SINGLE_SHAPE_TARGETS = SUPPORTED_TARGETS - MULTI_SHAPE_TARGETS

REGION_CODES = {
    "ase1": "asia-east1",
    "ass1": "asia-southeast1",
    "ane1": "asia-northeast1",
    "ane2": "asia-northeast2",
    "use1": "us-east1",
    "use4": "us-east4",
    "usc1": "us-central1",
    "usw1": "us-west1",
    "usw4": "us-west4",
    "euw1": "europe-west1",
    "euw4": "europe-west4",
}


class AuthenticationRequiredError(PermissionError):
    """Raised when no valid Google OAuth2 credentials are available."""


def parse_targets(raw: str) -> list[str]:
    """Parse and validate comma-separated accelerator targets in priority order."""
    targets: list[str] = []
    seen: set[str] = set()
    for item in raw.split(","):
        norm = item.strip().upper()
        if not norm:
            continue
        if norm not in SUPPORTED_TARGETS:
            supported = ", ".join(sorted(SUPPORTED_TARGETS))
            raise ValueError(f"Unsupported target {item!r}. Supported: {supported}")
        if norm not in seen:
            seen.add(norm)
            targets.append(norm)
    if not targets:
        raise ValueError("At least one target accelerator must be specified.")
    return targets


def extract_region(endpoint: str) -> str:
    """Infer approximate GCP region from a Colab runtime endpoint string."""
    lower = (endpoint or "").lower()
    match = re.search(r"-(a[ns]e\d|ass\d|us[cew]\d|euw\d)", lower)
    if not match:
        return ""
    return REGION_CODES.get(match.group(1), "")


def build_colab_browser_url(
    endpoint: str, host: str = "https://colab.research.google.com"
) -> str:
    """Build a direct browser URL that attaches to an existing Colab runtime."""
    base_host = host.rstrip("/")
    path = f"{TUN_ENDPOINT}/{endpoint}"
    encoded_path = quote(path, safe="")
    return f"{base_host}/notebooks/empty.ipynb?dbu={encoded_path}#datalabBackendUrl={base_host}{path}"


def summarize_detail(text: str, limit: int = 220) -> str:
    """Compact multi-line error/output text into a single readable line."""
    compact = " | ".join(line.strip() for line in (text or "").splitlines() if line.strip())
    if len(compact) > limit:
        return compact[: limit - 3] + "..."
    return compact


def resolve_runtime_options(
    target: str, *, high_mem: bool = False
) -> tuple[Variant, Accelerator, Shape]:
    """Map target string to Colab client Variant, Accelerator, and Shape."""
    norm = target.strip().upper()
    if norm in TPU_TARGETS:
        variant = Variant.TPU
        accelerator = Accelerator(norm)
    elif norm in GPU_TARGETS:
        variant = Variant.GPU
        accelerator = Accelerator(norm)
    else:
        raise ValueError(f"Unsupported target: {target}")
    shape = Shape.HIGH_RAM if (high_mem and norm in MULTI_SHAPE_TARGETS) else Shape.STANDARD
    return variant, accelerator, shape


def load_oauth_client_config(custom_path: Path | None = None) -> dict[str, Any]:
    """Load OAuth2 client config from user override, colab_cli resources, or frozen bundle."""
    override = custom_path or Path(os.path.expanduser("~/.colab-cli-oauth-config.json"))
    if override.is_file():
        return json.loads(override.read_text(encoding="utf-8"))

    try:
        res = resources.files("colab_cli").joinpath("oauth_config.json")
        if res.is_file():
            return json.loads(res.read_text(encoding="utf-8"))
    except Exception:
        pass

    frozen_candidate = resource_path("colab_cli", "oauth_config.json")
    if frozen_candidate.is_file():
        return json.loads(frozen_candidate.read_text(encoding="utf-8"))

    raise FileNotFoundError(
        "Could not locate oauth_config.json in ~/.colab-cli-oauth-config.json or colab_cli resources."
    )


def _strip_xssi(body: str) -> str:
    if body.startswith(XSSI_PREFIX):
        return body[len(XSSI_PREFIX) :]
    return body


def _read_cli_session_names() -> dict[str, str]:
    """Read optional friendly names from ~/.config/colab-cli/sessions.json (read-only)."""
    path = Path(os.path.expanduser("~/.config/colab-cli/sessions.json"))
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}
    by_endpoint: dict[str, str] = {}
    for name, item in raw.items():
        if isinstance(item, dict) and item.get("endpoint"):
            by_endpoint[str(item["endpoint"])] = str(item.get("name") or name)
    return by_endpoint


class ColabBackend:
    """Cross-platform Colab REST & OAuth2 client using OS keyring with file fallback."""

    def __init__(
        self,
        *,
        config_dir: Path | None = None,
        oauth_config_path: Path | None = None,
    ):
        self._lock = threading.RLock()
        self._config_dir = config_dir or get_config_dir()
        self._fallback_token_path = self._config_dir / "token.json"
        self._oauth_config_path = oauth_config_path
        self._pending_flow: InstalledAppFlow | None = None
        self._pending_auth_url: str = ""
        self._cached_email: str = ""
        self._cached_token_marker: str = ""
        self._storage_mode: str = "none"

    def _load_credentials(self) -> tuple[Credentials | None, str]:
        """Load credentials from OS keyring first, then fallback token file."""
        token_json: str | None = None
        storage = "none"

        try:
            token_json = colab_auth._get_token_from_keyring()
            if token_json:
                storage = "keyring"
        except Exception:
            token_json = None

        if not token_json and self._fallback_token_path.is_file():
            try:
                token_json = self._fallback_token_path.read_text(encoding="utf-8")
                if token_json:
                    storage = "file"
            except OSError:
                token_json = None

        if not token_json:
            return None, "none"

        try:
            creds = Credentials.from_authorized_user_info(json.loads(token_json))
        except Exception:
            return None, storage

        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    storage = self._save_credentials(creds)
                except Exception as exc:
                    raise AuthenticationRequiredError(
                        f"Google 登录凭证刷新失败，请重新登录: {exc}"
                    ) from exc
            else:
                return None, storage

        return creds, storage

    def _save_credentials(self, creds: Credentials) -> str:
        """Persist credentials to OS keyring, falling back to a private config file."""
        payload = creds.to_json()
        try:
            colab_auth._save_token_to_keyring(payload)
            if self._fallback_token_path.exists():
                try:
                    self._fallback_token_path.unlink()
                except OSError:
                    pass
            self._storage_mode = "keyring"
            return "keyring"
        except Exception:
            self._config_dir.mkdir(parents=True, exist_ok=True)
            self._fallback_token_path.write_text(payload, encoding="utf-8")
            if os.name == "posix":
                try:
                    os.chmod(self._fallback_token_path, 0o600)
                except OSError:
                    pass
            self._storage_mode = "file"
            return "file"

    def _get_authorized_session(self) -> AuthorizedSession:
        with self._lock:
            creds, storage = self._load_credentials()
            self._storage_mode = storage
            if not creds:
                raise AuthenticationRequiredError("尚未登录 Google 账号，请先在右上角点击登录。")
            return AuthorizedSession(creds)

    def _build_client(self) -> Client:
        session = self._get_authorized_session()
        return Client(env=Prod(), session=session)

    def get_auth_status(self, *, fetch_profile: bool = True) -> dict[str, Any]:
        """Return current authentication state and user email if available."""
        with self._lock:
            try:
                creds, storage = self._load_credentials()
                self._storage_mode = storage
            except AuthenticationRequiredError as exc:
                self._cached_email = ""
                self._cached_token_marker = ""
                return {
                    "authenticated": False,
                    "email": "",
                    "storage": "none",
                    "error": str(exc),
                }

            if not creds:
                self._cached_email = ""
                self._cached_token_marker = ""
                return {
                    "authenticated": False,
                    "email": "",
                    "storage": "none",
                    "error": "",
                }

            marker = str(creds.refresh_token or creds.token or "")
            email = self._cached_email if marker == self._cached_token_marker else ""
            if fetch_profile and not email:
                try:
                    resp = AuthorizedSession(creds).get(
                        "https://www.googleapis.com/oauth2/v2/userinfo",
                        timeout=10,
                    )
                    if resp.ok:
                        email = str(resp.json().get("email") or "")
                        self._cached_email = email
                        self._cached_token_marker = marker
                except Exception:
                    pass

            return {
                "authenticated": True,
                "email": email,
                "storage": storage,
                "error": "",
            }

    def start_oauth_login(self, *, open_browser: bool = False) -> dict[str, str]:
        """Create a Google OAuth2 authorization URL and optionally open the browser."""
        client_config = load_oauth_client_config(self._oauth_config_path)
        flow = InstalledAppFlow.from_client_config(client_config, colab_auth.PUBLIC_SCOPES)
        flow.redirect_uri = colab_auth.REMOTE_REDIRECT_URI
        auth_url, _ = flow.authorization_url(prompt="consent", token_usage="remote")

        with self._lock:
            self._pending_flow = flow
            self._pending_auth_url = auth_url

        if open_browser:
            try:
                webbrowser.open(auth_url)
            except Exception:
                pass

        return {"auth_url": auth_url}

    def complete_oauth_login(self, code: str) -> dict[str, Any]:
        """Exchange the user-pasted authorization code for OAuth2 credentials."""
        cleaned = (code or "").strip()
        if not cleaned:
            raise ValueError("授权码不能为空，请粘贴 Google 页面显示的授权码。")

        with self._lock:
            flow = self._pending_flow
            if flow is None:
                raise RuntimeError("尚未生成登录链接，请先点击“打开 Google 授权页”。")
            flow.oauth2session.scope = None
            try:
                token = flow.fetch_token(code=cleaned)
            except Exception as exc:
                raise ValueError(f"授权码无效或已过期，请重新打开授权页获取: {exc}") from exc
            flow.oauth2session.scope = token.get("scope")
            creds = flow.credentials
            self._save_credentials(creds)
            self._pending_flow = None
            self._pending_auth_url = ""
            self._cached_email = ""
            self._cached_token_marker = ""

        return self.get_auth_status(fetch_profile=True)

    def logout(self) -> dict[str, Any]:
        """Clear stored OAuth2 credentials from keyring and fallback storage."""
        with self._lock:
            self._pending_flow = None
            self._pending_auth_url = ""
            self._cached_email = ""
            self._cached_token_marker = ""
            self._storage_mode = "none"

            try:
                colab_auth.clear_oauth_token()
            except Exception:
                pass

            if self._fallback_token_path.exists():
                try:
                    self._fallback_token_path.unlink()
                except OSError:
                    pass

        return {
            "authenticated": False,
            "email": "",
            "storage": "none",
            "error": "",
        }

    def get_usage(self) -> dict[str, Any]:
        """Query account compute units, usage rate, and eligible GPU/TPU lists."""
        session = self._get_authorized_session()
        env = Prod()
        url = f"{env.domain}{TUN_ENDPOINT}/ccu-info"
        resp = session.get(
            url,
            params={"authuser": "0"},
            headers={
                "Accept": "application/json",
                "X-Colab-Client-Agent": "colab-cli",
            },
            timeout=20,
        )
        if resp.status_code in (401, 403):
            raise AuthenticationRequiredError(f"获取账户用量被拒绝 (HTTP {resp.status_code})")
        if not resp.ok:
            raise RuntimeError(f"获取账户用量失败: HTTP {resp.status_code} {resp.reason}")

        payload = json.loads(_strip_xssi(resp.text))
        return {
            "balance_cu": float(payload["currentBalance"]),
            "usage_rate": float(payload["consumptionRateHourly"]),
            "active_sessions": int(payload["assignmentsCount"]),
            "eligible_gpus": [str(x).upper() for x in (payload.get("eligibleGpus") or [])],
            "eligible_tpus": [str(x).upper() for x in (payload.get("eligibleTpus") or [])],
        }

    def list_sessions(self) -> dict[str, dict[str, Any]]:
        """List active Colab runtime assignments keyed by endpoint."""
        client = self._build_client()
        try:
            assignments = client.list_assignments()
        except ColabRequestError as exc:
            status = get_status_code(exc)
            if status in (401, 403):
                raise AuthenticationRequiredError(f"查询活跃会话被拒绝 (HTTP {status})") from exc
            raise

        cli_names = _read_cli_session_names()
        sessions: dict[str, dict[str, Any]] = {}
        for item in assignments:
            endpoint = item.endpoint
            hw = item.accelerator.value
            hardware_label = "CPU" if hw == "NONE" else hw
            variant_label = (
                item.variant.name if hasattr(item.variant, "name") else str(item.variant)
            )
            sessions[endpoint] = {
                "name": cli_names.get(endpoint, "?"),
                "endpoint": endpoint,
                "hardware": hardware_label,
                "shape": shape_display_label(item.machine_shape),
                "variant": variant_label,
                "status": "",
                "region": extract_region(endpoint),
                "browser_url": build_colab_browser_url(endpoint),
            }
        return sessions

    def allocate_runtime(
        self,
        target: str,
        *,
        high_mem: bool = False,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        """Run a single non-retried runtime allocation attempt against Colab."""
        client = self._build_client()
        variant, accelerator, shape = resolve_runtime_options(target, high_mem=high_mem)
        nbh = uuid.uuid4()

        try:
            get_url = client._build_assign_url(nbh, variant, accelerator, shape)
            get_res = client._issue_request(
                get_url,
                schema=GetAssignmentResponse | Assignment,
                timeout=float(timeout),
            )
            if isinstance(get_res, Assignment):
                return {
                    "status": "AVAILABLE",
                    "endpoint": get_res.endpoint,
                    "browser_url": build_colab_browser_url(get_res.endpoint),
                    "detail": f"Assigned existing runtime {get_res.endpoint}",
                }

            post_url = client._build_assign_url(nbh, variant, accelerator, shape)
            post_res = client._issue_request(
                post_url,
                method="POST",
                headers={COLAB_XSRF_TOKEN_HEADER["key"]: get_res.token},
                schema=PostAssignmentResponse,
                timeout=float(timeout),
            )
            return {
                "status": "AVAILABLE",
                "endpoint": post_res.endpoint,
                "browser_url": build_colab_browser_url(post_res.endpoint),
                "detail": f"Session READY ({post_res.endpoint})",
            }
        except requests.exceptions.ReadTimeout:
            return {
                "status": "TIMEOUT",
                "endpoint": "",
                "browser_url": "",
                "detail": f"Allocation request for {target} timed out after {timeout}s.",
            }
        except requests.exceptions.RequestException as exc:
            return {
                "status": "ERROR",
                "endpoint": "",
                "browser_url": "",
                "detail": summarize_detail(str(exc)),
            }
        except TooManyAssignmentsError as exc:
            return {
                "status": "LIMIT_412",
                "endpoint": "",
                "browser_url": "",
                "detail": f"Too many active assignments or capacity limit (412): {summarize_detail(str(exc))}",
            }
        except ColabRequestError as exc:
            code = get_status_code(exc)
            body = summarize_detail(exc.response_body or str(exc))
            if code in (401, 403):
                return {
                    "status": "AUTH_ERROR",
                    "endpoint": "",
                    "browser_url": "",
                    "detail": f"HTTP {code}: {body}",
                }
            if code == 412:
                return {
                    "status": "LIMIT_412",
                    "endpoint": "",
                    "browser_url": "",
                    "detail": f"HTTP 412 precondition failed: {body}",
                }
            if code == 400:
                return {
                    "status": "REJECTED_400",
                    "endpoint": "",
                    "browser_url": "",
                    "detail": f"Backend rejected {target} (HTTP 400): {body}",
                }
            if code in (502, 503, 504):
                return {
                    "status": "UNAVAILABLE_503",
                    "endpoint": "",
                    "browser_url": "",
                    "detail": f"Backend returned HTTP {code} while allocating {target}",
                }
            return {
                "status": "ERROR",
                "endpoint": "",
                "browser_url": "",
                "detail": f"HTTP {code}: {body}",
            }

    def stop_runtime(self, endpoint: str) -> tuple[bool, str]:
        """Release/unassign a Colab runtime by endpoint ID."""
        ep = (endpoint or "").strip()
        if not ep:
            return False, "Missing endpoint identifier."

        try:
            client = self._build_client()
            client.unassign(ep)
            return True, f"Stopped {ep}"
        except ColabRequestError as exc:
            return False, summarize_detail(f"HTTP {get_status_code(exc)}: {exc}")
        except Exception as exc:
            return False, summarize_detail(str(exc))
