"""Language selection for answer headings."""
import re


def heading_language(setting, question='', answer=''):
    if setting in {'zh','en'}: return setting
    sample=question or answer
    chinese=len(re.findall(r'[\u3400-\u9fff]',sample))
    words=len(re.findall(r'[A-Za-z]+',sample))
    return 'zh' if chinese and chinese>=words else 'en'
