"""Ask the installed Hermes for its current provider default, never a guessed slug."""
import re
import sys

if __name__ == '__main__':
    try:
        from hermes_cli.models import get_default_model_for_provider
        model = get_default_model_for_provider(sys.argv[1])
        print(model if isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9._/-]{1,100}', model) else '')
    except Exception:
        print('')
