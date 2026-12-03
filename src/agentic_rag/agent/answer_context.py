"""Answer language validation for the Agent."""


def validate_answer_language(value):
    if value not in ('auto', 'zh', 'en'):
        raise ValueError('ANSWER_LANGUAGE_INVALID')
    return value
