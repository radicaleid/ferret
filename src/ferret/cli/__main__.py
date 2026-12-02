"""`python -m ferret.cli ...`: the same as the `ferret` command."""
import sys

from . import main

sys.exit(main())
