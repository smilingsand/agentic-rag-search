"""Known-secret redaction and content-free summaries; never serialize exceptions."""
import hashlib
import json


def fingerprint(text):
    return dict(chars=len(text), sha256=hashlib.sha256(text.encode('utf-8')).hexdigest())


class SafeData:
    def __init__(self, secrets=()):
        self._secrets = tuple(v for v in secrets if isinstance(v, str) and v)

    def clean(self, value):
        if isinstance(value, str):
            for secret in self._secrets: value = value.replace(secret, '[REDACTED]')
            return value
        if isinstance(value, dict): return {self.clean(k):self.clean(v) for k,v in value.items()}
        if isinstance(value, (list,tuple)): return [self.clean(v) for v in value]
        return value

    def json(self, value):
        return json.dumps(self.clean(value), ensure_ascii=False, separators=(',', ':'), allow_nan=False)
