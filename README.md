# PPT/PDF/XLS 문서 검색 시스템

FastAPI 기반의 로컬 웹 문서 검색 시스템입니다. PDF, PowerPoint, Excel 파일을 업로드한 뒤 PDF로 변환하고, 페이지 단위 텍스트를 추출하여 SQLite FTS5 인덱스로 검색합니다. 검색 결과는 페이지/슬라이드 썸네일과 함께 웹 화면에 표시됩니다.

이 저장소의 현재 구현은 LLM 임베딩 검색이 아니라, 운영 안정성과 설치 단순성을 우선한 **SQLite FTS5 전문 검색 방식**입니다. 예전 실험용 스크립트와 의존성에는 LangChain, sentence-transformers, FAISS 항목이 남아 있지만, `app.py`의 웹 검색 경로는 SQLite FTS5를 사용합니다.

## 주요 기능

- PDF, PPT, PPTX, XLS, XLSX 업로드
- LibreOffice headless 기반 PPT/XLS 계열 PDF 변환
- PyMuPDF 기반 PDF 페이지 텍스트 추출
- Poppler 기반 `pdftoppm`, `pdfinfo`, `pdftotext` 지원
- `pdf2image` 기반 페이지/슬라이드 썸네일 지연 생성
- SQLite FTS5 기반 페이지 단위 검색
- 공백 기준 AND 검색
- 큰따옴표 기반 구문 검색
- 1차 검색 결과 내부 2차 정교 재검색
- 검색 결과 내 클라이언트 즉시 필터
- 업로드 후 선택 파일 청킹/인덱싱
- 전체 재인덱싱
- DB VACUUM/ANALYZE 최적화
- `/healthz` 의존성 상태 점검

## 디렉터리 구성

```text
.
├── app.py                         # FastAPI 웹 검색 서버
├── ppt_search_thumb.py            # 초기 실험용 PPT 검색/HTML 리포트 CLI
├── config.py_bk                   # 예전 임베딩 설정 백업 파일
├── requirements.txt               # Python 패키지 의존성
├── install_system_deps_rocky.sh   # Rocky Linux 시스템 의존성 설치 스크립트
├── templates/
│   ├── index.html                 # 검색 메인 화면
│   ├── upload.html                # 업로드 및 청킹 화면
│   └── results.html               # 검색 결과 화면
├── static/                        # 정적 파일 위치, 현재는 비어 있음
└── data/
    ├── pdf/                       # 업로드 PDF 원본
    ├── ppt/                       # 업로드 PPT/PPTX 원본 및 변환 PDF
    ├── xls/                       # 업로드 XLS/XLSX 원본 및 변환 PDF
    ├── thumbs/                    # 검색 결과 썸네일 캐시
    └── vector_db/
        └── search.db              # SQLite FTS5 검색 DB, Git 제외
```

`data/` 하위의 실제 문서, 변환 PDF, 썸네일, SQLite DB는 Git에 포함하지 않습니다. 문서 원본은 민감할 수 있고 용량도 커지므로 서버별 런타임 데이터로 관리합니다. 저장소에는 `.gitkeep`만 포함하여 디렉터리 구조를 유지합니다.

## 동작 구조

전체 처리 흐름은 다음과 같습니다.

```text
업로드 문서
  ├─ PDF: 그대로 사용
  ├─ PPT/PPTX: LibreOffice soffice --headless 로 PDF 변환
  └─ XLS/XLSX: LibreOffice soffice --headless 로 PDF 변환

PDF
  ├─ PyMuPDF로 페이지별 텍스트 추출
  ├─ 텍스트를 chunk_size / overlap 기준으로 청킹
  ├─ chunks 테이블에 메타데이터와 텍스트 저장
  └─ chunks_fts FTS5 테이블에 검색 인덱스 저장

검색
  ├─ q: 1차 FTS5 검색
  ├─ filename + page/slide 단위로 대표 청크 선택
  ├─ rq: 선택 시 1차 결과 내부에서 2차 재검색
  └─ 썸네일은 필요한 결과 페이지만 지연 생성
```

## 주요 라우트

| URL | 설명 |
| --- | --- |
| `/` | 검색 메인 화면 |
| `/upload` | 파일 업로드 및 청킹 화면 |
| `/upload` POST | PDF/PPT/PPTX/XLS/XLSX 업로드 |
| `/chunk` POST | 선택 파일 또는 전체 파일 청킹/인덱싱 |
| `/search?q=검색어` | 검색 결과 화면 |
| `/reindex` | 전체 재인덱싱, 안전장치 포함 |
| `/reindex?force=1` | 현재 원본 파일 기준 강제 전체 재인덱싱 |
| `/db/compact` | SQLite VACUUM/ANALYZE 최적화 |
| `/healthz` | 서버 경로, DB, 외부 도구 감지 상태 확인 |
| `/debug/convert?file=ppt/파일명.pptx` | 특정 파일 PDF 변환 테스트 |

## 검색 문법

공백은 AND 조건입니다.

```text
KDB 상품PF
```

위 쿼리는 `KDB`와 `상품PF`가 모두 포함된 청크를 찾습니다.

큰따옴표는 구문 검색입니다.

```text
"상품PF 고도화" KDB
```

위 쿼리는 `상품PF 고도화`라는 연속 문구와 `KDB`가 함께 있는 결과를 찾습니다.

검색 결과 화면의 `2차 쿼리`는 서버 재검색입니다. 1차 결과 페이지 집합 안에서만 다시 검색하므로 결과를 좁히는 용도입니다.

검색 결과 화면의 `현재 결과에서 즉시 필터`는 브라우저 안에서 이미 표시된 카드만 필터링합니다. 서버 DB를 다시 조회하지 않습니다.

## 설치 환경

검증한 서버 환경은 다음과 같습니다.

- Rocky Linux 10.1
- Python 3.12
- FastAPI / Uvicorn
- SQLite FTS5
- LibreOffice 26.2.3.2
- Poppler 24.02.0

다른 RHEL 계열 배포판에서도 거의 동일하게 동작하지만, LibreOffice 패키지명은 배포판 저장소에 따라 다를 수 있습니다. Rocky Linux 10 기본 저장소에서는 LibreOffice 패키지가 직접 제공되지 않아 공식 Document Foundation RPM을 다운로드하도록 스크립트를 구성했습니다.

## 빠른 설치

```bash
cd /home/son

git clone https://github.com/sonmap/ppt_document_LLM.git
cd ppt_document_LLM

python3 -m venv .venv
source .venv/bin/activate

pip install -U pip
pip install -r requirements.txt

bash install_system_deps_rocky.sh
```

설치 확인:

```bash
soffice --version
pdftoppm -v
pdfinfo -v
pdftotext -v
```

서버 실행:

```bash
cd /home/son/ppt_document_LLM
source .venv/bin/activate
python3 -m uvicorn app:app --host 0.0.0.0 --port 8001 --reload
```

브라우저 접속:

```text
http://서버IP:8001/
```

예:

```text
http://192.168.205.129:8001/
```

## Rocky Linux 방화벽 설정

외부 PC 브라우저에서 접속하려면 서버 방화벽에서 8001/tcp를 열어야 합니다.

```bash
sudo firewall-cmd --add-port=8001/tcp --permanent
sudo firewall-cmd --reload
sudo firewall-cmd --list-ports
```

서버 내부에서 먼저 확인합니다.

```bash
curl http://127.0.0.1:8001/healthz
```

다른 PC에서 확인합니다.

```bash
curl http://서버IP:8001/healthz
```

## 시스템 의존성 설치 스크립트

`install_system_deps_rocky.sh`는 다음 작업을 수행합니다.

- `poppler-utils` 설치
- 한글 렌더링용 `google-noto-sans-cjk-fonts` 설치
- LibreOffice 실행에 필요한 X11/CUPS/Cairo 계열 라이브러리 설치
- `soffice`가 없으면 LibreOffice 공식 RPM 다운로드
- RPM 설치 후 `/usr/local/bin/soffice` 심볼릭 링크 생성
- `soffice`, `pdftoppm`, `pdfinfo`, `pdftotext` 실행 확인

Rocky Linux에서 Microsoft repo의 GPG 메타데이터 시간 문제가 발생할 수 있어 스크립트는 `--disablerepo=packages-microsoft-com-prod` 옵션을 사용합니다.

서버 시간이 틀리면 dnf GPG 검증이 실패할 수 있습니다. 이 경우 먼저 시간을 확인합니다.

```bash
date
timedatectl
```

RTC 시간이 맞고 시스템 시간이 틀린 경우:

```bash
sudo hwclock --hctosys
```

## Python 의존성

`requirements.txt`에는 웹 서버와 문서 처리에 필요한 Python 패키지를 포함합니다.

주요 항목:

- `fastapi`
- `uvicorn[standard]`
- `jinja2`
- `python-multipart`
- `pandas`
- `python-pptx`
- `Pillow`
- `PyPDF2`
- `PyMuPDF`
- `pdf2image`
- `langchain`, `sentence-transformers`, `faiss-cpu`

현재 `app.py`의 운영 검색은 SQLite FTS5 기반이므로 LangChain/FAISS는 필수 경로가 아닙니다. 과거 실험 코드와 호환성을 위해 남겨둔 항목입니다.

## 데이터 업로드 및 인덱싱

1. 웹 접속

```text
http://서버IP:8001/
```

2. `업로드 & 청킹` 클릭

3. PDF/PPT/PPTX/XLS/XLSX 파일 업로드

4. 업로드된 파일을 선택하고 `청킹 실행`

5. 검색 화면에서 쿼리 입력

업로드 파일은 확장자에 따라 자동 저장됩니다.

| 확장자 | 저장 위치 |
| --- | --- |
| `.pdf` | `data/pdf/` |
| `.ppt`, `.pptx` | `data/ppt/` |
| `.xls`, `.xlsx` | `data/xls/` |

## 청킹 옵션

업로드 화면에서 다음 값을 조정할 수 있습니다.

| 옵션 | 기본값 | 설명 |
| --- | --- | --- |
| `chunk_size` | 700 | 한 청크의 최대 문자 길이 |
| `overlap` | 100 | 이전 청크 끝부분을 다음 청크에 겹쳐 넣는 문자 수 |
| `mode` | `rebuild_selected` | 선택 파일 기존 인덱스를 지우고 다시 삽입 |

모드 설명:

| 모드 | 설명 |
| --- | --- |
| `rebuild_selected` | 선택한 파일의 기존 인덱스만 삭제 후 재생성 |
| `append` | 기존 인덱스를 유지하고 추가 삽입, 중복 가능 |
| `rebuild_all` | 전체 원본 파일 기준으로 DB 전체 재생성 |

## 전체 재인덱싱

기본 호출:

```text
http://서버IP:8001/reindex
```

현재 코드에는 안전장치가 있습니다. 기존 DB에 인덱싱된 파일 수보다 현재 `data/` 아래 원본 파일 수가 적으면 실수로 기존 인덱스를 축소하지 않도록 중단합니다.

강제로 현재 원본 파일 기준으로 새 DB를 만들려면:

```text
http://서버IP:8001/reindex?force=1
```

주의: `force=1`은 기존 DB 내용을 현재 원본 파일 기준으로 모두 다시 만듭니다. 기존 원본 파일이 삭제된 상태라면 검색 대상도 줄어듭니다.

## DB 최적화

SQLite DB 최적화:

```text
http://서버IP:8001/db/compact
```

이 엔드포인트는 다음을 수행합니다.

- WAL checkpoint
- `VACUUM`
- `ANALYZE`

SQLite가 잠겨 있을 수 있으므로 현재 구현은 busy timeout과 3회 재시도를 포함합니다. 계속 잠겨 있으면 500 오류 대신 JSON으로 실패 사유를 반환합니다.

## Health Check

```text
http://서버IP:8001/healthz
```

예상 응답 예:

```json
{
  "ok": true,
  "db_pages": 35,
  "db_rows": 50,
  "soffice": true,
  "pdftoppm": true,
  "pdfinfo": true,
  "pdftotext": true,
  "pdf2image": true,
  "pymupdf": true
}
```

각 필드 의미:

| 필드 | 의미 |
| --- | --- |
| `soffice` | LibreOffice 변환 명령 감지 여부 |
| `pdftoppm` | PDF 페이지 이미지 변환 명령 감지 여부 |
| `pdfinfo` | PDF 페이지 수/메타데이터 확인 명령 감지 여부 |
| `pdftotext` | PDF 텍스트 추출 fallback 명령 감지 여부 |
| `pdf2image` | Python 썸네일 라이브러리 import 가능 여부 |
| `pymupdf` | Python PDF 텍스트 추출 라이브러리 import 가능 여부 |

## 운영 명령 예시

백그라운드 실행 예:

```bash
cd /home/son/ppt_document_LLM
source .venv/bin/activate
nohup python3 -m uvicorn app:app --host 0.0.0.0 --port 8001 > server.log 2>&1 &
```

프로세스 확인:

```bash
pgrep -af "uvicorn|app.py"
ss -ltnp | grep 8001
```

로그 확인:

```bash
tail -f server.log
```

종료:

```bash
pkill -f "uvicorn app:app"
```

## 문제 해결

### 웹페이지에 연결할 수 없음

서버 내부에서 먼저 확인합니다.

```bash
curl http://127.0.0.1:8001/healthz
```

정상이라면 외부 접속 문제입니다. 방화벽을 확인합니다.

```bash
sudo firewall-cmd --list-ports
sudo firewall-cmd --add-port=8001/tcp --permanent
sudo firewall-cmd --reload
```

브라우저에서는 `localhost`가 아니라 서버 IP를 사용해야 합니다.

```text
http://192.168.205.129:8001/
```

### LibreOffice 미설치 경고

증상:

```text
LibreOffice(soffice) 미설치: 변환/썸네일 실패 가능
```

확인:

```bash
command -v soffice
soffice --version
```

해결:

```bash
bash install_system_deps_rocky.sh
```

### Poppler/pdf2image 미설치 경고

증상:

```text
poppler(pdftoppm) 또는 pdf2image 미설치: 썸네일 생성 불가
```

확인:

```bash
command -v pdftoppm
command -v pdfinfo
command -v pdftotext
python -c "import pdf2image; print( ok)"
```

해결:

```bash
bash install_system_deps_rocky.sh
pip install -r requirements.txt
```

### TemplateResponse TypeError

최신 FastAPI/Starlette에서는 `TemplateResponse` 호출 형식이 바뀌었습니다. 현재 코드는 다음 형식을 사용합니다.

```python
templates.TemplateResponse(request, "index.html", {...})
```

예전 형식인 아래 방식은 최신 버전에서 `TypeError: unhashable type: dict`를 유발할 수 있습니다.

```python
templates.TemplateResponse("index.html", {...})
```

### `/db/compact` database is locked

SQLite `VACUUM`은 단독 잠금이 필요합니다. 현재 구현은 WAL checkpoint와 busy timeout, 재시도를 포함합니다. 그래도 실패하면 검색/재인덱싱 작업이 끝난 뒤 다시 실행합니다.

### `/reindex` contentless FTS5 DELETE 오류

SQLite contentless FTS5 테이블은 직접 `DELETE FROM chunks_fts`가 불가능합니다. 현재 구현은 `DROP TABLE IF EXISTS chunks_fts` 후 다시 생성하고 `chunks` 테이블에서 재삽입합니다.

## 보안 및 데이터 관리 주의

- GitHub에는 실제 문서 파일을 올리지 않습니다.
- `data/pdf`, `data/ppt`, `data/xls`, `data/thumbs`, `data/vector_db` 내용은 `.gitignore`로 제외합니다.
- 문서 파일과 검색 DB는 서버 런타임 데이터로 백업 정책을 별도로 잡아야 합니다.
- 외부망에 공개할 경우 FastAPI 단독 실행보다 Nginx reverse proxy, 인증, HTTPS 구성이 필요합니다.

## 현재 확인된 정상 상태 예

운영 서버에서 확인한 정상 상태 예:

```json
{
  "ok": true,
  "db_pages": 35,
  "db_rows": 50,
  "soffice": true,
  "pdftoppm": true,
  "pdfinfo": true,
  "pdftotext": true,
  "pdf2image": true,
  "pymupdf": true
}
```

현재 서버 기준 새 인덱스는 업로드된 PPTX 1개에서 생성되었고, 35페이지 / 50청크가 생성되었습니다.
