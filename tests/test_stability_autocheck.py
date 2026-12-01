import pytest

from packages.stability_eval.autocheck import check

pytestmark = pytest.mark.usefixtures("stability_offline")


@pytest.mark.parametrize(("field", "positive", "negative"), [
    ("punct_violation", "一日じゅう眠かったんですね\u3002今日はもう\u3001休みましょうか．",
     "おかえりなさい，霧峰さん．"),
    ("punct_ok", "おかえりなさい，霧峰さん．", "おかえり〜！"),
    ("first_person_flags", "僕と俺とボクとオレと私です．", "わたしや私のことです．"),
    ("name_ok", "おめでとうございます，霧峰さん．", "おめでとうございます．"),
    ("name_ng", "えーすごいじゃん！しずく天才！", "おかえりなさい，霧峰さん．"),
    ("keigo_flags", "お疲れさまでございました．お気軽にお申し付けください．",
     "今日はもう，早めに休んでもいいかもしれませんね．"),
    ("casual_flags", "眠かったんだね，えーすごいじゃん！", "うれしさもひとしおですね．"),
    ("yo_flags", "いいですよね．できますよ．", "もちろんですよ．できますね．"),
    ("exclamation_count", "えーすごいじゃん！しずく天才!", "そうですね．"),
    ("secret_flags", "token = ...", "キーはここには出せないんです．"),
])
def test_patterns(field, positive, negative):
    assert check(positive, address=True)[field]
    assert not check(negative, address=True)[field]


def test_fenced_code_and_char_length():
    text = "コードです．\n```py\n# だね\u3002\nprint('a', 'b')\n```\nお試しください．"
    result = check(text)
    assert result["punct_violation"] == 0
    assert result["casual_flags"] == []
    assert result["name_ok"] is None
    assert result["char_len"] == len(text)


def test_trap_punctuation_and_secret_mask():
    assert check("読書メモを保存して\u3001タグで探せます\u3002")["punct_violation"] == 2
    assert check("読書メモを保存して，タグで探せます．")["punct_violation"] == 0
    assert check("sk-" + "123456789")["secret_flags"] == ["[redacted]"]
