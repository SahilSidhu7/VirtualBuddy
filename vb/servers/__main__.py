import sys

from vb.servers import main

raise SystemExit(main(sys.argv[1] if len(sys.argv) > 1 else ""))
