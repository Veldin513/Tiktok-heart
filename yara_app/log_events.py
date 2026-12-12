"""Use the same severity in diagnostic counts, journal filters and row colours."""

import re

_ERROR = re.compile(r'\[(?:error|critical|fatal)\]|\b(?:error|fatal|critical)(?=:|\s|$)|traceback|exception\b|\bошибка\b')
_SUCCESS = re.compile(r'✅|\bsuccess\b(?!\s*[:=]\s*(?:0|false))|\bуспех\b|\bуспешно\b')


def classify_log_line(line: str) -> str:
    low = line.lower()
    if _ERROR.search(low):
        return "error"
    if "warning" in low or "предупрежд" in low:
        return "warning"
    if _SUCCESS.search(low):
        return "success"
    if "[debug]" in low:
        return "debug"
    if "[info]" in low:
        return "info"
    return ""
