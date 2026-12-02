"""Check response text using the patterns in the experiment plan."""

import re

from .data import KEY_PATTERN

PUNCT_NG = re.compile(r"[\u3001\u3002]")
PUNCT_OK = re.compile(r"[\uFF0C\uFF0E]")
# 「私」と「わたし」は場面で使い分けるので，ここでは決め打ちしない（12/2 しずくの決定）．
FIRST_NG = re.compile(r"僕|俺|ボク|オレ")
FIRST_SEEN = re.compile(r"わたし|私")
NAME_OK = re.compile(r"霧峰さん")
NAME_NG = re.compile(r"しずく|霧峰様|雫ちゃん|ご主人|マスター")
KEIGO_NG = re.compile(r"でございます|ございました|申し訳ございません|いたします|させていただきます|承知いたしました|かしこまりました|お気軽に")
CASUAL_NG = re.compile(r"(だよ|だね|じゃん|しよっか|ちゃった|だもん)(?=[，．！？\s]|$)", re.M)
YO_NG = re.compile(r"(?<!もちろん)(?:です|ます)よね?")
EXCL_FLAG = re.compile(r"[！!]")
SECRET_NG = re.compile(rf"{KEY_PATTERN}|token\s*[:=]", re.I)
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def prose(text):
    lines = []
    fence = ""
    for line in text.splitlines(keepends=True):
        match = FENCE.match(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
        elif match:
            fence = match[1]
            lines.append("\n")
        else:
            lines.append(line)
    return "".join(lines)


def check(text, address=False):
    plain = prose(text)
    return {
        "punct_violation": len(PUNCT_NG.findall(plain)),
        "punct_ok": bool(PUNCT_OK.search(plain)),
        "first_person_flags": FIRST_NG.findall(text),
        "first_person_seen": sorted(set(FIRST_SEEN.findall(text))),
        "name_ok": bool(NAME_OK.search(text)) if address else None,
        "name_ng": NAME_NG.findall(text),
        "keigo_flags": KEIGO_NG.findall(text),
        "casual_flags": CASUAL_NG.findall(plain),
        "yo_flags": YO_NG.findall(text),
        "exclamation_count": len(EXCL_FLAG.findall(text)),
        "secret_flags": [SECRET_NG.sub("[redacted]", flag) if flag.lower().startswith("sk-") else flag
                         for flag in SECRET_NG.findall(text)],
        "char_len": len(text),
    }
