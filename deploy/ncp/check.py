"""상담 기록을 남기지 않고 VM 또는 도메인에서 실제 API 동작을 확인합니다."""

import argparse
import json
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def check(base_url, ai):
    for path in ("/web", "/web-no-rag"):
        with urlopen(base_url + path, timeout=10) as response:
            if response.headers.get_content_type() != "text/html" or b"<title>" not in response.read():
                raise ValueError(f"{path}에서 웹 화면을 받지 못했습니다.")
        print(f"{path} 화면 정상", flush=True)

    data = json.dumps({"query": "대전 청년 월세지원"}).encode()
    for path in (["/search-no-rag", "/search"] if ai else ["/search-no-rag"]):
        print(f"{path} 확인 중…", flush=True)
        request = Request(base_url + path, data=data, headers={"Content-Type": "application/json"})
        with urlopen(request, timeout=360 if path == "/search" else 30) as response:
            result = json.load(response)
        if not result.get("results"):
            raise ValueError(f"{path}에서 정책을 찾지 못했습니다.")
        if path == "/search" and not result.get("answer", "").strip():
            raise ValueError("Ollama 답변이 비어 있습니다.")
        print(f"{path} 정상 · 첫 정책은 {result['results'][0]['policy_name']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:18001")
    parser.add_argument("--ai", action="store_true", help="Ollama 답변 생성까지 확인")
    args = parser.parse_args()
    try:
        check(args.url.rstrip("/"), args.ai)
    except HTTPError as exc:
        raise SystemExit(f"{exc.url} HTTP {exc.code} · {exc.read(512).decode(errors='replace')}") from exc
    except (URLError, OSError, ValueError, KeyError) as exc:
        raise SystemExit(f"점검 실패 · {exc}") from exc
