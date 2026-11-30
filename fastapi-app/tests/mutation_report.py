"""mutmut 결과를 HTML 한 장으로 만든다 (Jenkins publishHTML · 보고서 캡처용).

fastapi-app 폴더에서 `mutmut run` 을 마친 뒤 실행한다:
    python tests/mutation_report.py mutation_report/index.html

- 맨 위: 뮤테이션 점수와 상태별 개수
- 함수별: 몇 개를 잡았고(killed) 몇 개가 살아남았는지(survived)
- 살아남은 뮤턴트: 코드를 어떻게 바꿨는데 테스트가 못 잡았는지 (diff)
"""
import html
import re
import subprocess
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

LABELS = {                                       # mutmut 상태 → 화면에 보일 이름
    "killed": "잡음 (killed)",
    "survived": "살아남음 (survived)",
    "no tests": "테스트 없음 (no tests)",
    "timeout": "시간 초과 (timeout)",
    "suspicious": "의심 (suspicious)",
    "skipped": "건너뜀 (skipped)",
    "not checked": "아직 검사 안 함 (not checked)",
}
NOT_KILLED = ("survived", "no tests", "suspicious")   # 테스트를 보강해야 하는 상태
NAME = re.compile(r"^(?P<module>[\w.]+)\.x[_ǁ](?P<function>.+?)__mutmut_(?P<number>\d+)$")


def mutmut(*args: str) -> str:
    return subprocess.run(["mutmut", *args], capture_output=True, text=True, encoding="utf-8", check=True).stdout


def load_results() -> dict[str, str]:
    # "    main.x_period_passed__mutmut_2: survived" 형식의 줄을 읽는다
    results = {}
    for line in mutmut("results", "--all", "true").splitlines():
        name, sep, status = line.strip().rpartition(": ")
        if sep and name:
            results[name] = status
    return results


def function_of(name: str) -> str:
    match = NAME.match(name)
    return match["function"].replace("ǁ", ".") if match else name


def number_of(name: str) -> int:
    match = NAME.match(name)
    return int(match["number"]) if match else 0


def diff_of(name: str) -> str:
    lines = mutmut("show", name).splitlines()
    return "\n".join(line for line in lines[1:] if line.strip())   # 첫 줄("# 이름: 상태")은 따로 보여 준다


def render(results: dict[str, str]) -> str:
    counts = Counter(results.values())
    tested = len(results) - counts["skipped"] - counts["not checked"]   # 실제로 테스트를 돌린 뮤턴트만
    score = (counts["killed"] + counts["timeout"]) / tested * 100 if tested else 0.0

    by_function: dict[str, Counter] = defaultdict(Counter)
    for name, status in results.items():
        by_function[function_of(name)][status] += 1

    escape = html.escape
    rows = "\n".join(
        f"<tr><td>{escape(LABELS.get(status, status))}</td><td>{n}</td></tr>"
        for status, n in sorted(counts.items(), key=lambda item: -item[1]))
    function_rows = "\n".join(
        f"<tr><td><code>{escape(func)}</code></td><td>{sum(c.values())}</td><td>{c['killed'] + c['timeout']}</td>"
        f"<td>{sum(c[s] for s in NOT_KILLED)}</td></tr>"
        for func, c in sorted(by_function.items(), key=lambda item: (-sum(item[1][s] for s in NOT_KILLED), item[0])))
    survivors = sorted((n for n, s in results.items() if s in NOT_KILLED), key=lambda n: (function_of(n), number_of(n)))
    survivor_blocks = "\n".join(
        f"<h3><code>{escape(name)}</code> — {escape(LABELS.get(results[name], results[name]))}</h3>"
        f"<pre>{escape(diff_of(name))}</pre>"
        for name in survivors) or "<p>살아남은 뮤턴트가 없습니다.</p>"

    return f"""<!doctype html>
<html lang="ko">
<head>
<meta charset="utf-8">
<title>뮤테이션 테스트 결과</title>
</head>
<body>
<h1>뮤테이션 테스트 결과 (mutmut)</h1>
<p>대상: <code>fastapi-app/main.py</code> · 만든 시각: {datetime.now().strftime("%Y-%m-%d %H:%M")}</p>
<h2>뮤테이션 점수: {score:.1f}% ({counts["killed"] + counts["timeout"]} / {tested})</h2>
<p>코드를 일부러 조금씩 바꾼 뮤턴트를 만들어 테스트를 돌렸을 때, 테스트가 실패해 바뀐 것을 알아챈(잡은) 비율입니다.</p>
<table border="1" cellpadding="4">
<tr><th>상태</th><th>개수</th></tr>
{rows}
<tr><th>합계</th><th>{len(results)}</th></tr>
</table>
<h2>함수별 결과 (살아남은 것이 많은 순)</h2>
<table border="1" cellpadding="4">
<tr><th>함수</th><th>뮤턴트</th><th>잡음</th><th>못 잡음</th></tr>
{function_rows}
</table>
<h2>못 잡은 뮤턴트 {len(survivors)}개 — 이 변경을 잡는 테스트가 없다</h2>
<p><code>-</code> 줄이 원래 코드, <code>+</code> 줄이 뮤턴트입니다.</p>
{survivor_blocks}
</body>
</html>
"""


def main() -> None:
    output = Path(sys.argv[1] if len(sys.argv) > 1 else "mutation_report/index.html")
    results = load_results()
    if not results:
        sys.exit('결과가 없습니다 — 먼저 fastapi-app 폴더에서 "mutmut run" 을 실행하세요.')
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render(results), encoding="utf-8")
    counts = Counter(results.values())
    print(f"{output} — 뮤턴트 {len(results)}개: " + ", ".join(f"{k} {v}" for k, v in counts.most_common()))


if __name__ == "__main__":
    main()
