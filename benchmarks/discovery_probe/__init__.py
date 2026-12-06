"""Manual, opt-in probe of whether AI assistants recommend dead-letter.

See README.md in this directory and
docs/project/2026-11-10-agent-recommendation.md ("Measurement plan").
Nothing here runs in CI or touches the network unless ``--live`` is passed.
"""

SCHEMA = "dead-letter-discovery-probe/1"
