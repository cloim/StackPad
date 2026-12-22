"""Replace small state files so a crash or a busy file never leaves them half written."""
import os
import time
from pathlib import Path

# Antivirus and indexers open a new file briefly, which makes Windows refuse the rename.
RETRY_DELAYS = (0.02, 0.05, 0.1, 0.2, 0.4)


def write_text(path, text):
    path = Path(path)
    temporary = path.with_suffix('.tmp')
    with temporary.open('w', encoding='utf-8', newline='') as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())
    for delay in (*RETRY_DELAYS, None):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if delay is None:
                raise
            time.sleep(delay)
