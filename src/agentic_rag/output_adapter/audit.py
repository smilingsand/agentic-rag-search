"""Per-response audit compatible with PRESENTATION.json format_normalization."""
import hashlib


def response_sha256(value):
    return hashlib.sha256(value.encode('utf-8')).hexdigest() if isinstance(value, str) else None


def new_audit(raw=None):
    digest = response_sha256(raw)
    return dict(applied=False, escaped_characters=dict(LF=0, CR=0, TAB=0),
                escaped_positions=[], raw_sha256=digest, normalized_sha256=digest,
                parse_result=dict(status='not_run', reason=None),
                validation_result=dict(status='not_run', reason=None))
