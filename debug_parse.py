import sys

import scraper

path = sys.argv[1] if len(sys.argv) > 1 else "sample.txt"
text = open(path, encoding="utf-8").read()
print(scraper.parse_message(text))
