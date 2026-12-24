"""Fixed diagnostics: never expose remote response bodies or credentials."""

MESSAGES = {
    'CONFIG_INVALID': 'Invalid LLM TOML configuration; check fields and types.',
    'CONFIG_MISSING': 'LLM configuration file was not found.',
    'DEBUG_CAPTURE_UNSAFE': 'Capture requires a trusted local runtime and private writable log directories; no request was sent.',
    'DEBUG_PATH_INVALID': 'Debug output path is outside the allowed local directory or uses a link.',
    'DISABLED': 'LLM execution is disabled in TOML.',
    'ADAPTER_UNSUPPORTED': 'Selected mode/adapter is not implemented; no fallback was used.',
    'KEY_MISSING': 'No API key configured for the selected endpoint.',
    'MODEL_PLACEHOLDER': 'Replace the model placeholder before execution.',
    'REQUEST_INVALID': 'Invalid LLM request or generation options.',
    'RESPONSE_FORMAT_UNSUPPORTED': 'Selected provider has no declared Chat JSON Mode capability.',
    'TIMEOUT': 'LLM request timed out after bounded retries.',
    'NETWORK_ERROR': 'LLM transport failed after bounded retries.',
    'HTTP_ERROR': 'LLM endpoint returned an unsuccessful HTTP status.',
    'RESPONSE_INVALID': 'LLM endpoint returned an invalid completion response.',
    'OUTPUT_INCOMPLETE': 'LLM output was refused, filtered or truncated; no classification was saved.',
    'SENSITIVE_RESPONSE': 'Response contains a configured secret; nothing was saved.',
}


class LLMError(Exception):
    @property
    def category(self):
        if self.http_status in {401, 403}: return 'Auth'
        if self.http_status == 429: return 'RateLimit'
        if self.http_status and self.http_status >= 500: return 'Server'
        if self.http_status in {413, 422}: return 'ContextTokenLimits'
        if self.http_status: return 'Request'
        if self.code in {'CONFIG_INVALID', 'CONFIG_MISSING', 'DEBUG_PATH_INVALID', 'DISABLED', 'ADAPTER_UNSUPPORTED', 'MODEL_PLACEHOLDER'}: return 'Config'
        if self.code == 'KEY_MISSING': return 'Auth'
        if self.code == 'TIMEOUT': return 'Timeout'
        if self.code == 'NETWORK_ERROR': return 'Network'
        if self.code in {'REQUEST_INVALID', 'RESPONSE_FORMAT_UNSUPPORTED'}: return 'Request'
        if self.code == 'OUTPUT_INCOMPLETE': return 'ContextTokenLimits'
        return 'MalformedResponse'

    def to_dict(self):
        return dict(code=self.code, category=self.category, message=str(self),
                    retries=self.retries, http_status=self.http_status)

    @property
    def refused_before_completion(self):
        """Rate limit, gateway failure or no connection: safe to send once more.

        A timeout is excluded because the provider may already have billed it.
        """
        return self.http_status in {429, 502, 503} or self.unsent

    def __init__(self, code: str, *, retries: int = 0, http_status: int | None = None,
                 retry_after: float | None = None, unsent: bool = False):
        self.code = code if code in MESSAGES else 'RESPONSE_INVALID'
        self.retries = retries
        self.http_status = http_status
        self.retry_after = retry_after
        self.unsent = unsent
        super().__init__(MESSAGES[self.code])
