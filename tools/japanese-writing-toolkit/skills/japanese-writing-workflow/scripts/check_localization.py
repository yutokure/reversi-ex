"""Compare authorized localization input from a bounded UTF-8 JSON request on stdin."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys
from dataclasses import dataclass
from html.entities import html5

MAX_REQUEST_BYTES = 512 * 1024
MAX_DOCUMENT_BYTES = 64 * 1024
MAX_DEPTH = 32
MAX_TARGETS = 64

FORMATS = {"json", "text", "yaml", "po", "markdown", "icu"}
JSON_WHITESPACE = re.compile(r"[ \t\r\n]*")
JSON_ESCAPE = re.compile(r'\\(?:u[0-9A-Fa-f]{4}|["\\/bfnrt])')
REQUEST_STRUCTURE = re.compile(r'\\.|["{}\[\]]', re.DOTALL)
SURROGATE = re.compile(r"[\ud800-\udfff]")
IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_.-]*"
LEGACY_ENTITY_NAMES = frozenset(name for name in html5 if not name.endswith(";"))
MAX_LEGACY_ENTITY_LENGTH = max(map(len, LEGACY_ENTITY_NAMES))
ENTITY = r"&(?:#[xX][0-9A-Fa-f]+;?|#[0-9]+;?|[A-Za-z][A-Za-z0-9]*;?)"
PRINTF = (
    r"%(?:[1-9][0-9]{0,4}\$)?[-+#0 ']{0,8}(?:[0-9]{1,8}|\*(?:[1-9][0-9]{0,4}\$)?)?"
    r"(?:\.(?:[0-9]{0,8}|\*(?:[1-9][0-9]{0,4}\$)?))?"
    r"(?:hh|ll|[hljztL])?[diouxXfFeEgGaAcspn]"
)
URL = r"""(?<![A-Za-z0-9_+.-])(?i:https?://|mailto:)[^\s<>"`{}\[\]、。！？]+"""
PATH_AFTER_VARIABLE = re.compile(r"/[A-Za-z0-9._~-]")
PATH_BEFORE_VARIABLE = re.compile(r"[A-Za-z0-9._~-]/")
AMBIGUOUS_CODE_BLOCK = r"(?m:(?:^|(?<=\r))(?: {0,3}~{3,}|(?: {4}|\t)[ \t]*\S))"
TAG = r"""</?[A-Za-z][A-Za-z0-9-]*(?:[ \t]+[A-Za-z_:][A-Za-z0-9_.:-]*(?:=(?:"[^"<>\r\n]*"|'[^'<>\r\n]*'))?)*[ \t]*/?>"""
VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}
PROSE_TAGS = {
    "a", "abbr", "b", "blockquote", "cite", "div", "em", "figcaption", "h1", "h2", "h3",
    "h4", "h5", "h6", "i", "li", "mark", "ol", "p", "q", "rp", "rt", "ruby", "s", "small",
    "span", "strong", "sub", "sup", "u", "ul",
}
TOKENS = re.compile(
    rf"(?P<url>{URL})"
    r"|(?P<code>`[^`\r\n]+`)"
    rf"|(?P<named>\{{\{{{IDENTIFIER}\}}\}}|[%$]\{{{IDENTIFIER}\}}|\{{{IDENTIFIER}\}})"
    rf"|(?P<unsupported>%%{IDENTIFIER}%%|#{IDENTIFIER}#|{AMBIGUOUS_CODE_BLOCK})"
    rf"|(?P<printf>{PRINTF}|%%)"
    rf"|(?P<tag>{TAG})"
    rf"|(?P<entity>{ENTITY})"
    r"""|(?P<escape>\\(?:[nrtbf"\\/]|u[0-9A-Fa-f]{4}|x[0-9A-Fa-f]{2})|\r\n|[\r\n\t\b\f])"""
    r"|(?P<unknown>[{}%$<>`\\\[\]]|&#|://|(?i:mailto:)"
    r"|(?<![A-Za-z0-9_+.-])(?:(?i:(?:cid|data|javascript|sms|tel|urn):)(?=\S)|(?:(?i:www\.)|//)(?=[^\W_]))"
    r"|(?<![A-Za-z0-9_.-])(?:[@:][A-Za-z_]|@\{)|'(?=[{}#]))"
)
YAML_MARKER = re.compile(r"(?:^|(?<=[\s,\[{]))[&*][A-Za-z0-9._-]+(?=$|[\s,\]}])", re.MULTILINE)
PO_TRANSLATION = re.compile(
    r'^([ \t]*msgstr(?:\[(?:0|[1-9][0-9]*)\])?[ \t]+")((?:[^"\\\r\n]|\\[^\r\n])*)("[ \t]*(?:\r\n|\n|\r)?)$'
)
PO_CONTINUATION = re.compile(
    r'^([ \t]*")((?:[^"\\\r\n]|\\[^\r\n])*)("[ \t]*(?:\r\n|\n|\r)?)$'
)
PO_ESCAPE = re.compile(r"\\(?:[0-7]{1,3}|x[0-9A-Fa-f]+|.)")
MARKDOWN_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})([^\r\n]*)")
MARKDOWN_INLINE = re.compile(rf"`[^`\r\n]+`|{URL}")
ICU_HEAD = re.compile(rf"\{{\s*({IDENTIFIER})\s*,\s*(plural|selectordinal|select)\s*,")
ICU_SELECTOR = re.compile(rf"(=?[+-]?[0-9]+|{IDENTIFIER})\s*\{{")
ICU_OFFSET = re.compile(r"offset\s*:\s*[0-9]+")
ICU_BRACE = re.compile(r"[{}]")


class InvalidInput(ValueError):
    """An input error with a message chosen by the checker."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def reject_constant(_):
    raise InvalidInput("invalid_json")


def unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InvalidInput("duplicate_key")
        result[key] = value
    return result


DECODER = json.JSONDecoder(
    parse_int=lambda _: None, parse_float=lambda _: None, parse_constant=reject_constant,
)


def check_scalar(text):
    if SURROGATE.search(text):
        raise InvalidInput("invalid_unicode")


class JsonDocument:
    """Find editable string spans while validating the surrounding JSON grammar."""

    def __init__(self, source, targets):
        self.source = source
        self.targets = targets
        self.strings = {}
        self.position = 0
        self.parse_value(())
        if self.at():
            raise InvalidInput("invalid_json")

    def at(self):
        self.position = JSON_WHITESPACE.match(self.source, self.position).end()
        return self.source[self.position:self.position + 1]

    def require(self, punctuation):
        if self.at() != punctuation:
            raise InvalidInput("invalid_json")
        self.position += 1

    def atom(self):
        try:
            value, self.position = DECODER.raw_decode(self.source, self.position)
        except json.JSONDecodeError:
            raise InvalidInput("invalid_json") from None
        if isinstance(value, str):
            check_scalar(value)
        return value

    def parse_value(self, path):
        if len(path) > MAX_DEPTH:
            raise InvalidInput("too_deep")
        character = self.at()
        if character == "{":
            self.parse_object(path)
        elif character == "[":
            self.parse_array(path)
        else:
            start = self.position
            value = self.atom()
            if character == '"' and path in self.targets:
                self.strings[path] = (start + 1, self.position - 1, value)

    def parse_object(self, path):
        self.position += 1
        keys = set()
        if self.at() != "}":
            while True:
                if self.at() != '"':
                    raise InvalidInput("invalid_json")
                key = self.atom()
                if key in keys:
                    raise InvalidInput("duplicate_key")
                keys.add(key)
                self.require(":")
                self.parse_value((*path, key))
                if self.at() == "}":
                    break
                self.require(",")
        self.position += 1

    def parse_array(self, path):
        self.position += 1
        if self.at() != "]":
            index = 0
            while True:
                self.parse_value((*path, str(index)))
                if self.at() == "]":
                    break
                self.require(",")
                index += 1
        self.position += 1

    def immutable_slices(self):
        slices = []
        previous = 0
        for start, end, _ in self.strings.values():
            slices.append(self.source[previous:start])
            previous = end
        slices.append(self.source[previous:])
        return slices


def pointers(values):
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_TARGETS:
        raise InvalidInput("invalid_targets")
    result = set()
    for pointer in values:
        if not isinstance(pointer, str) or len(pointer) > 512:
            raise InvalidInput("invalid_targets")
        check_scalar(pointer)
        if pointer == "":
            path = ()
        elif not pointer.startswith("/") or re.search(r"~(?![01])", pointer):
            raise InvalidInput("invalid_targets")
        else:
            path = tuple(part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/"))
        if len(path) > MAX_DEPTH or path in result:
            raise InvalidInput("invalid_targets")
        result.add(path)
    return result


def escape_positions(raw):
    """Map each exact JSON escape spelling to its decoded character offset."""
    escapes = []
    previous_end = 0
    position = 0
    high_surrogate = False
    for match in JSON_ESCAPE.finditer(raw):
        token = match.group()
        position += match.start() - previous_end
        previous_end = match.end()
        code = int(token[2:], 16) if token.startswith("\\u") else 0
        if high_surrogate:
            escapes.append((position - 1, token))
            high_surrogate = False
        else:
            escapes.append((position, token))
            position += 1
            high_surrogate = 0xD800 <= code <= 0xDBFF
    return escapes


@dataclass(frozen=True, order=True)
class Token:
    kind: str
    spelling: str
    json_escapes: tuple = ()
    edge: tuple = ()

    def reorderable(self):
        if self.kind == "named":
            return True
        return (
            self.kind == "printf"
            and re.match(r"%[1-9][0-9]*\$", self.spelling) is not None
            and re.search(r"\*(?![1-9][0-9]*\$)", self.spelling) is None
        )


def track_prose_tag(tag, open_tags):
    name = re.match(r"</?([A-Za-z][A-Za-z0-9-]*)", tag)[1].lower()
    if name in VOID_TAGS:
        return not tag.startswith("</")
    if name not in PROSE_TAGS or tag.endswith("/>"):
        return False
    if tag.startswith("</"):
        if not re.fullmatch(r"</[A-Za-z][A-Za-z0-9-]*[ \t]*>", tag):
            return False
        return bool(open_tags) and open_tags.pop() == name
    open_tags.append(name)
    return True


def entity_coverage(reference, following):
    if reference.endswith(";"):
        return "supported"
    if reference.startswith("&#"):
        if following == "=" or following.isascii() and following.isalnum():
            return "ambiguous"
        return "supported"
    name = reference[1:]
    if name in LEGACY_ENTITY_NAMES:
        return "ambiguous" if following == "=" else "supported"
    if name + ";" in html5 or any(
        name[:length] in LEGACY_ENTITY_NAMES
        for length in range(1, min(len(name), MAX_LEGACY_ENTITY_LENGTH) + 1)
    ):
        # An HTML parser can consume a legacy prefix in text, while attributes use different rules.
        return "ambiguous"
    return "ordinary"


def url_parentheses_are_balanced(url):
    depth = 0
    for character in url:
        if character == "(":
            depth += 1
        elif character == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def protected_tokens(text, raw=None):
    """Return exact token spelling and escape positions, with a partial-analysis flag."""
    escapes = escape_positions(raw) if raw is not None else []
    index = 0
    tokens = []
    open_tags = []
    complete = True
    for match in TOKENS.finditer(text):
        start, end = match.span()
        kind, spelling = match.lastgroup, match.group()
        if kind == "entity":
            coverage = entity_coverage(spelling, text[end:end + 1])
            if coverage == "ordinary":
                continue
            if coverage == "ambiguous":
                complete = False
        while index < len(escapes) and escapes[index][0] < start:
            offset, encoded = escapes[index]
            tokens.append(Token("json_escape", encoded, edge=(offset == 0, offset + 1 == len(text))))
            index += 1
        embedded = []
        while index < len(escapes) and escapes[index][0] < end:
            offset, encoded = escapes[index]
            embedded.append((offset - start, encoded))
            index += 1
        if kind == "unknown" and spelling == "\\" and embedded and end == len(text):
            kind = "escape"
        if kind == "url":
            following = text[end:end + 1]
            ambiguous_end = following == "{" or (
                following in {"、", "。", "！", "？"} and end + 1 < len(text)
                and not text[end + 1].isspace()
            )
            if ambiguous_end or not url_parentheses_are_balanced(spelling):
                complete = False
        elif kind in {"named", "printf"} and (
            PATH_AFTER_VARIABLE.match(text, end)
            or start >= 2 and PATH_BEFORE_VARIABLE.fullmatch(text, start - 2, start)
        ):
            complete = False
        elif kind in {"unknown", "unsupported"} or kind == "tag" and not track_prose_tag(spelling, open_tags):
            complete = False
        edge = (start == 0, end == len(text)) if kind == "escape" else ()
        tokens.append(Token(kind, spelling, tuple(embedded), edge))
    for offset, spelling in escapes[index:]:
        tokens.append(Token("json_escape", spelling, edge=(offset == 0, offset + 1 == len(text))))
    return tokens, complete and not open_tags


def token_signature(tokens, allow_reorder):
    if not allow_reorder:
        return tokens
    signature = []
    reorderable = []
    for token in tokens:
        if token.reorderable():
            reorderable.append(token)
            continue
        signature.extend(sorted(reorderable))
        reorderable.clear()
        signature.append(token)
    signature.extend(sorted(reorderable))
    return signature


def compare_tokens(before, after, allow_reorder, raw_before=None, raw_after=None):
    previous, previous_complete = protected_tokens(before, raw_before)
    revised, revised_complete = protected_tokens(after, raw_after)
    if not previous_complete or not revised_complete:
        return "manual_review"
    if token_signature(previous, allow_reorder) != token_signature(revised, allow_reorder):
        return "mismatch"
    return "verified"


def compare_json(before, after, targets, allow_reorder):
    previous = JsonDocument(before, targets)
    revised = JsonDocument(after, targets)
    if previous.strings.keys() != targets:
        raise InvalidInput("unknown_or_nonstring_target")
    if list(previous.strings) != list(revised.strings) or previous.immutable_slices() != revised.immutable_slices():
        return "mismatch", "json_structure_or_immutable_bytes_changed"
    needs_review = False
    for path, (old_start, old_end, old_value) in previous.strings.items():
        new_start, new_end, new_value = revised.strings[path]
        if JSON_ESCAPE.findall(before[old_start:old_end]) != JSON_ESCAPE.findall(after[new_start:new_end]):
            return "mismatch", "json_escape_changed"
        status = compare_tokens(
            old_value, new_value, allow_reorder, before[old_start:old_end], after[new_start:new_end],
        )
        if status == "mismatch":
            return "mismatch", "protected_token_changed"
        needs_review |= status == "manual_review"
    if needs_review:
        return "manual_review", "unsupported_markup"
    return "verified", "json_structure_immutable_bytes_and_supported_tokens"


def po_markers(source):
    markers = []
    in_translation = False
    for line in source.splitlines(keepends=True):
        translation = PO_TRANSLATION.fullmatch(line)
        if translation is None and in_translation:
            translation = PO_CONTINUATION.fullmatch(line)
        in_translation = translation is not None
        if not in_translation:
            markers.append(line)
            continue
        prefix, body, suffix = translation.groups()
        tokens, _ = protected_tokens(body)
        markers.append((prefix, suffix, PO_ESCAPE.findall(body), tokens))
    return markers


def markdown_markers(source):
    markers = []
    fence = ""
    block = []
    for line in source.splitlines(keepends=True):
        marker = MARKDOWN_FENCE.match(line)
        if fence:
            block.append(line)
            if marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence) and not marker[2].strip():
                markers.append(("fence", "".join(block)))
                block.clear()
                fence = ""
        elif marker and not (marker[1].startswith("`") and "`" in marker[2]):
            fence = marker[1]
            block.append(line)
        else:
            markers.extend(("inline", match.group()) for match in MARKDOWN_INLINE.finditer(line))
    if fence:
        markers.append(("unclosed_fence", "".join(block)))
    return markers


def after_icu_branch(text, start):
    depth = 1
    for match in ICU_BRACE.finditer(text, start):
        depth += 1 if match.group() == "{" else -1
        if depth == 0:
            return match.end()
        if depth > MAX_DEPTH:
            break
    return None


def icu_markers(source):
    # Apostrophe quoting is dialect-sensitive. Leave it to the actual ICU implementation.
    if "'" in source:
        return None
    markers = []
    for head in ICU_HEAD.finditer(source):
        if len(markers) == MAX_TARGETS:
            return None
        position = head.end()
        selectors = []
        while True:
            position = JSON_WHITESPACE.match(source, position).end()
            if source[position:position + 1] == "}":
                break
            offset = ICU_OFFSET.match(source, position) if not selectors else None
            if offset:
                selectors.append(offset.group())
                position = offset.end()
                continue
            selector = ICU_SELECTOR.match(source, position)
            if not selector:
                return None
            selectors.append(selector[1])
            position = after_icu_branch(source, selector.end())
            if position is None:
                return None
        markers.append((head.groups(), selectors))
    return markers


def compare_partial(format_name, before, after):
    extract = {
        "yaml": YAML_MARKER.findall,
        "po": po_markers,
        "markdown": markdown_markers,
        "icu": icu_markers,
    }[format_name]
    previous, revised = extract(before), extract(after)
    if previous is not None and revised is not None and previous != revised:
        return "mismatch", "supported_format_marker_changed"
    return "manual_review", "format_requires_parser_and_manual_review"


def run_request(data):
    try:
        source = data.decode("utf-8")
        depth = 0
        in_string = False
        for match in REQUEST_STRUCTURE.finditer(source):
            token = match.group()
            if token == '"':
                in_string = not in_string
            elif not in_string and token in {"{", "["}:
                depth += 1
                if depth > MAX_DEPTH:
                    raise InvalidInput("too_deep")
            elif not in_string and token in {"}", "]"}:
                depth -= 1
        request = json.loads(
            source, object_pairs_hook=unique_keys, parse_constant=reject_constant,
        )
    except UnicodeDecodeError:
        raise InvalidInput("invalid_utf8") from None
    except RecursionError:
        raise InvalidInput("too_deep") from None
    except InvalidInput:
        raise
    except ValueError:
        raise InvalidInput("invalid_request_json") from None
    if not isinstance(request, dict) or not {"format", "before", "after"} <= request.keys():
        raise InvalidInput("invalid_request_shape")
    format_name = request["format"]
    if not isinstance(format_name, str) or format_name not in FORMATS:
        raise InvalidInput("unsupported_format")
    expected = {"format", "before", "after"}
    if format_name == "json":
        expected |= {"targets", "allow_reorder"}
    elif format_name == "text":
        expected.add("allow_reorder")
    if not request.keys() <= expected:
        raise InvalidInput("invalid_request_shape")
    allow_reorder = request.get("allow_reorder", False)
    if not isinstance(allow_reorder, bool):
        raise InvalidInput("invalid_reorder_option")
    before, after = request["before"], request["after"]
    for document in (before, after):
        if not isinstance(document, str):
            raise InvalidInput("invalid_request_shape")
        check_scalar(document)
        if len(document.encode("utf-8")) > MAX_DOCUMENT_BYTES:
            raise InvalidInput("document_too_large")
    if format_name == "json":
        return compare_json(before, after, pointers(request.get("targets")), allow_reorder)
    if format_name == "text":
        status = compare_tokens(before, after, allow_reorder)
        return status, {
            "verified": "supported_tokens",
            "mismatch": "protected_token_changed",
            "manual_review": "unsupported_markup",
        }[status]
    return compare_partial(format_name, before, after)


def report(status, reason):
    print(json.dumps({"status": status, "reason": reason}))
    return {"verified": 0, "mismatch": 1, "invalid_input": 2, "manual_review": 3}[status]


def main():
    from tool_guard import CheckLimit, read_bytes

    try:
        return report(*run_request(read_bytes(sys.stdin.buffer, MAX_REQUEST_BYTES)))
    except CheckLimit:
        return report("invalid_input", "request_too_large")
    except InvalidInput as error:
        return report("invalid_input", error.reason)
    except OSError:
        return report("invalid_input", "input_unavailable")


def supervise_main():
    from tool_guard import CheckLimit, TIME_LIMIT, capture_process, tool_environment, worker_command

    if len(sys.argv) != 1:
        return report("invalid_input", "unexpected_arguments")
    try:
        process = subprocess.Popen(
            worker_command(__file__, "main", ()), env=tool_environment(),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=os.name == "posix",
        )
        result = capture_process(process, TIME_LIMIT, group=True)
    except subprocess.TimeoutExpired:
        return report("manual_review", "time_limit")
    except (OSError, CheckLimit):
        return report("manual_review", "checker_unavailable")
    if result.returncode not in {0, 1, 2, 3} or not result.stdout or result.stderr:
        return report("manual_review", "checker_unavailable")
    sys.stdout.buffer.write(result.stdout)
    return result.returncode


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    sys.exit(supervise_main())
