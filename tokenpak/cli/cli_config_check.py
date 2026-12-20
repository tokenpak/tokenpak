"""The earlier module of ``tokenpak config-check``. The check is ``commands.validate_config.report``."""

import sys
from pathlib import Path


def cmd_config_check(args):
    """Check the configuration file ``args.file`` and exit with its code."""
    from tokenpak.cli.commands.validate_config import report

    sys.exit(report(Path(args.file).expanduser()))


def register_config_check_parser(sub):
    """Register 'tokenpak config-check' command."""
    p = sub.add_parser("config-check", help="Check a configuration file")
    p.add_argument("file", help="Path to the file (YAML or JSON)")
    p.set_defaults(func=cmd_config_check)
    return p
