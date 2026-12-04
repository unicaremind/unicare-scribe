"""Fail-closed backstop for recognizable identifiers; no claim of full anonymization.

Browser masking runs before submission and retains its reversible map locally.
Direct API clients must mask detected identifiers themselves. Raw audio reaches ASR.
"""
import re

PATTERNS = (
    re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)'),
    re.compile(r'(?<!\d)\d{17}[\dXx](?![0-9xX])'),
    re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}'),
    re.compile(r'(?:姓名|患者姓名)\s*[：:]\s*([\u4e00-\u9fff·]{2,20}|[A-Za-z][A-Za-z .-]{1,60})'),
    re.compile(r'(?:身份证号?|就诊卡号|医保号|住址|家庭地址)\s*[：:]\s*([^\s，。；,;<>]{2,100})'),
)


def require_masked(value):
    if isinstance(value, str):
        if any(pattern.search(value) for pattern in PATTERNS):
            raise ValueError('检测到未遮盖的身份信息，请先在本机去标识后再提交')
    elif isinstance(value, dict):
        for item in value.values():
            require_masked(item)
    elif isinstance(value, list):
        for item in value:
            require_masked(item)
