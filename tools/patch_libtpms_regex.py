"""Experimental PCRE2 adapter for the pinned libtpms Windows build only."""
import pathlib
import sys

path = pathlib.Path(sys.argv[1]) / "src/tpm2/RuntimeProfile.c"
raw = path.read_bytes()
newline = "\r\n" if b"\r\n" in raw else "\n"
source = raw.decode("utf-8").replace("\r\n", "\n")


def replace(old, new, count=1):
    global source
    if source.count(old) != count:
        raise RuntimeError(f"Unexpected upstream source: {old!r}")
    source = source.replace(old, new)


replace("#include <regex.h>", "#include <pcre2posix.h>")
# Preserve the existing patterns' strict end-of-subject and dot/newline behavior.
# PCRE2 does not implement all POSIX leftmost-longest matching semantics.
replace(r'\\}$"', r'\\}\\z"', 7)
replace("regcomp(&r, regex, REG_EXTENDED", "regcomp(&r, regex, REG_EXTENDED|REG_DOTALL", 2)
for args in ("0, NULL, 0", "2, match, 0"):
    replace(f"    if (regexec(&r, json, {args}) == REG_NOMATCH) {{\n\tretVal = TPM_RC_NO_RESULT;\n\tgoto exit;\n    }}",
            f"    int regex_result = regexec(&r, json, {args});\n"
            "    if (regex_result != 0) {\n"
            "\tretVal = regex_result == REG_NOMATCH ? TPM_RC_NO_RESULT : TPM_RC_FAILURE;\n"
            "\tgoto exit;\n    }")
replace("    if (match[1].rm_eo - match[1].rm_so == 0 && !allowEmptyResult) {",
        "    if (match[1].rm_so < 0 || match[1].rm_eo < match[1].rm_so ||\n"
        "        (size_t)match[1].rm_eo > strlen(json)) {\n"
        "\tretVal = TPM_RC_FAILURE;\n\tgoto exit;\n    }\n\n"
        "    if (match[1].rm_eo - match[1].rm_so == 0 && !allowEmptyResult) {")
path.write_bytes(source.replace("\n", newline).encode("utf-8"))
