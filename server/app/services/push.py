"""Отправка push в Firebase Cloud Messaging (план, задачи 2.16–2.18).

Транспорт, а не бизнес-логика: здесь ровно одна операция — отправить data-сообщение
на один токен. Кто отправляет, кого и с каким текстом — это `app.services.dispatch`.

Что здесь важно и почему:

* **HTTP v1, а не legacy.** Legacy API с «server key» закрыт Google в 2024 году.
  Живой путь — OAuth2: подписанный JWT из сервисного аккаунта обменивается на
  access token, дальше `POST /v1/projects/{project}/messages:send`.
* **Data-only для Android.** FCM сам рисует уведомление из `notification`, и оно
  не может попасть в нужный канал и с нужными категориями. Поэтому шлём только
  `data` с `priority: high`, а уведомление строит приложение (план 2.17).
  Без высокого приоритета data-only в фоне Android считает его фоновым и
  игнорирует.
* **Разбор ошибок — не формальность.** Только явный типизированный `UNREGISTERED` подтверждает,
  что токен отозван: приложение удалено, сброшены данные или переустановлено. Такой
  токен надо деактивировать, иначе сервер будет пейджить в пустоту до вечности
  (план 2.19). Всё остальное — временная беда, её надо повторить, а не выкидывать.
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"  # noqa: S105 — это URL, не секрет
FCM_SEND_URI = "https://fcm.googleapis.com/v1/projects/{project_id}/messages:send"

# Access token живёт час. Обновляем заранее, чтобы не упереться в истечение
# ровно в момент отправки.
TOKEN_TTL_SECONDS = 3600
TOKEN_REFRESH_MARGIN_SECONDS = 60

Outcome = Literal["delivered", "failed", "skipped", "invalid_token", "unknown"]


@dataclass(frozen=True)
class PushResult:
    """Итог одной отправки. `token_invalid` — сигнал деактивировать устройство."""

    outcome: Outcome
    note: str | None = None
    token_invalid: bool = False


class PushNotConfigured(RuntimeError):
    """FCM не настроен: нет файла сервисного аккаунта или project_id."""


@dataclass(frozen=True)
class ServiceAccount:
    """Ключи сервисного аккаунта Firebase (задача 1.7)."""

    project_id: str
    client_email: str
    private_key: str
    token_uri: str = DEFAULT_TOKEN_URI

    @classmethod
    def from_file(cls, path: str | Path, project_id: str | None = None) -> ServiceAccount:
        raw = Path(path).read_text(encoding="utf-8")
        data = json.loads(raw)
        resolved_project = project_id or data.get("project_id") or ""
        if not resolved_project:
            raise PushNotConfigured("в файле сервисного аккаунта нет project_id")
        return cls(
            project_id=resolved_project,
            client_email=data["client_email"],
            private_key=data["private_key"],
            token_uri=data.get("token_uri", DEFAULT_TOKEN_URI),
        )


class GoogleTokenProvider:
    """Access token для FCM: подписанный JWT -> обмен на токен -> кэш.

    Токен кэшируется до истечения: подписывать RSA-ключом на каждое сообщение
    было бы расточительством, а обменивать JWT на токен — по сети на каждое
    сообщение тем более.
    """

    def __init__(self, account: ServiceAccount) -> None:
        self._account = account
        self._access_token: str | None = None
        self._expires_at: float = 0.0

    async def get(self, client: httpx.AsyncClient) -> str:
        now = time.time()
        if self._access_token is not None and now < self._expires_at:
            return self._access_token

        assertion = self._make_assertion(now)
        response = await client.post(
            self._account.token_uri,
            data={
                "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                "assertion": assertion,
            },
            timeout=15.0,
            follow_redirects=False,
        )
        if response.status_code != 200:
            raise PushNotConfigured(f"Google token HTTP {response.status_code}")
        try:
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid token response")
            token = payload.get("access_token")
            ttl = payload.get("expires_in", TOKEN_TTL_SECONDS)
            if not isinstance(token, str) or not token or type(ttl) is not int or not 0 < ttl <= 86400:
                raise ValueError("invalid token response")
        except (ValueError, TypeError):
            raise PushNotConfigured("Google token response invalid") from None
        self._access_token = token
        self._expires_at = now + ttl - TOKEN_REFRESH_MARGIN_SECONDS
        return self._access_token

    def _make_assertion(self, issued_at: float) -> str:
        """Собрать JWT (RS256) — ровно то, что требует Google.

        Стандартные библиотеки Python не умеют RS256, поэтому подпись делается
        через `cryptography`: это единственная причина, по которой пакет есть в
        зависимостях.
        """
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {
            "iss": self._account.client_email,
            "scope": SCOPE,
            "aud": self._account.token_uri,
            "iat": int(issued_at),
            "exp": int(issued_at) + TOKEN_TTL_SECONDS,
        }

        def encode(part: dict[str, Any]) -> str:
            raw = json.dumps(part, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        signing_input = f"{encode(header)}.{encode(claims)}"

        # Сервисный аккаунт Firebase — это всегда RSA. Проверяем тип явно:
        # load_pem_private_key возвращает союз типов, и подпись PKCS1v15 годна
        # только для RSA. Без проверки неверный ключ упал бы позже и невнятно.
        private_key = serialization.load_pem_private_key(
            self._account.private_key.encode("utf-8"),  # noqa: S301 — свой ключ из своего файла
            password=None,
        )
        if not isinstance(private_key, rsa.RSAPrivateKey):
            raise PushNotConfigured("ключ сервисного аккаунта не RSA: FCM требует RS256")

        signature = private_key.sign(
            signing_input.encode("ascii"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return f"{signing_input}.{base64.urlsafe_b64encode(signature).decode('ascii').rstrip('=')}"


class FcmClient:
    """Отправка одного data-сообщения в FCM."""

    def __init__(
        self,
        account: ServiceAccount,
        *,
        http: httpx.AsyncClient | None = None,
    ) -> None:
        self._account = account
        self._tokens = GoogleTokenProvider(account)
        # Свой клиент создаётся лениво: пока FCM не настроен, сеть трогать не
        # нужно, а открывать соединение на старте процесса незачем.
        self._http = http

    @property
    def project_id(self) -> str:
        return self._account.project_id

    async def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=10.0)
        return self._http

    async def aclose(self) -> None:
        if self._http is not None and not self._http.is_closed:
            await self._http.aclose()
            self._http = None

    async def send_data(
        self,
        token: str,
        data: dict[str, str],
        *,
        ttl_seconds: int = 600,
        collapse_key: str | None = None,
        apns_alert: dict[str, str] | None = None,
        apns_critical: bool = False,
    ) -> PushResult:
        """Отправить data-сообщение. Неизвестный результат отправки — unknown.

        Отправка лежит в пути HTTP-запроса алерта, поэтому исключение здесь
        превратилось бы в 500 у источника события из-за чужой проблемы.
        """
        message: dict[str, Any] = {
            "token": token,
            "data": data,
            "android": {
                # high — обязательное: data-only с обычным приоритетом в фоне
                # Android игнорирует как низкоприоритетное (план 2.17).
                "priority": "high",
                "ttl": f"{ttl_seconds}s",
            },
        }
        if collapse_key:
            # Перезаписывающий ключ: повторные шаги того же алерта заменяют друг
            # друга, а не копятся стопкой в шторке.
            message["android"]["collapse_key"] = collapse_key

        if apns_alert is not None:
            message["apns"] = _apns_block(apns_alert, critical=apns_critical)

        try:
            client = await self._client()
            access_token = await self._tokens.get(client)
        except Exception:  # noqa: BLE001 — no push attempted yet; never echo key/body/URL
            return PushResult("failed", "FCM недоступен: получение токена не подтверждено")
        try:
            response = await client.post(
                FCM_SEND_URI.format(project_id=self._account.project_id),
                headers={"Authorization": f"Bearer {access_token}"},
                json={"message": message},
                timeout=10.0,
                follow_redirects=False,
            )
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
            return PushResult("failed", "FCM недоступен: соединение не установлено")
        except Exception:  # noqa: BLE001 — request may already have reached FCM
            return PushResult("unknown", "FCM: результат отправки неизвестен")

        if response.status_code == 200:
            try:
                payload = response.json()
                name = payload.get("name") if isinstance(payload, dict) else None
            except (ValueError, TypeError):
                name = None
            if isinstance(name, str) and name.strip():
                # Keep historical outcome for existing callers. FCM acceptance
                # is not proof of delivery to a device.
                return PushResult("delivered", "FCM принял сообщение")
            return PushResult("unknown", "FCM: ответ о принятии не подтверждён")
        if 200 <= response.status_code < 300:
            return PushResult("unknown", "FCM: неожиданный ответ о принятии")
        return _classify_error(response)


def _apns_block(alert: dict[str, str], *, critical: bool) -> dict[str, Any]:
    """Блок APNs для того же data-сообщения.

    iOS не умеет data-only без `aps.alert` — системное уведомление не появится.
    Отдельная алярт-структура тут поэтому: текст дублируется, чтобы FCM не
    показывал системный баннер ДО того, как приложение построит своё.

    Про `critical: 1`: Apple требует entitlement Critical Alerts, а без него
    отправляет `BadPriority` и сообщение не доходит вовсе. Поэтому флаг
    включается настройкой и по умолчанию выключен — иначе «критичный» push
    молча пропадал бы на всех iPhone.
    """
    sound: Any = "default"
    if critical:
        sound = {"critical": 1, "name": "default", "volume": 1.0}

    aps: dict[str, Any] = {
        "alert": {"title": alert["title"], "body": alert["body"]},
        "sound": sound,
        "interruption-level": "time-sensitive",
    }
    return {
        "headers": {"apns-priority": "10", "apns-push-type": "alert"},
        "payload": {"aps": aps},
    }


def _classify_error(response: httpx.Response) -> PushResult:
    """Typed FCM token revocation only; never copy provider bodies to audit.

    https://firebase.google.com/docs/cloud-messaging/error-codes
    INVALID_ARGUMENT also means malformed payload/TTL and NOT_FOUND can be
    project/configuration related; neither proves that a registration died.
    """
    code = response.status_code
    try:
        body = response.json()
        error = body.get("error") if isinstance(body, dict) else None
    except (ValueError, TypeError):
        error = None
    if not isinstance(error, dict):
        return PushResult("failed", f"FCM HTTP {code}: ответ ошибки не распознан")
    status = error.get("status")
    details = error.get("details")
    codes = {
        row["errorCode"] for row in details
        if isinstance(row, dict)
        and row.get("@type") == "type.googleapis.com/google.firebase.fcm.v1.FcmError"
        and isinstance(row.get("errorCode"), str)
    } if isinstance(details, list) else set()
    if code == 404 and error.get("code") == 404 and status == "NOT_FOUND" and codes == {"UNREGISTERED"}:
        return PushResult("invalid_token", "FCM: UNREGISTERED", token_invalid=True)
    if code == 429 or status == "RESOURCE_EXHAUSTED" or "QUOTA_EXCEEDED" in codes:
        return PushResult("failed", f"FCM HTTP {code}: квота")
    if code >= 500 or status in ("UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED"):
        return PushResult("failed", f"FCM HTTP {code}: временный сбой")
    # Sender mismatch or malformed/ambiguous request requires reconciliation;
    # no blanket deactivation of a possibly valid device.
    return PushResult("failed", f"FCM HTTP {code}: запрос отклонён")
