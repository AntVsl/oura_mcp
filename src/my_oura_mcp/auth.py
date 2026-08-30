"""OAuth2 для Oura: хранение токенов, обновление, разовый флоу авторизации.

Главная опасность здесь — одноразовость refresh-токена. Обменяв его, Oura тут
же аннулирует старый; если новый не доедет до диска, авторизация потеряна и
её придётся проходить заново. Поэтому запись атомарная (временный файл плюс
rename) и происходит ДО того, как новый токен кому-то отдан.

Вторая опасность — одновременное обновление из двух корутин: второй запрос
уйдёт с уже потраченным refresh-токеном и получит отказ. Отсюда блокировка.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

import httpx

from .config import TOKEN_URL, Settings

# Обновляемся заранее: запрос, стартовавший на грани, успеет получить отказ.
REFRESH_MARGIN_SEC = 300
TIMEOUT = httpx.Timeout(30.0, connect=15.0)


class AuthError(RuntimeError):
    """Проблема авторизации, сформулированная для человека."""


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str
    expires_at: float

    @property
    def expired(self) -> bool:
        return time.time() >= self.expires_at - REFRESH_MARGIN_SEC

    @property
    def expires_in_human(self) -> str:
        left = int(self.expires_at - time.time())
        if left <= 0:
            return "истёк"
        if left < 3600:
            return f"{left // 60} мин"
        if left < 86400:
            return f"{left // 3600} ч"
        return f"{left // 86400} дн"

    @classmethod
    def from_response(cls, payload: dict) -> Tokens:
        try:
            return cls(
                access_token=payload["access_token"],
                refresh_token=payload["refresh_token"],
                expires_at=time.time() + float(payload.get("expires_in", 86400)),
            )
        except KeyError as exc:
            raise AuthError(
                f"Ответ Oura без поля {exc}. Получено: {sorted(payload)}"
            ) from exc


class TokenStore:
    """Файл с токенами: только владелец, запись атомарная."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Tokens | None:
        if not self.path.exists():
            return None
        try:
            data = json.loads(self.path.read_text())
            return Tokens(**data)
        except (OSError, ValueError, TypeError) as exc:
            raise AuthError(
                f"Хранилище токенов {self.path} повреждено ({exc}). "
                "Удали файл и пройди авторизацию заново: uv run my-oura-mcp auth"
            ) from exc

    def save(self, tokens: Tokens) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        # Права выставляются до записи, иначе секрет успевает полежать открытым.
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(asdict(tokens), fh)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)  # атомарно в пределах ФС

    def clear(self) -> None:
        self.path.unlink(missing_ok=True)


class OuraOAuth:
    def __init__(
        self,
        settings: Settings,
        store: TokenStore | None = None,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings
        self._store = store or TokenStore(settings.token_store)
        self._http = http
        self._lock = asyncio.Lock()
        self._cached: Tokens | None = None

    # --- получение действующего токена ------------------------------------

    async def access_token(self) -> str:
        """Действующий access-токен; обновляет по необходимости."""
        async with self._lock:
            tokens = self._cached or self._store.load()
            if tokens is None:
                raise AuthError(
                    "Авторизация не пройдена — токенов нет.\n"
                    "Запусти: uv run my-oura-mcp auth"
                )
            if tokens.expired:
                tokens = await self._refresh(tokens.refresh_token)
            self._cached = tokens
            return tokens.access_token

    async def _refresh(self, refresh_token: str) -> Tokens:
        tokens = await self._post(
            {"grant_type": "refresh_token", "refresh_token": refresh_token}
        )
        # Сохраняем немедленно: старый refresh уже мёртв на стороне Oura.
        self._store.save(tokens)
        return tokens

    # --- обмен кода на токены ----------------------------------------------

    async def exchange_code(self, code: str) -> Tokens:
        tokens = await self._post(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.redirect_uri,
            }
        )
        self._store.save(tokens)
        self._cached = tokens
        return tokens

    async def _post(self, payload: dict[str, str]) -> Tokens:
        client_id, client_secret = self._settings.require_oauth()
        body = {**payload, "client_id": client_id, "client_secret": client_secret}

        http = self._http or httpx.AsyncClient(timeout=TIMEOUT)
        try:
            resp = await http.post(TOKEN_URL, data=body)
        except httpx.TransportError as exc:
            raise AuthError(
                f"Не удалось связаться с {TOKEN_URL} ({type(exc).__name__}). "
                "Проверь сеть или VPN."
            ) from exc
        finally:
            if self._http is None:
                await http.aclose()

        if resp.status_code != 200:
            raise AuthError(self._explain(resp, payload["grant_type"]))
        try:
            return Tokens.from_response(resp.json())
        except ValueError as exc:
            raise AuthError(f"Ответ Oura не разобрался как JSON: {resp.text[:200]}") from exc

    def _explain(self, resp: httpx.Response, grant: str) -> str:
        """Сообщение по коду из поля "error", а не по догадке о grant_type.

        RFC 6749 §5.2 разделяет две несовместимые причины: invalid_client —
        приложение не признано (виноваты OURA_CLIENT_ID/SECRET), invalid_grant
        — не признан токен или код. Раньше здесь стояла догадка: любой отказ
        при обновлении объявлялся потраченным refresh-токеном. Однажды это
        увело диагностику на день в сторону и чуть не стоило переавторизации,
        которая ничего бы не починила.
        """
        payload = _error_payload(resp)
        detail = str(payload)[:300] if payload is not None else resp.text[:200]
        code = str(payload.get("error", "")).strip() if payload else ""

        if code == "invalid_client":
            hint = (
                "Oura не признала само приложение — дело в OURA_CLIENT_ID / "
                "OURA_CLIENT_SECRET, а не в токенах. Сверь их с "
                "https://developer.ouraring.com/applications. Сохранённый "
                "refresh-токен цел: до него Oura не дошла, так что "
                "переавторизация не нужна и не поможет"
            )
        elif code == "invalid_grant" and grant == "refresh_token":
            hint = (
                "refresh-токен отвергнут. Он одноразовый: так бывает, если тем же "
                "токеном воспользовался другой экземпляр сервера. Держи один "
                "живой инстанс и пройди авторизацию заново: uv run my-oura-mcp auth"
            )
        elif code == "invalid_grant":
            hint = (
                "код авторизации отвергнут — он живёт минуты и тратится один раз. "
                "Проверь, что OURA_REDIRECT_URI совпадает посимвольно с указанным "
                "в приложении, и пройди флоу заново"
            )
        elif resp.status_code in (400, 401):
            named = f"Oura отказала (error={code})" if code else "Oura отказала"
            hint = (
                f"{named}. Причина не из тех, что мы различаем, — смотри ответ "
                "целиком"
                if grant == "refresh_token"
                else f"{named}. Проверь OURA_CLIENT_ID / OURA_CLIENT_SECRET и что "
                "OURA_REDIRECT_URI совпадает посимвольно с указанным в приложении"
            )
        else:
            hint = "неожиданный ответ сервера авторизации"

        return f"HTTP {resp.status_code} при grant_type={grant} — {hint}. Ответ: {detail}"

    # --- состояние ----------------------------------------------------------

    def status(self) -> dict[str, object]:
        tokens = self._store.load()
        if tokens is None:
            return {"authorized": False, "token_store": str(self._store.path)}
        return {
            "authorized": True,
            "token_store": str(self._store.path),
            "access_token_expires_in": tokens.expires_in_human,
            "needs_refresh": tokens.expired,
        }

    def logout(self) -> None:
        self._store.clear()
        self._cached = None


# --- проверка учётных данных ------------------------------------------------

# Заведомо негодный refresh-токен. Oura проверяет приложение раньше токена, и
# по коду ошибки видно, что именно она отвергла: invalid_client — приложение,
# что угодно другое — токен, то есть с приложением всё в порядке.
PROBE_REFRESH_TOKEN = "my-oura-mcp-credentials-probe"
PROBE_TIMEOUT = httpx.Timeout(10.0, connect=5.0)

CREDS_OK = "ok"
CREDS_BAD = "bad"
CREDS_UNKNOWN = "unknown"


def _error_payload(resp: httpx.Response) -> dict | None:
    try:
        payload = resp.json()
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


async def verify_credentials(
    settings: Settings, http: httpx.AsyncClient | None = None
) -> tuple[str, str]:
    """Признаёт ли Oura наши client_id/secret. Один запрос, ничего не меняет.

    Учётные данные приложения нужны только в момент обновления токена. Пока
    жив access-токен, сервер с неверными поднимается и сутки выглядит вполне
    здоровым, а потом молча перестаёт отдавать данные — так и случилось на
    VPS, где в .env остались плейсхолдеры. Проверка переносит отказ на старт,
    то есть на момент развёртывания, когда рядом ещё есть тот, кто разворачивал.

    CREDS_BAD возвращается только при определённом вердикте Oura. Любой другой
    отказ — лимит, недоступность, оборванная сеть — это CREDS_UNKNOWN: не
    пускать сервер из-за чужой пятисотки было бы хуже, чем пустить.
    """
    client_id, client_secret = settings.require_oauth()
    body = {
        "grant_type": "refresh_token",
        "refresh_token": PROBE_REFRESH_TOKEN,
        "client_id": client_id,
        "client_secret": client_secret,
    }

    owned = http is None
    http = http or httpx.AsyncClient(timeout=PROBE_TIMEOUT)
    try:
        resp = await http.post(TOKEN_URL, data=body)
    except httpx.TransportError as exc:
        return CREDS_UNKNOWN, (
            f"не удалось связаться с {TOKEN_URL} ({type(exc).__name__})"
        )
    finally:
        if owned:
            await http.aclose()

    payload = _error_payload(resp)
    code = str(payload.get("error", "")).strip() if payload else ""
    if code == "invalid_client":
        return CREDS_BAD, (
            "Oura не признала приложение: OURA_CLIENT_ID / OURA_CLIENT_SECRET "
            "неверны или относятся к удалённому приложению. Сверь их с "
            "https://developer.ouraring.com/applications. Сохранённые токены "
            "при этом целы — переавторизация не поможет, пока не исправлены "
            "учётные данные"
        )
    if resp.status_code >= 500:
        return CREDS_UNKNOWN, f"Oura ответила HTTP {resp.status_code}"
    return CREDS_OK, ""
