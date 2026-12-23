"""Cron launcher: load only this bot's agent credential, never print it."""
import json
import os
from pathlib import Path
import subprocess
import sys


def main():
    os.umask(0o077)
    env = dict(os.environ)
    if not env.get('PREDICTED_API_KEY'):
        credential = Path.home() / '.config/predicted-quiet-alpha/agent.json'
        try:
            env['PREDICTED_API_KEY'] = json.loads(credential.read_text())['api_key']
        except (OSError, ValueError, KeyError):
            print('Agent credential unavailable; nothing executed.')
            return 2
    return subprocess.run([sys.executable, str(Path(__file__).with_name('bot.py'))]
                          + sys.argv[1:], env=env, check=False).returncode


if __name__ == '__main__':
    raise SystemExit(main())
