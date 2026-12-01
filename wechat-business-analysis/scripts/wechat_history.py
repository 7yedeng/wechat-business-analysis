"""Entry point; safe to import without reading user data."""
import sys

sys.dont_write_bytecode = True

from wechat_history.cli import main

if __name__ == '__main__':
    raise SystemExit(main())
