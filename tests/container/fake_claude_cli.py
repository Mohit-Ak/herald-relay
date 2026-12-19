#!/usr/bin/env python3
"""Synthetic Claude Code CLI for disposable browser-flow tests only."""
import json
import os
import pathlib
import sys

home = pathlib.Path(os.environ['HERMES_HOME'])
flag = home / '.fake-claude-logged'
if sys.argv[1:3] == ['auth', 'status']:
    print(json.dumps({'loggedIn': flag.exists(), 'subscriptionType': 'max' if flag.exists() else None}))
elif sys.argv[1:3] == ['auth', 'login']:
    print('https://claude.ai/oauth/authorize?state=fake-only', flush=True)
    if sys.stdin.readline().strip() == 'FAKE-CLAUDE-CODE':
        flag.write_text('yes')
        sys.exit(0)
    sys.exit(1)
else:
    sys.exit(2)
