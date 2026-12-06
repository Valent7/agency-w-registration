"""Use the existing Neona budget and settlement ledger for an inbound API call."""
import os
from uuid import NAMESPACE_URL, uuid5

from neona_story_finance import StoryUsage, reserve_story, usage_cost_nusd


class InboundFinanceError(RuntimeError):
    pass


class InboundFinance:
    def __init__(self, owner_id, contact_id, message_id):
        self.owner_id = owner_id
        self.event = f"telegram-inbound:{owner_id}:{contact_id}:{message_id}"

    def request_text(self, config, model, instructions, text):
        # Rates are nano-USD per token, including a conservative uncached rate.
        price_model = os.getenv("NEONA_INBOUND_TARIFF_MODEL", "").strip()
        rates = (
            os.getenv("NEONA_INBOUND_INPUT_NUSD", ""),
            os.getenv("NEONA_INBOUND_OUTPUT_NUSD", ""),
        )
        if model != price_model or not all(rate.isdecimal() and int(rate) > 0 for rate in rates):
            raise InboundFinanceError("Тариф модели входящих не подтверждён.")
        input_rate, output_rate = map(int, rates)
        max_output = 900
        input_bound = len((instructions + text).encode("utf-8")) + 1024
        if input_bound * input_rate + max_output * output_rate > 20_000_000:
            raise InboundFinanceError("Запрос превышает действующий резерв на операцию.")

        def price(data):
            if data["model"] != price_model or data.get("service_tier", "default") not in {"default", "standard"}:
                raise ValueError("Unexpected model or service tier")
            usage = data["usage"]
            inputs, outputs = usage["input_tokens"], usage["output_tokens"]
            if type(inputs) is not int or type(outputs) is not int or min(inputs, outputs) < 0:
                raise ValueError("Invalid usage")
            # Full input rate is exact only with zero cached tokens.
            cache = usage["input_tokens_details"]["cached_tokens"]
            if cache != 0:
                cached_rate = os.getenv("NEONA_INBOUND_CACHED_NUSD", "")
                if type(cache) is not int or not 0 <= cache <= inputs or not cached_rate.isdecimal():
                    raise ValueError("Unknown cached-token tariff")
                cached_rate = int(cached_rate)
                if cached_rate > input_rate:
                    raise ValueError("Invalid cached-token tariff")
            else:
                cached_rate = 0
            return (inputs - cache) * input_rate + cache * cached_rate + outputs * output_rate

        return self._request("text", price, "https://api.openai.com/v1/responses",
            headers={"Authorization": f"Bearer {config.openai_api_key}"},
            json={"model": model, "instructions": instructions, "input": text,
                  "store": False, "max_output_tokens": max_output}, timeout=90)

    def request_audio(self, config, path, model, mime_type):
        # Match the existing confirmed transcription tariff and file limit.
        # The caller supplies verified media duration, never byte size alone.
        if model != "gpt-4o-mini-transcribe" or not config.transcription_api_key:
            raise InboundFinanceError("Защищённая транскрипция недоступна.")
        with path.open("rb") as audio:
            return self._request("audio", lambda data: usage_cost_nusd("audio", data),
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {config.transcription_api_key}"},
                files={"file": (path.name, audio, mime_type)},
                data={"model": model, "language": "ru", "response_format": "json"}, timeout=60)

    def _request(self, kind, price, url, **kwargs):
        operation = str(uuid5(NAMESPACE_URL, f"{self.event}:{kind}"))
        if reserve_story(self.owner_id, operation) != "reserved":
            raise InboundFinanceError("Резерв отклонён или запрос уже был начат.")
        usage = StoryUsage()
        try:
            result = usage.request(kind, url, price=price, **kwargs)
        finally:
            usage.settle(self.owner_id, operation)
        if usage.calls[-1]["actual_nusd"] is None:
            raise InboundFinanceError("Расход не подтверждён, резерв сохранён.")
        return result
