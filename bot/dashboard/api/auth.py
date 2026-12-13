from __future__ import annotations

from dataclasses import dataclass

import jwt
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, Response

from bot.core.workspace import API_KEY_USERNAME_PREFIX
from bot.dashboard.responses import ApiError
from bot.dashboard.schemas import (
    AccountUpdateRequest,
    AuthSetupRequest,
    LoginRequest,
    TotpSetupRequest,
)
from bot.dashboard.services.api_key_service import ApiKeyService
from bot.dashboard.services.auth_service import (
    ALL_OPEN_API_SCOPES,
    DASHBOARD_JWT_COOKIE_MAX_AGE,
    DASHBOARD_JWT_COOKIE_NAME,
    DEFAULT_OPEN_API_SCOPES,
    OPEN_API_SCOPE_INCLUDES,
    TOTP_TRUSTED_DEVICE_COOKIE_NAME,
    TOTP_TRUSTED_DEVICE_MAX_AGE,
    AuthService,
    AuthServiceResult,
)
from bot.lkm import authz, sso
from bot.lkm.account_auth import auth_mode
from bot.lkm.base_path import dashboard_cookie_path

DESKTOP_SESSION_HEADER = "X-LKMBot-Desktop-Session"

router = APIRouter(tags=["Auth"])


@dataclass(frozen=True)
class AuthContext:
    username: str
    scopes: list[str]
    api_key_id: str | None = None
    via: str = "jwt"
    user_id: str | None = None


@dataclass(frozen=True)
class ScopeDependency:
    """Authenticate a request and expose its API key scope to OpenAPI."""

    scope: str

    async def __call__(self, request: Request) -> AuthContext:
        """Require the configured scope for a request.

        Args:
            request: Current FastAPI request.

        Returns:
            Authentication context for the authorized caller.
        """
        return await require_scope(request, self.scope)


def _extract_raw_api_key(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "").strip()
    scheme, _, credentials = auth_header.partition(" ")
    scheme_lower = scheme.lower()
    if scheme_lower == "bearer" and credentials.strip():
        return None
    if scheme_lower == "apikey" and credentials.strip():
        return credentials.strip()
    if key := request.query_params.get("api_key"):
        return key.strip()
    if key := request.query_params.get("key"):
        return key.strip()
    if key := request.headers.get("X-API-Key"):
        return key.strip()
    return None


def _get_dashboard_state_username(request: Request) -> str | None:
    dashboard_g = getattr(request.state, "dashboard_g", None)
    if dashboard_g is None:
        return None

    username = getattr(dashboard_g, "username", None)
    if username is None and hasattr(dashboard_g, "get"):
        username = dashboard_g.get("username")
    if isinstance(username, str) and username.strip():
        return username
    return None


def _extract_dashboard_jwt(request: Request) -> str | None:
    auth_header = request.headers.get("Authorization", "").strip()
    scheme, _, credentials = auth_header.partition(" ")
    if scheme.lower() == "bearer":
        token = credentials.strip()
        if token:
            return token

    cookie_token = request.cookies.get(DASHBOARD_JWT_COOKIE_NAME, "").strip()
    if cookie_token:
        return cookie_token
    return None


async def require_dashboard_user(request: Request) -> str:
    if username := _get_dashboard_state_username(request):
        return username

    token = _extract_dashboard_jwt(request)
    if not token:
        raise ApiError("未授权", status_code=401)

    try:
        payload = jwt.decode(
            token,
            request.app.state.jwt_secret,
            algorithms=["HS256"],
        )
    except jwt.ExpiredSignatureError as exc:
        raise ApiError("Token 过期", status_code=401) from exc
    except jwt.InvalidTokenError as exc:
        raise ApiError("Token 无效", status_code=401) from exc

    if "token_type" in payload:
        raise ApiError("Token 无效", status_code=401)

    username = payload.get("username")
    if not isinstance(username, str) or not username.strip():
        raise ApiError("Token 无效", status_code=401)
    return username


async def _require_api_key_scope(
    request: Request,
    raw_key: str,
    scope: str,
) -> AuthContext:
    if scope not in ALL_OPEN_API_SCOPES:
        raise ApiError("Insufficient API key scope", status_code=403)

    key_hash = ApiKeyService.hash_key(raw_key)
    api_key = await request.app.state.db.get_active_api_key_by_hash(key_hash)
    if not api_key:
        raise ApiError("Invalid API key", status_code=401)
    scopes = (
        [str(scope) for scope in api_key.scopes]
        if isinstance(api_key.scopes, list)
        else [str(scope) for scope in DEFAULT_OPEN_API_SCOPES]
    )
    if (
        "*" not in scopes
        and scope not in scopes
        and not any(
            scope in OPEN_API_SCOPE_INCLUDES.get(api_key_scope, ())
            for api_key_scope in scopes
        )
    ):
        raise ApiError("Insufficient API key scope", status_code=403)
    await request.app.state.db.touch_api_key(api_key.key_id)
    return AuthContext(
        username=f"{API_KEY_USERNAME_PREFIX}{api_key.key_id}",
        scopes=scopes,
        api_key_id=api_key.key_id,
        via="api_key",
    )


async def require_scope(request: Request, scope: str) -> AuthContext:
    raw_key = _extract_raw_api_key(request)
    if raw_key:
        return await _require_api_key_scope(request, raw_key, scope)

    token = _extract_dashboard_jwt(request)
    if not token:
        raise ApiError("Missing API key", status_code=401)
    try:
        payload = jwt.decode(
            token,
            request.app.state.jwt_secret,
            algorithms=["HS256"],
        )
    except jwt.ExpiredSignatureError as exc:
        raise ApiError("Token expired", status_code=401) from exc
    except jwt.InvalidTokenError as exc:
        auth_header = request.headers.get("Authorization", "").strip()
        scheme, _, credentials = auth_header.partition(" ")
        if scheme.lower() == "bearer" and credentials.strip():
            try:
                return await _require_api_key_scope(request, token, scope)
            except ApiError as api_key_exc:
                raise api_key_exc from exc
        raise ApiError("Invalid token", status_code=401) from exc

    if "token_type" in payload:
        raise ApiError("Invalid token", status_code=401)

    username = payload.get("username")
    if not isinstance(username, str) or not username.strip():
        raise ApiError("Invalid token", status_code=401)
    uid = payload.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        if _local_dev_mode(request):
            return AuthContext(username=username, scopes=["*"], via="jwt")
        raise ApiError("Insufficient permission", status_code=403)
    try:
        snapshot = await authz.resolve_user(uid)
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    permissions = snapshot.get("permissions") or []
    if scope_to_permission(scope) not in permissions:
        raise ApiError("Insufficient permission", status_code=403)
    return AuthContext(username=username, scopes=["*"], via="jwt", user_id=uid)


def scope_to_permission(scope: str) -> str:
    """Map an existing dashboard scope to its auth permission point."""
    return f"bot.dashboard.{scope.replace(':', '.')}"


def _local_dev_mode(request: Request) -> bool:
    """Allow uid-less sessions only for the standalone local panel."""
    service = request.app.state.services.auth
    return auth_mode(service.config) == "local" and sso._load_sso_public_key() is None


async def _current_permissions(request: Request) -> list[str]:
    token = _extract_dashboard_jwt(request)
    if not token:
        raise ApiError("未授权", status_code=401)
    try:
        payload = jwt.decode(token, request.app.state.jwt_secret, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise ApiError("Token 过期", status_code=401) from exc
    except jwt.InvalidTokenError as exc:
        raise ApiError("Token 无效", status_code=401) from exc
    uid = payload.get("uid")
    if not isinstance(uid, str) or not uid.strip():
        if _local_dev_mode(request):
            return ["*"]
        raise ApiError("Insufficient permission", status_code=403)
    try:
        snapshot = await authz.resolve_user(uid)
    except authz.AuthzUnavailable as exc:
        raise ApiError("Authorization unavailable", status_code=503) from exc
    return list(snapshot.get("permissions") or [])


@router.get("/auth/permissions")
async def dashboard_permissions(request: Request) -> dict[str, list[str]]:
    """Expose the panel user's permission points for menu gating."""
    return {"permissions": await _current_permissions(request)}


async def get_auth_service(request: Request) -> AuthService:
    return request.app.state.services.auth


def _payload(payload) -> dict:
    if payload is None:
        return {}
    return payload.model_dump(exclude_none=True)


def _auth_result_payload(result: AuthServiceResult) -> dict:
    data = result.data if result.data is not None else {}
    payload = {
        "status": result.status,
        "message": result.message,
        "data": data,
    }
    if result.status == "error" and result.data is None:
        payload["data"] = None
    return payload


def _use_secure_dashboard_jwt_cookie(request: Request) -> bool:
    adapter = getattr(request.app.state, "dashboard_app_adapter", None)
    adapter_config = getattr(adapter, "config", {}) if adapter is not None else {}
    default_secure = not bool(getattr(adapter, "debug", False)) and not bool(
        getattr(adapter, "testing", False)
    )
    return bool(
        adapter_config.get(
            "DASHBOARD_JWT_COOKIE_SECURE",
            default_secure,
        )
    )


def _set_dashboard_jwt_cookie(
    request: Request,
    response: Response,
    token: str,
) -> None:
    response.set_cookie(
        DASHBOARD_JWT_COOKIE_NAME,
        token,
        max_age=DASHBOARD_JWT_COOKIE_MAX_AGE,
        httponly=True,
        samesite="strict",
        secure=_use_secure_dashboard_jwt_cookie(request),
        path=dashboard_cookie_path(),
    )


def _clear_dashboard_jwt_cookie(request: Request, response: Response) -> None:
    response.delete_cookie(
        DASHBOARD_JWT_COOKIE_NAME,
        httponly=True,
        samesite="strict",
        secure=_use_secure_dashboard_jwt_cookie(request),
        path=dashboard_cookie_path(),
    )


def _set_trusted_device_cookie(
    request: Request,
    response: Response,
    token: str,
) -> None:
    secure = _use_secure_dashboard_jwt_cookie(request)
    # Scope the trusted-device cookie to the login route: the browser must send
    # it back on the next login (so trust actually skips TOTP), but it must not
    # travel to unrelated /api endpoints. LKM only serves the v1 login route.
    response.set_cookie(
        TOTP_TRUSTED_DEVICE_COOKIE_NAME,
        token,
        max_age=TOTP_TRUSTED_DEVICE_MAX_AGE,
        httponly=True,
        samesite="strict",
        secure=secure,
        path=dashboard_cookie_path("/api/v1/auth/login"),
    )
    # Expire the old prefix-scoped cookie so it cannot shadow the login-scoped
    # one (a stale /api/v1/auth cookie would otherwise be sent alongside it).
    response.delete_cookie(
        TOTP_TRUSTED_DEVICE_COOKIE_NAME,
        httponly=True,
        samesite="strict",
        secure=secure,
        path=dashboard_cookie_path("/api/v1/auth"),
    )


def _auth_service_response(
    request: Request,
    result: AuthServiceResult,
) -> JSONResponse:
    response = JSONResponse(
        _auth_result_payload(result),
        status_code=result.status_code,
    )
    if result.jwt_token:
        _set_dashboard_jwt_cookie(request, response, result.jwt_token)
    if result.trusted_device_token:
        _set_trusted_device_cookie(request, response, result.trusted_device_token)
    return response


def _has_auth_credentials(request: Request) -> bool:
    auth_header = request.headers.get("Authorization", "").strip()
    scheme, _, credentials = auth_header.partition(" ")
    return bool(
        (scheme.lower() in {"bearer", "apikey"} and credentials.strip())
        or request.query_params.get("api_key")
        or request.query_params.get("key")
        or request.headers.get("X-API-Key")
    )


async def require_system_scope(request: Request) -> AuthContext:
    return await require_scope(request, "system")


async def optional_system_auth(request: Request) -> AuthContext | None:
    if not _has_auth_credentials(request):
        return None
    return await require_system_scope(request)


async def _login(
    request: Request,
    payload: LoginRequest,
    service: AuthService,
):
    result = await service.login(
        _payload(payload),
        trusted_device_cookie_token=request.cookies.get(
            TOTP_TRUSTED_DEVICE_COOKIE_NAME,
            "",
        ).strip(),
        # Forwarded to AUTH for its login-failure audit when community delegation is enabled.
        ip_address=request.client.host if request.client else "",
    )
    return _auth_service_response(
        request,
        result,
    )


async def _setup_status(service: AuthService):
    return _auth_service_response_from_result(await service.setup_status())


def _auth_service_response_from_result(result: AuthServiceResult) -> JSONResponse:
    return JSONResponse(
        _auth_result_payload(result),
        status_code=result.status_code,
    )


async def _setup(
    request: Request,
    payload: AuthSetupRequest,
    service: AuthService,
    auth: AuthContext | None,
):
    if auth is None:
        result = await service.setup(_payload(payload))
    else:
        result = await service.setup_authenticated(_payload(payload), auth.username)
    return _auth_service_response(
        request,
        result,
    )


async def _totp_setup(
    request: Request,
    payload: TotpSetupRequest | None,
    service: AuthService,
):
    return _auth_service_response(
        request,
        await service.totp_setup(_payload(payload)),
    )


async def _totp_recovery(
    request: Request,
    service: AuthService,
):
    return _auth_service_response(request, await service.totp_recovery())


async def _update_account(
    request: Request,
    payload: AccountUpdateRequest,
    service: AuthService,
):
    return _auth_service_response(
        request,
        await service.edit_account(_payload(payload)),
    )


@router.post("/auth/login")
async def login(
    request: Request,
    payload: LoginRequest,
    service: AuthService = Depends(get_auth_service),
):
    return await _login(request, payload, service)


@router.post("/auth/desktop-session", include_in_schema=False)
async def desktop_session(
    request: Request,
    service: AuthService = Depends(get_auth_service),
):
    result = await service.desktop_session(
        request.headers.get(DESKTOP_SESSION_HEADER),
        request.client.host if request.client else None,
    )
    return _auth_service_response(request, result)


@router.get("/auth/session")
async def session(
    request: Request,
    username: str = Depends(require_dashboard_user),
) -> JSONResponse:
    """会话水合：把既有 cookie/Bearer 会话兑换成 token，供前端写入 localStorage。

    面板的 WebSocket/SSE 通道只能以 ``?token=`` 携带凭据（浏览器不为 WS 设请求头），故前端
    必须持有 token；SSO 免登只写 httpOnly cookie（见 ``auth_sso``），本端点补上
    「cookie → token」这一步，让内嵌面板在无 localStorage 的全新 iframe 里也能直接进面板。

    不校验密码、不延长信任：无有效会话由 ``require_dashboard_user`` 抛 401。
    返回体与 ``/auth/login`` 同形，密码升级类提示一律 false（SSO/水合不涉及面板密码强度）。
    """
    service = await get_auth_service(request)
    user_id = None
    if raw_token := _extract_dashboard_jwt(request):
        try:
            claims = jwt.decode(
                raw_token, request.app.state.jwt_secret, algorithms=["HS256"]
            )
        except jwt.InvalidTokenError:
            claims = {}
        candidate = claims.get("uid")
        if isinstance(candidate, str) and candidate.strip():
            user_id = candidate
    token = service.generate_jwt(username, auth_source="session", user_id=user_id)
    response = JSONResponse(
        {
            "status": "ok",
            "message": "",
            "data": {
                "token": token,
                "username": username,
                "change_pwd_hint": False,
                "md5_pwd_hint": False,
                "password_upgrade_required": False,
            },
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/auth/logout")
async def logout(request: Request):
    response = JSONResponse(
        {"status": "ok", "message": "已退出登录", "data": {}},
        status_code=200,
    )
    _clear_dashboard_jwt_cookie(request, response)
    return response


@router.get("/auth/setup-status")
async def setup_status(
    service: AuthService = Depends(get_auth_service),
):
    return _auth_service_response_from_result(await service.setup_status())


@router.post("/auth/setup")
async def setup(
    request: Request,
    payload: AuthSetupRequest,
    auth: AuthContext | None = Depends(optional_system_auth),
    service: AuthService = Depends(get_auth_service),
):
    return await _setup(request, payload, service, auth)


@router.post("/auth/totp/setup")
async def totp_setup(
    request: Request,
    payload: TotpSetupRequest | None = None,
    _auth: AuthContext = Depends(require_system_scope),
    service: AuthService = Depends(get_auth_service),
):
    return await _totp_setup(request, payload, service)


@router.post("/auth/totp/recovery")
async def totp_recovery(
    request: Request,
    _auth: AuthContext = Depends(require_system_scope),
    service: AuthService = Depends(get_auth_service),
):
    return await _totp_recovery(request, service)


@router.patch("/auth/account")
async def update_account(
    request: Request,
    payload: AccountUpdateRequest,
    _auth: AuthContext = Depends(require_system_scope),
    service: AuthService = Depends(get_auth_service),
):
    return await _update_account(request, payload, service)
