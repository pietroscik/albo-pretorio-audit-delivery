"""
Legacy entry point — delega alla CLI principale in `run.py`.

Questo file è mantenuto per retrocompatibilità; usare direttamente `python run.py`.
"""

import warnings

from run import cli


def main() -> None:
    warnings.warn(
        "main.py è deprecato: usa `python run.py` come entry point principale.",
        DeprecationWarning,
        stacklevel=2,
    )
    cli()


if __name__ == "__main__":
    main()