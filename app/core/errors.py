class ProviderUnavailableError(Exception):
    """An upstream provider (LLM, embedding) failed transiently and kept
    failing until retries ran out (ADR-0008). Retrying later may succeed.
    """


class ProviderRejectedError(Exception):
    """An upstream provider refused the request for a reason retrying
    cannot fix — e.g. an invalid API key or an unknown model (ADR-0008).
    """
