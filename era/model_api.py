"""Настройки отдельного OpenAI-совместимого подключения, без ключа в YAML."""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from era import config

_DEFAULTS = dict(base_url="", model="", key_env="", max_tokens=4096, stream=True, vision=False)
_SAVE_LOCK = threading.Lock()


class ApiError(ValueError):
    """Сообщение, которое безопасно показать в панели и записать в журнал."""


def base_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or len(raw) > 2048 or re.search(r'[\s\\?#@\x00-\x1f\x7f]', raw):
        raise ApiError("Укажите базовый адрес API без пароля, параметров и фрагмента.")
    try:
        url = httpx.URL(raw)
        host = url.host
        port = url.port
    except (httpx.InvalidURL, ValueError):
        raise ApiError("Некорректный адрес API.") from None
    if not host or (port is not None and not 1 <= port <= 65535) or url.scheme not in ("http", "https"):
        raise ApiError("Проверьте адрес и порт API. Допустим HTTPS или локальный HTTP.")
    if url.scheme != "https" and host not in ("127.0.0.1", "localhost", "::1"):
        raise ApiError("Для внешнего API нужен HTTPS. HTTP доступен только на этом компьютере.")
    normalized = str(url).rstrip("/")
    for suffix in ("/chat/completions", "/models"):
        if normalized.endswith(suffix):
            return normalized[:-len(suffix)].rstrip("/")
    return normalized


def settings(data: dict, *, require_model: bool = True) -> dict:
    if not isinstance(data, dict):
        raise ApiError("Проверьте раздел model_api в настройках.")
    out = {key: data.get(key, default) for key, default in _DEFAULTS.items()}
    out["base_url"] = base_url(out["base_url"])
    model = str(out["model"] or "").strip()
    if require_model and (not model or len(model) > 256 or not model.isprintable()):
        raise ApiError("Введите идентификатор модели или выберите её из списка.")
    out["model"] = model
    name = str(out["key_env"] or "").strip()
    if name and not re.fullmatch("[A-Za-z_][A-Za-z0-9_]{0,127}", name):
        raise ApiError("Укажите имя переменной окружения без знака $ и пробелов.")
    out["key_env"] = name
    count = out["max_tokens"]
    if isinstance(count, str) and re.fullmatch(r"[0-9]{1,6}", count):
        count = int(count)
    if type(count) is not int or not 1 <= count <= 131072:
        raise ApiError("Лимит ответа должен быть целым числом от 1 до 131072.")
    out["max_tokens"] = count
    if any(type(out[k]) is not bool for k in ("stream", "vision")):
        raise ApiError("Для stream и vision укажите true или false.")
    return out


def token_field(brain: dict) -> str:
    if urlsplit(brain.get("base_url", "")).hostname == "api.openai.com":
        return "max_completion_tokens"
    return "max_tokens"


def target_id(brain: dict) -> str:
    """История и задания разделены по паре адрес + модель, независимо от ротации ключа."""
    if brain.get("backend") != "api":
        return ""
    ident = base_url(brain["base_url"]) + "\n" + brain["model"]
    return hashlib.sha256(ident.encode()).hexdigest()[:32]


def _key_file(url: str) -> Path:
    name = hashlib.sha256(url.encode()).hexdigest() + ".dpapi"
    return Path(config.DATA_DIR) / "private" / "model-api" / name


def public(data: dict | None = None) -> dict:
    if data is None:
        data = config.load().get("model_api") or {}
    out = {k: data.get(k, v) for k, v in _DEFAULTS.items()} if isinstance(data, dict) else dict(_DEFAULTS)
    try:
        out["has_key"] = _key_file(base_url(out["base_url"])).is_file()
    except ApiError:
        out["has_key"] = False
    return out


def _check_key(value: str) -> str:
    value = value.strip()
    if value and not re.fullmatch(r"[!-~]{1,8192}", value):
        raise ApiError("Проверьте формат ключа. Введите сам ключ без префикса Bearer.")
    return value


def _protect(url: str, key: str) -> bytes:
    try:
        import win32crypt
        return win32crypt.CryptProtectData(key.encode(), "Era API", url.encode(), None, None, 1)
    except Exception:
        raise ApiError("Windows не смогла защитить ключ. Можно указать переменную окружения.") from None


def _write(path: Path, encrypted: bytes | None) -> None:
    if encrypted is None:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(encrypted)
            f.close()
            os.replace(tmp, path)
        finally:
            f.close()
            tmp.unlink(missing_ok=True)


def api_key(brain: dict) -> str:
    """Читать секрет только перед запросом. Никогда не использовать локальный ключ Strata."""
    if name := brain.get("key_env"):
        value = os.environ.get(name, "").strip()
        if not value:
            raise ApiError("Переменная окружения с ключом API пуста или не задана. Перезапустите Эру после её изменения.")
        return _check_key(value)
    url = base_url(brain["base_url"])
    path = _key_file(url)
    if not path.is_file():
        return ""
    try:
        import win32crypt
        _, data = win32crypt.CryptUnprotectData(path.read_bytes(), url.encode(), None, None, 1)
        return _check_key(data.decode())
    except Exception:
        raise ApiError("Windows не смогла прочитать сохранённый ключ. Введите его заново.") from None


def http_error(status: int) -> str:
    message = {
        400: "Сервер отклонил запрос. Проверьте модель, формат Chat Completions и параметры.",
        401: "Проверьте ключ и адрес API.",
        402: "Проверьте баланс у поставщика.",
        403: "Нет доступа к этой модели. Проверьте права ключа.",
        404: "Проверьте адрес API, путь к версии и идентификатор модели.",
        413: "Запрос слишком велик. Уменьшите объём контекста.",
        422: "Проверьте формат запроса и поддержку инструментов.",
        429: "Достигнут лимит запросов или исчерпана квота.",
    }.get(status, "Проверьте адрес и доступность сервера.")
    return f"API · HTTP {status}. {message}"


def probe(action: str, payload: dict) -> dict:
    """Только явные проверки. Никаких пользовательских сообщений, файлов и инструментов."""
    cfg = settings(payload, require_model=action == "test")
    key = _check_key(str(payload.get("api_key") or ""))
    if key and cfg["key_env"]:
        raise ApiError("Выберите один источник ключа.")
    key = key or api_key(cfg)
    headers = {"Authorization": "Bearer " + key} if key else {}
    listing = action == "models"
    path = "/models" if listing else "/chat/completions"
    opts = {} if listing else {"json": {
        "model": cfg["model"], "messages": [{"role": "user", "content": "Ответь одним словом."}],
        "stream": False, token_field(cfg): min(64, cfg["max_tokens"]),
    }}
    try:
        with httpx.Client(timeout=httpx.Timeout(40, connect=8), follow_redirects=False,
                          trust_env=False) as client:
            with client.stream("GET" if listing else "POST", cfg["base_url"] + path,
                               headers=headers, **opts) as response:
                if not response.is_success:
                    raise ApiError(http_error(response.status_code))
                body = bytearray()
                for part in response.iter_bytes():
                    body.extend(part)
                    if len(body) > 8_000_000:
                        raise ApiError("Сервер вернул слишком большой ответ.")
        data = json.loads(body)
    except httpx.TimeoutException:
        raise ApiError("Время ожидания API истекло. Проверьте доступность сервера.") from None
    except httpx.HTTPError:
        raise ApiError("Не удалось подключиться к API. Проверьте адрес, сеть и сертификат.") from None
    except (json.JSONDecodeError, UnicodeError):
        raise ApiError("Сервер не вернул JSON. Проверьте базовый адрес API.") from None
    if not isinstance(data, dict) or data.get("error"):
        raise ApiError("Сервер вернул ошибку. Проверьте модель и параметры API.")
    if listing:
        models = set()
        rows = data.get("data")
        for row in rows if isinstance(rows, list) else []:
            model = row.get("id") if isinstance(row, dict) else None
            if (isinstance(model, str) and 0 < len(model) <= 256 and model.isprintable()
                    and model.strip() and not (key and key in model)):
                models.add(model.strip())
        if not models:
            raise ApiError("Список моделей недоступен. Введите идентификатор вручную.")
        return dict(ok=True, models=sorted(models, key=str.casefold), message=f"Доступно моделей: {len(models)}.")
    try:
        choice = data["choices"][0]
        content = choice["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ApiError("Ответ не соответствует формату Chat Completions.") from None
    if not isinstance(content, str) or not content.strip():
        if choice.get("finish_reason") == "length":
            return dict(ok=True, message="API принял запрос. Модели не хватило токенов для короткого ответа.")
        raise ApiError("Сервер не вернул текст ответа.")
    return dict(ok=True, message="Модель ответила. Подключение работает.")


def save(payload: dict) -> None:
    cfg = settings(payload)
    key = _check_key(str(payload.get("api_key") or ""))
    if key and cfg["key_env"]:
        raise ApiError("Выберите один источник ключа.")
    if not key:
        api_key(cfg)  # Проверить доступность переменной или сохранённого ключа без запроса.
    path = _key_file(cfg["base_url"])
    with _SAVE_LOCK:
        backup = path.read_bytes() if key and path.exists() else None
        if key:
            _write(path, _protect(cfg["base_url"], key))
        try:
            config.save_values({"brain.backend": "api", **{"model_api." + k: v for k, v in cfg.items()}})
        except Exception:
            if key:
                _write(path, backup)
            raise ApiError("Не удалось сохранить настройки API. Проверьте права на config.yaml.") from None


def clear_key(payload: dict) -> None:
    with _SAVE_LOCK:
        url = base_url(payload.get("base_url"))
        if url != base_url(public()["base_url"]):
            raise ApiError("Верните сохранённый адрес перед удалением ключа.")
        _write(_key_file(url), None)
