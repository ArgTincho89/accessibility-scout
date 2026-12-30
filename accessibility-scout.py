"""Command-line entry point: python accessibility-scout.py URL --output inventory.json"""

from accessibility_scout.cli import main


if __name__ == "__main__":
    raise SystemExit(main())
