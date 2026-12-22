"""RelatiV AEO/GEO gap analyser built on Elmo's public REST API.

The package never writes to Elmo. It reads Elmo runs and citations, crawls the
cited pages with Crawl4AI, compares them with RelatiV's own pages, and writes
draft-only actions for human review.
"""

__version__ = "0.1.0"
