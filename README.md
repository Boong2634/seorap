# 서랍 · Seorap

내 PC에서 실행하는 개인용 AI 자료 정리·검색 서비스입니다. 문서, 캡처, 메모, 링크를 한곳에 보관하고 기억나는 문구로 원문을 다시 찾습니다.

## 실행

Docker Desktop 또는 Docker Compose를 실행한 뒤 저장소 루트에서 다음 명령을 입력합니다.

    docker compose -f seorap-server/compose.yaml up -d --build

브라우저에서 [서랍 열기](http://127.0.0.1:8765/). 원본과 SQLite 검색 데이터는 Docker의 seorap-data 볼륨에 보관합니다.

## 사용 예시

- **보관함**에 파일을 끌어 놓거나 메모를 씁니다. ChatGPT를 연결하면 본문을 자동으로 분류하고 요약합니다.
- **이미지 검색**으로 캡처 속 문구를 찾아 원본의 글자 위치를 엽니다.
- **자료 지도**에서 관련된 자료를 2D·3D로 살펴봅니다. 연결 예제에서 최초 공지와 변경 공지의 마감일을 비교할 수 있습니다.
- **작업대**에 원문의 일부를 발췌하고 의견을 붙입니다. 카드에서 원래 문단으로 돌아갈 수 있습니다.

AI 기능을 사용하려면 설정에서 본인 ChatGPT 계정을 연결하고 구독 사용을 켜세요. AI 처리에 필요한 이미지와 본문 일부가 전송됩니다. [연결 방법과 백업 안내](seorap-server/README.md)

## 개발 및 테스트

웹 화면은 [HTML 및 JavaScript](output/seorap-shop-preview.html), 서버는 [FastAPI](seorap-server/seorap), 검색은 SQLite FTS5를 사용합니다. Python 3.12 가상 환경에서 아래 명령을 실행합니다.

    cd seorap-server
    python -m pip install -r requirements-test.txt
    python -m pytest -q
