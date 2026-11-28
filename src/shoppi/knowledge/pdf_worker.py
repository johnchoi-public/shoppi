"""Child process that reads one PDF: bytes on stdin, JSON on stdout.

    python -I pdf_worker.py <address-space limit in bytes> <max pages> <max characters>

Prints {"text": "..."} or {"error": "<code>"}. Run by knowledge/ingest.py, which
kills it if it takes too long. It is a separate process because a PDF is an
attacker-controlled program for the parser: a hostile one can spin for ever or
expand to gigabytes, and a thread can be neither stopped nor capped.

Standalone on purpose: it imports nothing from shoppi.
"""

import io
import json
import sys


def main() -> None:
    memory, max_pages, max_chars = (int(a) for a in sys.argv[1:4])
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_AS, (memory, memory))
    except Exception:  # not available on this platform: the time limit still applies
        pass
    data = sys.stdin.buffer.read()
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if len(reader.pages) > max_pages:
            out = {"error": "too_many_pages"}
        else:
            parts, size = [], 0
            for page in reader.pages:
                text = page.extract_text() or ""
                size += len(text)
                if size > max_chars:
                    break
                parts.append(text)
            out = {"error": "too_much_text"} if size > max_chars else {"text": "\n\n".join(parts)}
    except MemoryError:
        out = {"error": "too_complex"}
    except Exception:
        out = {"error": "unreadable"}
    sys.stdout.write(json.dumps(out))


if __name__ == "__main__":
    main()
