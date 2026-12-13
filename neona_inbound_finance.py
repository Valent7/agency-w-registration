"""Use the existing Neona budget and settlement ledger for an inbound API call."""
import hashlib
import json
import os
import re

import requests
from uuid import NAMESPACE_URL, uuid5

from neona_story_finance import StoryUsage, reserve_neona, usage_cost_nusd


# Standard synchronous nano-USD per token: input, output, cached input.
_STANDARD_RATES = {
    "gpt-6.1-sol": (1000, 5000, 50),
    "gpt-6-astra": (5000, 25000, 500),
    "gpt-5.4-mini": (750, 4500, 75),
    "gpt-5-mini": (250, 2000, 25),
}


class InboundFinanceError(RuntimeError):
    pass


class InboundFinance:
    def __init__(self, owner_id, contact_id, message_id, *, source="telegram-inbound"):
        self.cabinet = source == "director-cabinet"
        self.owner_id = owner_id
        self.event = f"{source}:{owner_id}:{contact_id}:{message_id}"

    def request_text(self, config, model, instructions, text, *, purpose="text", image_count=0, max_output=900):
        # Rates are nano-USD per token, including a conservative uncached rate.
        model_family = re.sub(r"-\d{4}-\d{2}-\d{2}$", "", model)
        price_model = os.getenv("NEONA_INBOUND_TARIFF_MODEL", "").strip()
        custom = tuple(os.getenv(f"NEONA_INBOUND_{key}_NUSD", "") for key in ("INPUT", "OUTPUT", "CACHED"))
        if model == price_model and all(rate.isdecimal() for rate in custom):
            input_rate, output_rate, cached_rate = map(int, custom)
        elif model_family in _STANDARD_RATES:
            input_rate, output_rate, cached_rate = _STANDARD_RATES[model_family]
        else:
            raise InboundFinanceError("Тариф модели входящих не подтверждён.")
        if not (0 <= cached_rate <= input_rate and input_rate > 0 and output_rate > 0
                and 1 <= max_output <= 900):
            raise InboundFinanceError("Настройки лимита модели входящих некорректны.")
        serialized = json.dumps(text, ensure_ascii=False) if isinstance(text, list) else text
        token_text = serialized
        if image_count:
            token_text = " ".join(
                art["text"] for msg in text for art in msg["content"] if art["type"] == "input_text"
            )
        input_bound = len((instructions + token_text).encode("utf-8")) + 1024 + image_count * 8192
        estimate = (input_bound * input_rate + max_output * output_rate + 9_999_999) // 10_000_000
        if not 1 <= estimate <= 100:
            raise InboundFinanceError("Запрос превышает действующий резерв на операцию.")

        def price(data):
            billed_model = data["model"]
            same_model = billed_model == model or (
                model == model_family and re.fullmatch(re.escape(model) + r"-\d{4}-\d{2}-\d{2}", billed_model)
            )
            if not same_model or data.get("service_tier", "default") not in {"default", "standard"}:
                raise ValueError("Unexpected model or service tier")
            usage = data["usage"]
            inputs, outputs = usage["input_tokens"], usage["output_tokens"]
            if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0:
                raise ValueError("Invalid usage")
            cache = usage["input_tokens_details"]["cached_tokens"]
            if type(cache) is not int or not 0 <= cache <= inputs:
                raise ValueError("Unknown cached-token tariff")
            return (inputs - cache) * input_rate + cache * cached_rate + outputs * output_rate

        fingerprint = hashlib.sha256((instructions + "\0" + serialized).encode("utf-8")).hexdigest()
        return self._request(f"{purpose}:{fingerprint}", "dialogue", estimate, "text", price, "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {config.openai_api_key}"},
            json={"model": model, "instructions": instructions, "input": text,
                  "store": False, "service_tier": "default", "max_output_tokens": max_output}, timeout=90)

    def request_audio(self, config, path, model, mime_type):
        with path.open("rb") as audio:
            return self.request_audio_file(config, path.name, audio, model, mime_type)

    def request_audio_file(self, config, name, audio, model, mime_type):
        if (model != "gpt-4o-mini-transcribe" or not config.transcription_api_key
                or config.transcription_api_key == config.openai_api_key):
            raise InboundFinanceError("Защищённая транскрипция недоступна.")
        return self._request("audio", "transcription", 2, "audio", lambda data: usage_cost_nusd("audio", data),
            "https://api.openai.com/v1/audio/transcriptions",
            headers={"Authorization": f"Bearer {config.transcription_api_key}"},
            files={"file": (name, audio, mime_type)},
            data={"model": model, "language": "ru", "response_format": "json"}, timeout=60)

    def _request(self, slot, category, estimate, kind, price, url, **kwargs):
        operation = str(uuid5(NAMESPACE_URL, f"{self.event}:{slot}"))
        if reserve_neona(self.owner_id, operation, category, estimate) != "reserved":
            raise InboundFinanceError("Резерв отклонён или запрос уже был начат.")
        usage = StoryUsage()
        try:
            result = usage.request(kind, url, price=price, **kwargs)
        except requests.HTTPError as error:
            response = error.response
            if not self.cabinet or response is None or response.status_code != 429:
                raise
            try:
                payload = response.json()
            except ValueError:
                payload = None
            detail = payload.get("error") if isinstance(payload, dict) else None
            code = detail.get("code") if isinstance(detail, dict) else None
            # Keep raw provider messages and project identifiers out of the UI and ledger.
            messages = {
                "project_spend_limit_exceeded": "Достигнут лимит расходов проекта Неоны в OpenAI. Генерация приостановлена до восстановления лимита.",
                "insufficient_quota": "OpenAI сообщает о нехватке квоты. Проверьте доступную квоту проекта Неоны.",
                "rate_limit_exceeded": "OpenAI временно ограничил частоту запросов Неоны.",
            }
            if not isinstance(code, str) or code not in messages:
                raise
            if usage.calls:
                usage.calls[-1]["provider_code"] = code
            raise InboundFinanceError(messages[code] + " Не повторяйте этот запрос. Текст можно изменить вручную.") from error
        finally:
            usage.settle(self.owner_id, operation)
        if usage.calls[-1]["actual_nusd"] is None:
            raise InboundFinanceError("Расход не подтверждён, резерв сохранён.")
        return result
