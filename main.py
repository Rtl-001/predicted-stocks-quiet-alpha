"""Offline grader entry point. Never imports or invokes the trading executor."""
import os
from pathlib import Path
import tempfile


def main():
    source = Path(__file__).resolve().with_name('PREDICTED.json')
    output = Path(os.environ.get('MAKEFUN_OUTPUT_DIR', '/output'))
    output.mkdir(parents=True, exist_ok=True)
    if not source.is_file():
        (output / 'PHASE1_NOT_BOUND.txt').write_text(
            'PREDICTED.json is absent. Claim and binding are pending; this is not a submission.\n',
            encoding='utf-8')
        return 0
    # Create a new inode: a grader may supply a read-only input artifact.
    fd, temporary = tempfile.mkstemp(prefix='.predicted-', dir=output)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(source.read_bytes())
            stream.flush()
            os.fsync(stream.fileno())
            os.fchmod(stream.fileno(), 0o644)
        os.replace(temporary, output / 'PREDICTED.json')
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
