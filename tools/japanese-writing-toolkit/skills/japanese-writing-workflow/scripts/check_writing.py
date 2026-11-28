"""Run an optional writing check bundled in the same installed plugin."""

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory


SCRIPTS = Path(__file__).resolve().parent
MAX_MEANING_DOCUMENT_BYTES = 64 * 1024
MAX_NATURAL_DOCUMENT_BYTES = 256 * 1024
MAX_EDITING_REQUEST_BYTES = 64 * 1024
MAX_MANIFEST_BYTES = 64 * 1024
# A decoded ASCII byte can occupy six bytes as a JSON Unicode escape.
MAX_REQUEST_BYTES = 6 * (2 * MAX_NATURAL_DOCUMENT_BYTES) + 4 * 1024
MAX_LOCATIONS = 32
INPUT_TIMEOUT_SECONDS = 5
ENGINE_TIMEOUT_SECONDS = 25
ROUTES = {
    "meaning": ("nihongo", "check_meaning.py"),
    "editing": ("yomiyasu", "check_text.py"),
    "structure": ("natural-japanese", "paragraphs.py"),
    "outline": ("natural-japanese", "outline.py"),
    "readability": ("natural-japanese", "lint.py"),
    "terminology": ("natural-japanese", "terms.py"),
    "calques": ("natural-japanese", "calques.py"),
    "newfacts": ("natural-japanese", "newfacts.py"),
}
SUDACHI_PROFILES = {"outline", "readability", "terminology", "calques", "newfacts"}
PAIR_PROFILES = {"meaning", "newfacts"}
EDITING_OPTIONS = {
    "doc_type": ("pr", "article", "incident", "proposal", "minutes", "manual", "slides",
                 "essay", "formal", "promo", "mail", "paper", "script"),
    "reader": ("expert", "informed", "general"),
}
PARAGRAPH_KINDS = {"見出し": "heading", "箇条書き": "list", "表": "table", "段落": "paragraph"}
NIHONGO_CATEGORIES = {
    "数値・日時", "曜日", "コード", "URL", "発信者・権威", "確かさ・強さ",
    "程度・約束", "否定", "消えた中身", "組み合わせ",
}
# These identifiers come from the bundled engines' rule tables, not the input.
CATEGORY_ID = re.compile(r"[a-z][a-z0-9_]{0,79}")
JSON_STRUCTURE = re.compile(r'\\.|["{}\[\]:]', re.DOTALL)
JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")


class Unavailable(ValueError):
    pass


def collect_input():
    """Read stdin in a subprocess so a caller holding the pipe open cannot hang."""
    from tool_guard import CheckLimit, read_bytes

    try:
        data = read_bytes(sys.stdin.buffer, MAX_REQUEST_BYTES)
    except CheckLimit:
        return 2
    sys.stdout.buffer.write(data)
    return 0


def read_input():
    from tool_guard import capture_process, tool_environment, worker_command

    process = subprocess.Popen(
        worker_command(__file__, "collect_input", ()), env=tool_environment(),
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix",
    )
    result = capture_process(process, INPUT_TIMEOUT_SECONDS, group=True, stdout_limit=MAX_REQUEST_BYTES)
    if result.returncode == 2:
        raise ValueError
    if result.returncode != 0 or result.stderr:
        raise OSError
    return result.stdout


def decode_request(raw):
    from tool_guard import load_json

    text = raw.decode("utf-8")
    if not text.lstrip().startswith("{"):
        raise ValueError
    # The request has one flat object and at most five fields. Reject nested
    # containers or an oversized field count before allocating decoded JSON.
    in_string = False
    started = False
    fields = 0
    for match in JSON_STRUCTURE.finditer(text):
        token = match[0]
        if token == '"':
            in_string = not in_string
        elif not in_string:
            if token == "{":
                if started:
                    raise ValueError
                started = True
            elif token in ("[", "]"):
                raise ValueError
            elif token == ":":
                fields += 1
                value_start = JSON_WHITESPACE.match(text, match.end()).end()
                if fields > 5 or not text.startswith('"', value_start):
                    raise ValueError
    return load_json(text)


def read_request(raw):
    request = decode_request(raw)
    if not isinstance(request, dict):
        raise ValueError
    profile = request.get("profile")
    if not isinstance(profile, str) or profile not in ROUTES:
        raise ValueError
    allowed_keys = {"profile", "original", "final"}
    if profile == "editing":
        allowed_keys.update(EDITING_OPTIONS)
    if request.keys() - allowed_keys:
        raise ValueError
    final = request.get("final")
    if not isinstance(final, str):
        raise ValueError
    has_original = "original" in request
    if profile in PAIR_PROFILES and not has_original:
        raise ValueError
    if has_original and (profile not in PAIR_PROFILES | {"editing"} or not isinstance(request["original"], str)):
        raise ValueError
    if any(key in request and request[key] not in choices for key, choices in EDITING_OPTIONS.items()):
        raise ValueError
    if profile == "editing":
        # Check the exact payload the yomiyasu wrapper will receive.
        inputs = {key: value for key, value in request.items() if key != "profile"}
        payload = json.dumps(inputs, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > MAX_EDITING_REQUEST_BYTES:
            raise ValueError
        return request, payload

    maximum = MAX_MEANING_DOCUMENT_BYTES if profile == "meaning" else MAX_NATURAL_DOCUMENT_BYTES
    if any(len(request[key].encode("utf-8")) > maximum for key in ("original", "final") if key in request):
        raise ValueError
    return request, None


def package_entry(engine, script):
    from tool_guard import load_json, read_bytes

    if (SCRIPTS.name, SCRIPTS.parent.name, SCRIPTS.parent.parent.name) != (
        "scripts", "japanese-writing-workflow", "skills"
    ):
        raise Unavailable("package")
    root = SCRIPTS.parents[2]
    manifest = root / "plugin.json"
    entry = root / "skills" / engine / "scripts" / script
    if any(path.is_symlink() for path in (manifest, entry, *entry.parents[:3])):
        raise Unavailable("package")
    if not manifest.is_file() or not entry.is_file():
        raise Unavailable("package")
    with manifest.open("rb") as stream:
        metadata = load_json(read_bytes(stream, MAX_MANIFEST_BYTES).decode("utf-8"))
    if not isinstance(metadata, dict) or metadata.get("name") != "japanese-writing-toolkit":
        raise Unavailable("package")
    return entry


def run_check(request, entry, payload):
    from tool_guard import capture_process, tool_environment, worker_command

    profile = request["profile"]
    with TemporaryDirectory(prefix="jwt-writing-") as directory:
        if payload is not None:
            # The yomiyasu wrapper disables persistent records.
            command = [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(entry)]
        else:
            work = Path(directory)
            (work / "final.txt").write_text(request["final"], encoding="utf-8", newline="")
            arguments = ["final.txt"]
            if "original" in request:
                (work / "original.txt").write_text(request["original"], encoding="utf-8", newline="")
                arguments.insert(0, "original.txt")
            if profile != "meaning":
                arguments.append("--json")
            if profile == "readability":
                arguments.append("--reading-load")
            command = worker_command(entry, "main", arguments, site=profile in SUDACHI_PROFILES)

        process = subprocess.Popen(
            command, cwd=directory, env=tool_environment(directory),
            stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        return capture_process(process, ENGINE_TIMEOUT_SECONDS, group=True, input_data=payload)


def parse_nihongo(output):
    lines = output.splitlines()
    header = re.fullmatch(r"見直す候補は(\d{1,7})件です。", lines[0] if lines else "")
    if header is None:
        raise ValueError
    counts = {}
    for line in lines[1:]:
        match = re.fullmatch(r"- (\S+) (\d{1,7})件", line)
        if match is None:
            raise ValueError
        category, count = match.groups()
        if category not in NIHONGO_CATEGORIES or category in counts:
            raise ValueError
        counts[category] = int(count)
    if int(header[1]) != sum(counts.values()):
        raise ValueError
    return {"candidates": int(header[1]), **counts}


def rows(sequence):
    if not isinstance(sequence, list) or any(not isinstance(item, dict) for item in sequence):
        raise ValueError
    return sequence


def count(value):
    if type(value) is not int or not 0 <= value <= 1024 * 1024:
        raise ValueError
    return value


def add_location(locations, line_limits, line, category, source="final"):
    if len(locations) >= MAX_LOCATIONS or type(line) is not int or not 1 <= line <= line_limits[source]:
        return
    if not isinstance(category, str) or CATEGORY_ID.fullmatch(category) is None:
        return
    locations.add((source, line, category))


def summarize_editing(data, line_limits, locations):
    pair = "original" in line_limits
    expected = "yomiyasu-check-result" if pair else "yomiyasu-lint"
    if data["format"] != expected:
        raise ValueError
    lint = data["lint"] if pair else data
    counts = {"lint": count(lint["candidate_count"])}
    for item in rows(lint["findings"]):
        add_location(locations, line_limits, item.get("line"), item.get("rule"))
    if pair:
        diff = data["diff"]
        counts.update(diff=count(diff["candidate_count"]), meaning_risk=count(data["meaning_risk_count"]))
        for item in rows(diff["meaning_risks"]):
            add_location(locations, line_limits, item.get("old_line"), item.get("kind"), "original")
            add_location(locations, line_limits, item.get("new_line"), item.get("kind"))
    return counts


def summarize_natural(data, profile, line_limits, locations):
    if profile == "readability":
        findings = rows(data["findings"])
        reading_load = rows(data["reading_load"]["findings"])
        for item in findings + reading_load:
            add_location(locations, line_limits, item.get("line"), item.get("category"))
        return {"lint": len(findings), "reading_load": len(reading_load)}

    if profile == "newfacts":
        items = rows(data["new_items"])
        for item in items:
            for position in rows(item["lines"]):
                add_location(locations, line_limits, position.get("line"), "new_item")
        return {"new_items": len(items)}

    key = {"outline": "outline", "terminology": "terms"}.get(profile)
    items = rows(data[key] if key else data)
    for item in items:
        if profile == "structure":
            category = PARAGRAPH_KINDS.get(item.get("kind"))
        elif profile == "terminology":
            add_location(locations, line_limits, item.get("first_line"), "term")
            continue
        else:
            category = item.get("kind")
        add_location(locations, line_limits, item.get("line"), category)
    counts = {
        "structure": "units", "outline": "outline_entries",
        "terminology": "terms", "calques": "candidates",
    }
    return {counts[profile]: len(items)}


def summarize(request, output):
    from tool_guard import load_json

    profile = request["profile"]
    text = output.decode("utf-8")
    locations = set()
    line_limits = {key: len(request[key].splitlines()) + 1 for key in ("original", "final") if key in request}
    if profile == "meaning":
        counts = parse_nihongo(text)
    elif profile == "editing":
        counts = summarize_editing(load_json(text), line_limits, locations)
    else:
        counts = summarize_natural(load_json(text), profile, line_limits, locations)

    return {
        "status": "ran", "profile": profile, "engine": ROUTES[profile][0],
        "counts": counts,
        "locations": [
            {"source": source, "line": line, "category": category}
            for source, line, category in sorted(locations)
        ],
    }


def main():
    from tool_guard import DEPENDENCY_UNAVAILABLE

    try:
        if len(sys.argv) != 1:
            raise ValueError
        request, payload = read_request(read_input())
    except subprocess.TimeoutExpired:
        print(json.dumps({"status": "failed", "reason": "input_timeout"}))
        return 1
    except OSError:
        print(json.dumps({"status": "failed", "reason": "input_unavailable"}))
        return 1
    except ValueError:
        print(json.dumps({"status": "invalid_input"}))
        return 2

    profile = request["profile"]
    engine, script = ROUTES[profile]
    report = {"profile": profile, "engine": engine}
    try:
        result = run_check(request, package_entry(engine, script), payload)
        if result.returncode != 0:
            if profile in SUDACHI_PROFILES and result.stderr.strip() == DEPENDENCY_UNAVAILABLE.encode("utf-8"):
                raise Unavailable("sudachi")
            raise ValueError
        report = summarize(request, result.stdout)
        code = 0
    except Unavailable as error:
        report.update(status="unavailable", reason=str(error))
        code = 1
    except (OSError, KeyError, TypeError, ValueError, subprocess.TimeoutExpired):
        report["status"] = "failed"
        code = 1
    print(json.dumps(report, ensure_ascii=True))
    return code


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(SCRIPTS))
    raise SystemExit(main())
