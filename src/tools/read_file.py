from .._constants import _fit_prefix_chars
# The page size must fit the per-turn result budget, which is derived from
# the compaction invariants (compact imports no tools, so this is acyclic).
from ..compact import READ_PAGE_TOKENS
from ..tool_registry import register_tool
from ..observability import set_status
from .base import Tool
from .utils import resolve_and_validate_path


@register_tool
class ReadFileTool(Tool):
    name = "read_file"
    description = (
        "Read the contents of a file. Returns up to 2000 lines per call; use offset/limit to page "
        "through large files — the tool reports the total line count and the offset for the next page. "
        "A page is capped in tokens: when a line is too long to fit, the tool returns a character-range "
        "fragment and reports the char_offset to resume from. Prefer relative paths."
    )
    default_permission_level = "allow"
    parameters = {
        "type": "object",
        "properties": {
            "path": {
                "type": "string",
                "description": "Path to the file to read",
            },
            "offset": {
                "type": "integer",
                "description": "1-based line number to start reading from (default: 1)",
            },
            "limit": {
                "type": "integer",
                "description": "Max number of lines to return (default: 2000)",
            },
            "char_offset": {
                "type": "integer",
                "description": (
                    "Character offset into the selected line range (default: 0). Use the value from a "
                    "page's 'Range continues at char N' pointer when a line is too long to fit."
                ),
            },
        },
        "required": ["path"],
    }

    def execute(self, **kwargs) -> str:
        path = kwargs["path"]
        offset = kwargs.get("offset") or 1
        limit = kwargs.get("limit") or 2000
        try:
            if offset < 1:
                offset = 1
            if limit is not None and limit < 1:
                limit = 1
            char_offset = kwargs.get("char_offset") or 0
            if char_offset < 0:
                char_offset = 0
            resolved_path = resolve_and_validate_path(path)
            with open(resolved_path, "r", encoding="utf-8", errors="strict") as f:
                lines = f.readlines()
            total_lines = len(lines)
            start = offset - 1
            selected = lines[start:start + limit] if limit is not None else lines[start:]
            body = "".join(selected)
            end_line = start + len(selected)
            header = f"[Showing lines {start + 1}-{end_line} of {total_lines} total]"
            if char_offset >= len(body):
                if char_offset == 0:
                    return header + "\n"
                return (f"{header}\n[char_offset {char_offset} is past the end of this range "
                        f"({len(body)} chars); nothing to read.]")

            # Page cap in TOKENS (CJK-aware), cut at a character boundary and
            # preferably right after a whole line; the remainder is reached
            # through char_offset, which works inside a single long line where
            # offset/limit cannot.  Line paging alone left a line longer than
            # the budget permanently unreadable.
            fragment = body[char_offset:]
            cut = char_offset + _fit_prefix_chars(fragment, READ_PAGE_TOKENS)
            if cut < len(body):
                # Over budget: end the fragment right after a whole line when
                # one is in range, so multi-line pages stay line-aligned; a
                # single long line has no newline in range and cuts by chars.
                line_end = body.rfind("\n", char_offset, cut) + 1
                if line_end > char_offset:
                    cut = line_end
            partial = char_offset > 0 or cut < len(body)
            content = header + "\n"
            if partial:
                content += f"[chars {char_offset}-{cut} of {len(body)} in this range]\n"
            content += body[char_offset:cut]
            if cut < len(body):
                content += (f"\n... [Range continues at char {cut}: use read_file(path, offset={offset}, "
                            f"limit={limit}, char_offset={cut})]")
            elif end_line < total_lines:
                content += f"\n... [File continues: use offset={end_line + 1} to read more]"
            return content
        except PermissionError as e:
            set_status("permission_denied")
            return f"Error: {e}"
        except FileNotFoundError:
            set_status("error", error_type="FileNotFoundError")
            return f"Error: File not found: {path}"
        except UnicodeDecodeError:
            set_status("error", error_type="UnicodeDecodeError")
            return f"Error: Cannot read binary file: {path}"
        except Exception as e:
            set_status("error", error_type=type(e).__name__)
            return f"Error reading file: {e}"
