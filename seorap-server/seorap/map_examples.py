import io
from pathlib import Path

from .application import MIME, clean_segments, empty_item
from .parsers import extract, segment

CHAT_ID = "map-demo-chat"
NOTICE_ID = "map-demo-notice"
MEMO_ID = "map-demo-memo"
EXAMPLE_IDS = {CHAT_ID, NOTICE_ID, MEMO_ID}
CHAT_TEXT = "동네 가게 리브랜딩 조사 과제의 제출 마감은 12월 4일 오후 6시입니다."
NOTICE_TEXT = "제출 마감을 12월 4일 오후 6시에서 12월 6일 오후 6시로 변경합니다."
MEMO_TEXT = "동네 가게 리브랜딩 조사 과제 마감이 12월 6일 오후 6시로 바뀌었다."
EXAMPLE_LINKS = (
    (CHAT_ID, NOTICE_ID, "changed", "첫 공지의 12월 4일 마감이 변경 공지에서 12월 6일로 연장됐어요.", CHAT_TEXT, NOTICE_TEXT),
    (CHAT_ID, MEMO_ID, "shared", "가게 리브랜딩 조사 과제의 첫 안내와, 변경된 마감일을 적어 둔 개인 메모예요.", CHAT_TEXT, MEMO_TEXT),
    (NOTICE_ID, MEMO_ID, "support", "변경 공지의 새 마감인 12월 6일 오후 6시를 개인 메모에도 반영했어요.", NOTICE_TEXT, MEMO_TEXT),
)


def seed_examples(storage):
    folder = Path(__file__).with_name("demo")
    notice = folder / "notice.pdf"
    if not notice.is_file():
        notice = Path(__file__).resolve().parents[2] / "output" / "pdf" / "seorap-map-example-notice.pdf"
    chat_segments = [
        {**segment("최초 안내", CHAT_TEXT), "imageBox":[0.17, 0.40, 0.82, 0.55]},
        {**segment("제출 형식", "과제 자료는 사례 사진과 조사 내용을 담은 PDF로 제출해 주세요."),
         "imageBox":[0.17, 0.70, 0.82, 0.89]},
    ]
    records = (
        (CHAT_ID, "과제 단체 대화 캡처", folder/"capture.png", "PNG", "image", chat_segments),
        (NOTICE_ID, "동네 가게 리브랜딩 조사 변경 공지", notice, "PDF", "doc", None),
        (MEMO_ID, "동네 가게 리브랜딩 조사 메모", folder/"memo.md", "MD", "memo", None),
    )
    with storage.connect(write=True) as db:
        if storage.setting(db, "map-examples-installed", False):
            return
        for key, title, path, fmt, kind, segments in records:
            if storage.item(db, key):
                continue
            blob = storage.store_blob(io.BytesIO(path.read_bytes()))
            blob["type"] = MIME.get(fmt, "text/markdown")
            item = empty_item(key, title, f"{title}.{fmt.lower()}", fmt, kind)
            item.update(topic="school", tags=["지도 예제", "리브랜딩 조사"], sample=True, blob=blob,
                        created=1_795_449_600_000,
                        segments=clean_segments(segments if segments is not None else extract(path, fmt)))
            storage.put_item(db, item)
        storage.put_setting(db, "map-examples-installed", True)


def example_connections(key, items):
    def evidence(item, quote):
        return next(({"location":part["location"], "quote":quote} for part in item["segments"] if quote in part["text"]), None)

    edges = []
    for left, right, kind, reason, left_quote, right_quote in EXAMPLE_LINKS:
        if key not in (left, right):
            continue
        if key == right:
            left, right, left_quote, right_quote = right, left, right_quote, left_quote
        if right not in items:
            continue
        source, target = evidence(items[left], left_quote), evidence(items[right], right_quote)
        if source and target:
            edges.append({"targetId":right, "kind":kind, "reason":reason, "from":source, "to":target})
    return edges
