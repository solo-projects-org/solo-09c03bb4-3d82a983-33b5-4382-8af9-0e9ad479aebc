"""Split a byte stream at positions where expat can safely be flushed.

Pyexpat 2.5 (CPython 3.11) defers the last complete construct of a
``Parse(..., False)`` call until more data arrives.  Without help, a paragraph
-- or a ``<link>`` -- that happens to end exactly on a transport chunk
boundary would only become visible with the *next* chunk, so the state an
editor sees would depend on how the request was split.

The session therefore appends an empty comment (``<!---->``) after each
complete portion of the stream to force expat to release deferred events.
That is only legal in ordinary content, never inside markup or an entity
reference.  :meth:`BoundaryScanner.split` reports the longest prefix that ends
in ordinary content together with the trailing bytes that must wait for the
next chunk.
"""

TEXT = 0


class BoundaryScanner:
    def __init__(self):
        # The scanner is always restarted from ordinary content: the caller
        # re-feeds any pending tail together with the next chunk.
        self.state = TEXT

    def split(self, data: bytes):
        """Return ``(prefix, tail)`` for *data*.

        *prefix* contains only complete constructs and therefore ends in
        ordinary content; *tail* starts at an incomplete construct (or is
        empty).  Concatenating the two returns *data*.
        """
        n = len(data)
        i = 0
        cut = 0
        while i < n:
            byte = data[i]
            if byte == 0x26:  # &
                end = data.find(b";", i + 1)
                if end < 0:
                    break
                i = end + 1
                cut = i
                continue
            if byte != 0x3C:  # not '<'
                nxt = data.find(b"<", i)
                amp = data.find(b"&", i)
                if nxt < 0:
                    nxt = n
                if 0 <= amp < nxt:
                    nxt = amp
                cut = nxt
                i = nxt
                continue

            # A markup construct starts here; only consume it when it is
            # complete, otherwise it becomes the tail.
            end = self._construct_end(data, i)
            if end < 0:
                break
            i = end
            cut = end
        # Never split inside a UTF-8 character: expat would see an incomplete
        # sequence when the flush comment is appended.  Walk back to the start
        # of the last (possibly incomplete) character.
        cut = _utf8_boundary(data, cut)
        return data[:cut], data[cut:]

    # ----------------------------------------------------------------- helpers

    @staticmethod
    def _construct_end(data: bytes, start: int) -> int:
        """Index just past the construct starting at *start*, or -1."""
        if data.startswith(b"<!--", start):
            end = data.find(b"-->", start + 4)
            return -1 if end < 0 else end + 3
        if data.startswith(b"<![CDATA[", start):
            end = data.find(b"]]>", start + 9)
            return -1 if end < 0 else end + 3
        if data.startswith(b"<?", start):
            end = data.find(b"?>", start + 2)
            return -1 if end < 0 else end + 2
        if data.startswith(b"<!", start):
            # DOCTYPE and friends: quotes may contain '>'.
            return _tag_end(data, start + 2)
        return _tag_end(data, start + 1)


def _utf8_boundary(data: bytes, cut: int) -> int:
    """Largest index <= *cut* that falls on a UTF-8 character boundary."""
    n = len(data)
    # A prefix ending just before a continuation byte splits a character.
    while cut > 0 and cut < n and (data[cut] & 0xC0) == 0x80:
        cut -= 1
    if cut == 0:
        return 0
    # Find the start of the character that ends at *cut*.
    start = cut - 1
    while start > 0 and (data[start] & 0xC0) == 0x80:
        start -= 1
    lead = data[start]
    if lead < 0x80:
        return cut
    if lead >= 0xF0:
        need = 4
    elif lead >= 0xE0:
        need = 3
    elif lead >= 0xC0:
        need = 2
    else:
        return cut  # stray continuation byte: let expat report it
    return cut if cut - start >= need else start


def _tag_end(data: bytes, i: int) -> int:
    n = len(data)
    quote = 0
    depth = 0
    while i < n:
        byte = data[i]
        if quote:
            if byte == quote:
                quote = 0
        elif data.startswith(b"<!--", i):
            end = data.find(b"-->", i + 4)
            if end < 0:
                return -1
            i = end + 3
            continue
        elif byte == 0x22 or byte == 0x27:
            quote = byte
        elif byte == 0x5B:  # [ -- DOCTYPE internal subset
            depth += 1
        elif byte == 0x5D:  # ]
            if depth:
                depth -= 1
        elif byte == 0x3E and depth == 0:
            return i + 1
        i += 1
    return -1
