"""Shared reader exception type.

Kept in its own stdlib-only module so that every importer shares ONE class object.
Running `python3 background_sync.py` defines the entry module as `__main__`, while helper
modules (e.g. native_reply) lazily `import background_sync`. If ReaderError lived in
background_sync.py those two module objects would define two different classes and every
`except ReaderError` in the main loop would silently fail to catch exceptions raised by
`bg.read()` in imported modules -- killing the whole background worker on a transient
`non_chat_page` / window occlusion. Importing from reader_error guarantees identity.
"""


class ReaderError(Exception):
    def __init__(self, reason, code=None, detail=''):
        self.reason = reason
        self.code = code
        self.detail = detail
        super().__init__(reason)
